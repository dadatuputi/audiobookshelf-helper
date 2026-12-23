#!/usr/bin/env python3
"""
Build per-browser extension bundles from a single source tree.

Firefox and Chrome disagree on two MV3 details:

  background   Firefox 115+ wants  {"scripts": [...]}
               Chrome         wants {"service_worker": "..."}
  id           Firefox needs browser_specific_settings.gecko.id for
               native messaging allowed_extensions; Chrome derives an id
               from the key/CRX instead.

Everything else is shared. Usage:

    python3 build.py                 # -> dist/firefox, dist/chrome
    python3 build.py --target chrome
    python3 build.py --version 1.2.0 # stamp a version (the release workflow
                                     # passes the tag, so the manifest version
                                     # and the git tag can never drift)
"""
import argparse, json, shutil, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "src"
ICONS = HERE / "icons"
DIST = HERE / "dist"

sys.path.insert(0, str(HERE))
import identity as IDENT  # noqa: E402  (path set immediately above)

IDENTITY = IDENT.load()
GECKO_ID = IDENTITY["geckoId"]
CHROME_KEY = IDENTITY.get("chromeKey") or ""
CHROME_ID = (IDENT.chrome_ids(IDENTITY) or [""])[0]
# The oldest Audiobookshelf this works with, so Settings can say so when the
# server is older. The range is tested at both ends in CI.
ABS_OLDEST = json.loads((HERE / "abs-versions.json").read_text())["oldest"]

# optional_host_permissions landed in Firefox 128 (web-ext lint is the source
# of truth here - 116 was wrong and it caught it); the extension asks for the
# user's Audiobookshelf origin at runtime rather than holding <all_urls>.
FIREFOX_MIN = "128.0"

SHARED_FILES = [
    "background.js", "browser-polyfill.js", "lib.js", "content.js", "content.css",
    "page-hook.js", "theme.css", "popup.html", "popup.css", "popup.js", "options.html",
    "options.css", "options.js",
]

# Chrome only: using the player's folder without the helper (folder.js), and
# the options-page section that picks it. It rests on showDirectoryPicker,
# which Firefox has never shipped and does not intend to, so the Firefox
# bundle does not carry it at all - not even switched off - and stays exactly
# what it was before this existed.
CHROME_ONLY_FILES = ["folder.js", "folder-options.js"]
OPTIONS_SCRIPT = '<script src="options.js"></script>'

ICON_FILES = ["icon-16.png", "icon-32.png", "icon-48.png", "icon-96.png", "icon-128.png"]


def manifest_for(target: str, version: str = None) -> dict:
    m = json.loads((SRC / "manifest.base.json").read_text())
    # No web_accessible_resources. page-hook.js runs in the page's own world,
    # but as a content script registered with world "MAIN" (background.js,
    # syncContentScript), which the browser injects itself in Chrome and in
    # Firefox alike; nothing loads it with <script src>. Listing it for
    # <all_urls> only let any website load it by the extension's fixed id,
    # which tells that site the extension is installed.
    if version:
        m["version"] = version
    if target == "firefox":
        m["background"] = {"scripts": ["browser-polyfill.js", "config.js",
                                       "lib.js", "background.js"]}
        m["browser_specific_settings"] = {
            "gecko": {
                "id": GECKO_ID,
                "strict_min_version": FIREFOX_MIN,
                # The add-on sends nothing anywhere: the library is read from
                # the user's own server and the files go to their own device.
                # AMO will require this key; declaring "none" is both accurate
                # and the thing that keeps the listing out of a consent prompt.
                "data_collection_permissions": {"required": ["none"]},
            }
        }
    elif target == "chrome":
        # MV3 service workers are modules; importScripts is unavailable, so the
        # shim is pulled in with a static import from background.js instead.
        m["background"] = {"service_worker": "background.js", "type": "module"}
        m["minimum_chrome_version"] = "112"
        # A packed key pins the extension id, which the native host manifest
        # has to name. Empty until the Web Store issues one.
        if CHROME_KEY:
            m["key"] = CHROME_KEY
    else:
        raise SystemExit(f"unknown target {target!r}")
    return m


def build(target: str, version: str = None, tag: str = None) -> Path:
    out = DIST / target
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    for name in SHARED_FILES:
        src = SRC / name
        if not src.exists():
            raise SystemExit(f"missing source file: {src}")
        shutil.copy2(src, out / name)

    (out / "icons").mkdir()
    for name in ICON_FILES:
        src = ICONS / name
        if not src.exists():
            raise SystemExit(f"missing icon: {src} (run extension/icons/make_icons.py)")
        shutil.copy2(src, out / "icons" / name)

    # Generated so the native host name lives in identity.json only - a
    # mismatch between here and native/install.py means the browser looks for
    # a host that was never registered, with no useful error.
    # The release this build is, when it is one: a page that finds no helper
    # links to the helper from the same release, not to whatever is newest.
    (out / "config.js").write_text(
        "/* generated by build.py - edit extension/identity.json and"
        " extension/abs-versions.json instead */\n"
        "globalThis.ABSH_CONFIG = " + json.dumps({
            "hostName": IDENTITY["hostName"], "repo": IDENTITY["repo"],
            "release": tag or None, "absOldest": ABS_OLDEST}) + ";\n"
    )

    if target == "chrome":
        for name in CHROME_ONLY_FILES:
            src = SRC / name
            if not src.exists():
                raise SystemExit(f"missing source file: {src}")
            shutil.copy2(src, out / name)
        # background.js is loaded as an ES module here, so it must import the
        # shim itself rather than rely on a second "scripts" entry. folder.js
        # comes last: background.js finds it as globalThis.ABSH_FOLDER, and
        # on Firefox, where it is never imported, finds nothing.
        bg = out / "background.js"
        bg.write_text('import "./browser-polyfill.js";\nimport "./config.js";\n'
                      'import "./lib.js";\nimport "./folder.js";\n' + bg.read_text())
        opts = out / "options.html"
        html = opts.read_text(encoding="utf-8")
        if OPTIONS_SCRIPT not in html:
            raise SystemExit(f"options.html no longer loads options.js as {OPTIONS_SCRIPT!r}; "
                             "update build.py to add the folder section's scripts")
        opts.write_text(html.replace(OPTIONS_SCRIPT, OPTIONS_SCRIPT +
                                     '\n<script src="folder.js"></script>'
                                     '\n<script src="folder-options.js"></script>'),
                        encoding="utf-8")

    (out / "manifest.json").write_text(
        json.dumps(manifest_for(target, version), indent=2) + "\n"
    )
    return out


def show(p: Path) -> str:
    """A path the reader can actually paste.

    This used to print the path relative to extension/, so running the script
    from the repo root reported "dist/firefox" for something that is really at
    "extension/dist/firefox" - and `cd dist` then failed. Print it relative to
    where the caller actually is.
    """
    try:
        return str(p.relative_to(Path.cwd()))
    except ValueError:
        return str(p)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", choices=["firefox", "chrome", "all"], default="all")
    ap.add_argument("--version", help="override the manifest version (e.g. from a git tag)")
    ap.add_argument("--tag", help="the release tag this build is (e.g. v1.0.0-alpha.6)")
    ap.add_argument("--quiet", action="store_true",
                    help="omit the load instructions (used when another script calls this)")
    a = ap.parse_args()
    targets = ["firefox", "chrome"] if a.target == "all" else [a.target]
    built = {}
    for t in targets:
        out = build(t, a.version, a.tag)
        n = sum(1 for _ in out.rglob("*") if _.is_file())
        built[t] = out
        print(f"  built {t:8s} -> {show(out)}  ({n} files)")

    if a.quiet:
        return
    # The build output is gitignored, so it will not show up in `ls` at the
    # repo root. Say where it went and what to do with it.
    print("\nLoad the unpacked extension:")
    if "firefox" in built:
        print(f"  Firefox  about:debugging#/runtime/this-firefox -> Load Temporary Add-on")
        print(f"           {show(built['firefox'] / 'manifest.json')}")
    if "chrome" in built:
        print(f"  Chrome   chrome://extensions -> Developer mode -> Load unpacked")
        print(f"           {show(built['chrome'])}")
    print("\nThe native helper is separate:  python3 native/install.py")
    print("It is required in Firefox. In Chrome, Options can point the extension at the "
          "player's folder instead.")


if __name__ == "__main__":
    main()
