#!/usr/bin/env python3
"""
Install Audiobookshelf Helper's helper app, and register it with the browsers.

A downloaded release copies itself to a folder of its own (see app_home) and
registers that copy, so the download can be deleted afterwards. It used to
register itself wherever it was unzipped - usually Downloads - and the helper
stopped starting the moment that folder was tidied away, with nothing but
"disconnected" to show for it. A git checkout still runs where it is.

Every browser/OS combination puts the host manifest somewhere different, and
Windows uses the registry rather than a well-known directory. This handles all
six combinations.

    python3 install.py                      # all detected browsers
    python3 install.py --browser firefox
    python3 install.py --uninstall
    python3 install.py --dry-run
"""
import argparse, json, os, platform, shlex, shutil, subprocess, sys
from pathlib import Path, PureWindowsPath

HERE = Path(__file__).resolve().parent

# identity.json sits under extension/ in a checkout and beside this file in the
# released archive; the installer has to work from either.
for _candidate in (HERE.parent / "extension", HERE):
    if (_candidate / "identity.json").is_file():
        sys.path.insert(0, str(_candidate))
        _IDENTITY_DIR = _candidate
        break
else:  # pragma: no cover
    raise SystemExit("cannot find identity.json next to " + str(HERE))

try:
    import identity as IDENT  # noqa: E402  (path set immediately above)
    IDENTITY = IDENT.load()
except ImportError:
    # The archive ships identity.json without the helper module.
    IDENT = None
    IDENTITY = json.loads((_IDENTITY_DIR / "identity.json").read_text())
HOST_NAME = IDENTITY["hostName"]
GECKO_ID = IDENTITY["geckoId"]
HOST_PY = HERE / "absh_host.py"

# Chrome identifies callers by extension id. The manifest pins a public key, so
# the id is knowable in advance rather than changing on every unpacked load -
# which is what used to make --chrome-id mandatory.
DEFAULT_CHROME_IDS = (IDENT.chrome_ids(IDENTITY) if IDENT
                      else list(IDENTITY.get("chromeIds") or []))

# Windows cannot exec a .py from CreateProcess the way the browsers do on
# macOS and Linux, so the manifest points at a .bat that calls the interpreter.
LAUNCHER_NAME = "absh_host.bat"
POSIX_LAUNCHER_NAME = "absh_host.sh"

# The helper's own Python environment, beside the absh package; its
# `current` file names the folder inside it the launcher runs. See
# absh/runtime.py, which builds it.
ENV_DIR = "absh-venv"


def _runtime(root: Path):
    """absh/runtime.py of the copy at root, loaded by path like layout.py."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "absh_install_runtime", root / "absh" / "runtime.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build_env(host: Path, dry: bool) -> bool:
    """Build the helper's environment for the copy `host` belongs to, with
    the Python running this. A failure is reported, not fatal: the helper
    runs without it - its API key stays in the config file, and it will not
    update itself - and tries again in the background when it starts."""
    root = env_dir_for(host).parent
    if dry:
        print(f"  would build the helper's Python environment in {root / ENV_DIR}")
        return True
    if os.environ.get("ABSH_ENV_BUILD", "").lower() in ("off", "0", "no"):
        print("  not building the helper's Python environment (ABSH_ENV_BUILD=off)")
        return False
    print("  building the helper's Python environment (this downloads its "
          "pinned dependencies)...", flush=True)
    rt = _runtime(root)
    try:
        env = rt.build(root, base=sys.executable)
    except rt.EnvError as e:
        print(f"  WARNING: the helper's Python environment was not built: {e}\n"
              "  The helper works without it, but keeps the API key in its config "
              "file rather\n  the system keychain, and cannot check or install "
              "updates. It tries again by\n  itself; `python3 -m absh.cli doctor` "
              f"in {root} says how it stands.")
        return False
    print(f"  environment ready: {env}")
    return True


# Run by the copy's own Python environment, which has keyring; the Python
# running install.py usually does not. A path, not an import of install.py's
# neighbours, so it is the installed copy's config.py that answers.
FORGET_KEY = ("import sys; sys.path.insert(0, sys.argv[1]); "
              "from absh import config; why = config.forget_keychain_key(); "
              "print(why or ''); sys.exit(1 if why else 0)")
# The keychain's own time limit is ten seconds a call (absh/config.py), and
# removing the key takes two calls; this is only for a Python that hangs.
FORGET_TIMEOUT = 45


def forget_key(root: Path, dry: bool):
    """Remove the helper's API key from the system keychain, best effort.

    Asked of the environment `current` names in the copy at `root`, or of
    this Python if it has none. A store that is locked, absent or does not
    answer in time is reported with what to remove by hand; it never stops
    the uninstall."""
    if dry:
        print("  would remove the API key from the system keychain")
        return
    py = None
    try:
        name = (root / ENV_DIR / "current").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        name = ""
    if name and all(c in "0123456789abcdef" for c in name):
        env = root / ENV_DIR / name
        cand = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if cand.exists():
            py = cand
    if not (root / "absh" / "config.py").is_file():
        return
    by_hand = ("  Remove the \"audiobookshelf-helper\" entry from the system "
               "keychain by hand if you no longer want it kept.")
    try:
        p = subprocess.run([str(py or sys.executable), "-I", "-c", FORGET_KEY, str(root)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=FORGET_TIMEOUT, cwd=str(root))
    except subprocess.TimeoutExpired:
        print("  the system keychain did not answer; the API key may still be in it.\n"
              + by_hand)
        return
    except OSError as e:
        print(f"  could not ask the system keychain ({e}).\n" + by_hand)
        return
    if p.returncode == 0:
        print("  removed the API key from the system keychain")
        return
    why = (p.stdout.strip().splitlines() or p.stderr.strip().splitlines() or ["unknown"])[-1]
    print(f"  did not remove the API key from the system keychain: {why}.\n" + by_hand)


def app_home(system: str = None) -> Path:
    """Where a downloaded release lives once installed: per user, and nowhere
    anyone tidies by hand. `absh update` replaces files wherever the running
    helper is, so updates land here too."""
    system = system or platform.system()
    home = Path.home()
    if system == "Darwin":
        return home / "Library" / "Application Support" / "Audiobookshelf Helper"
    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(home)
        return Path(base) / "Audiobookshelf Helper"
    base = os.environ.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(base) / "audiobookshelf-helper"


def is_checkout() -> bool:
    return _IDENTITY_DIR == HERE.parent / "extension"


def place(dry: bool, system: str = None) -> Path:
    """Put this release where it will stay, and return the host to register.

    The release's own files - not the folder they sit in, which after
    unzipping is often Downloads itself - are copied into a fresh folder and
    swapped in, so a reinstall replaces the old copy rather than layering
    over it. A checkout, and a copy already
    running from its home, stay where they are.
    """
    dest = app_home(system)
    if is_checkout() or (dest.exists() and HERE == dest.resolve()):
        return HOST_PY
    if dry:
        print(f"  would copy {HERE} -> {dest}")
        return dest / HOST_PY.name
    fresh = dest.with_name(dest.name + ".new")
    old = dest.with_name(dest.name + ".old")
    for leftover in (fresh, old):
        shutil.rmtree(leftover, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for rel in _release_files():
        (fresh / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / rel, fresh / rel)
    # The helper's Python environment is not part of the release: it is
    # built here, and kept across a reinstall rather than downloaded again.
    # It ends up at the same path it was built at, which a virtual
    # environment needs. If it cannot move (Windows, in use), it is left for
    # _copy_over to keep.
    if (dest / ENV_DIR).is_dir():
        try:
            (dest / ENV_DIR).rename(fresh / ENV_DIR)
        except OSError:
            pass
    try:
        if dest.exists():
            dest.rename(old)
        fresh.rename(dest)
    except OSError:
        # Windows will not rename a folder with a file open in it - a helper
        # the browser is running, or a shell sitting there. Copy over it
        # instead, and drop what the new release no longer has.
        _copy_over(fresh, dest)
        shutil.rmtree(fresh, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    host = dest / HOST_PY.name
    if (system or platform.system()) != "Windows":
        host.chmod(host.stat().st_mode | 0o111)
    print(f"  copied to {dest}")
    return host


def _release_files():
    """The files of the release beside this script, by absh/layout.py's list.

    Loaded by path: nothing is installed yet, and an absh package already
    importable from somewhere else would be some other copy's list.
    """
    import importlib.util
    # The list is one of the release's files: without it there is nothing to
    # check the rest against, which is the same thing to the person installing.
    listed = HERE / "absh" / "layout.py"
    if not listed.is_file():
        raise SystemExit("this release is incomplete, missing: absh/layout.py")
    spec = importlib.util.spec_from_file_location("absh_release_layout", listed)
    layout = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(layout)
    files = layout.release_files(HERE)
    missing = [rel for rel in files if not (HERE / rel).is_file()]
    if missing:
        raise SystemExit(f"this release is incomplete, missing: {', '.join(missing)}")
    return files


def _copy_over(src: Path, dest: Path):
    """Make dest hold exactly src's files, in place."""
    keep = {p.relative_to(src) for p in src.rglob("*") if p.is_file()}
    if dest.exists():
        for p in sorted(dest.rglob("*"), reverse=True):
            rel = p.relative_to(dest)
            if rel.parts[0] == ENV_DIR:
                continue                        # the environment: not the release's
            if p.is_file() and rel not in keep:
                try:
                    p.unlink()
                except OSError:
                    pass
            elif p.is_dir() and not any(p.iterdir()):
                p.rmdir()
    for rel in keep:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / rel, dest / rel)


def unplace(dry: bool, system: str = None):
    """Remove the installed copy, if there is one and it is not a checkout."""
    dest = app_home(system)
    if not dest.exists():
        return
    if dry:
        print(f"  would remove {dest}")
        return
    shutil.rmtree(dest, ignore_errors=True)
    print(f"  removed {dest}" if not dest.exists()
          else f"  could not remove {dest} - delete it by hand")


# ------------------------------------------------- sandboxed browsers (Linux)
#
# A Snap or Flatpak browser cannot start a program outside its sandbox itself.
# Ubuntu's Firefox Snap asks the desktop portal to do it: the portal reads the
# same ~/.mozilla/native-messaging-hosts manifest this writes, asks the user
# once, and starts the helper outside the sandbox. Elsewhere there is usually
# no such portal, and nothing here can make one - so this says what to expect
# rather than trying. See "Sandboxed browsers on Linux" in the README.

# Where each package shows up. Paths starting "~" are under the user's home.
SANDBOXES = [
    ("firefox", "snap", ["/snap/firefox/current"]),
    ("firefox", "flatpak", ["~/.var/app/org.mozilla.firefox",
                            "~/.local/share/flatpak/app/org.mozilla.firefox",
                            "/var/lib/flatpak/app/org.mozilla.firefox"]),
    ("chrome", "snap", ["/snap/chromium/current"]),
    ("chrome", "flatpak", ["~/.var/app/org.chromium.Chromium",
                           "~/.var/app/com.google.Chrome",
                           "~/.local/share/flatpak/app/org.chromium.Chromium",
                           "~/.local/share/flatpak/app/com.google.Chrome",
                           "/var/lib/flatpak/app/org.chromium.Chromium",
                           "/var/lib/flatpak/app/com.google.Chrome"]),
]

PORTAL = ("--dest", "org.freedesktop.portal.Desktop",
          "--object-path", "/org/freedesktop/portal/desktop")


def sandboxed_browsers(root: Path = Path("/"), home: Path = None):
    """[(browser, "snap" | "flatpak")] installed here, in SANDBOXES order."""
    home = home or Path.home()
    found = []
    for browser, kind, paths in SANDBOXES:
        for p in paths:
            where = home / p[2:] if p.startswith("~/") else root / p.lstrip("/")
            if where.exists():
                found.append((browser, kind))
                break
    return found


def portal_has_webextensions(run=None):
    """True, False, or None when there is no way to ask (no gdbus, no bus)."""
    import subprocess
    run = run or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=10))
    try:
        r = run(["gdbus", "introspect", "--session", *PORTAL])
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return "org.freedesktop.portal.WebExtensions" in r.stdout


# Whether Firefox asks the portal to start a helper: 0 never, 1 always,
# 2 when it finds one. Ubuntu's Snap ships it on; Flathub's Firefox does not.
PORTAL_PREF = "widget.use-xdg-desktop-portal.native-messaging"

# How the portal names each sandboxed Firefox when it records a choice.
PORTAL_APP = {"snap": "snap.firefox", "flatpak": "org.mozilla.firefox"}


def allow_command(kind: str = "snap", host_name: str = None) -> str:
    """Re-allow the helper for a sandboxed Firefox after "Don't allow". gdbus
    is on every Ubuntu desktop; the flatpak tool, which can do the same, is
    not always. The portal keys the choice by app, so a Snap and a Flatpak
    each need their own."""
    return ("gdbus call --session --dest org.freedesktop.impl.portal.PermissionStore "
            "--object-path /org/freedesktop/impl/portal/PermissionStore "
            "--method org.freedesktop.impl.portal.PermissionStore.SetPermission "
            f"webextensions true {host_name or HOST_NAME} {PORTAL_APP[kind]} \"['yes']\"")


def sandbox_advice(found, portal=None) -> str:
    """What to expect from each sandboxed browser found, or "" if none."""
    out = []
    for browser, kind in found:
        if (browser, kind) == ("firefox", "snap"):
            lines = ["Firefox here is a Snap. It reaches the helper through Ubuntu's "
                     "desktop portal: the first time the extension connects, Ubuntu "
                     "asks whether to allow it - choose Allow."]
            if portal is False:
                lines.append("  But this system's desktop portal has no WebExtensions "
                             "support, so the Snap cannot start the helper. Update "
                             "xdg-desktop-portal, or use Firefox from Mozilla's .deb.")
            lines += ["  If you chose Don't allow, run this, then restart Firefox:",
                      "    " + allow_command()]
            out.append("\n".join(lines))
        elif (browser, kind) == ("firefox", "flatpak") and portal is True:
            # Where the portal exists - Ubuntu's - a Flatpak uses it as a Snap
            # does, and the choice it remembers is keyed to the Flatpak's id.
            # But Flathub's Firefox does not use the portal unless told to:
            # its default leaves the pref off, where Ubuntu's Snap turns it on.
            out.append("\n".join([
                "Firefox here is a Flatpak, and this system's desktop portal can "
                "start the helper for it - but Flathub's Firefox does not use the "
                "portal until you tell it to. In Firefox, open about:config, set",
                f"    {PORTAL_PREF} = 1",
                "  and restart Firefox. The first time the extension connects, you "
                "are asked whether to allow it - choose Allow. This opens nothing "
                "else in Firefox's sandbox.",
                "  If you chose Don't allow, run this, then restart Firefox:",
                "    " + allow_command("flatpak")]))
        elif (browser, kind) == ("firefox", "flatpak"):
            out.append("Firefox here is a Flatpak. A Flatpak Firefox can start the helper "
                       "only through a desktop portal most systems do not have yet "
                       "(Ubuntu's does); without one, the extension will say the helper "
                       "is not installed. Use Firefox from your distribution or Mozilla "
                       "instead - or see \"Sandboxed browsers on Linux\" in the README, "
                       "which explains a workaround and what it costs.")
        elif browser == "chrome":
            # Not "Chromium from your distribution": on Ubuntu, apt's
            # chromium-browser installs the Snap, the very thing to get away
            # from. Google's own packages are no sandbox.
            name = "a Snap" if kind == "snap" else "a Flatpak"
            text = (f"Chromium or Chrome here is {name}, which cannot start the "
                    "helper, and the extension needs it. Install Chrome from Google "
                    "instead, from its .deb or .rpm at https://www.google.com/chrome/ "
                    "(on Ubuntu, apt's chromium-browser is itself the Snap).")
            if portal is not False:
                text += (" Or use Firefox: its Snap can start the helper through the "
                         "desktop portal on Ubuntu 22.04 or later.")
            out.append(text)
    return "\n\n".join(out)


def manifest_dirs(system: str, browser: str):
    home = Path.home()
    if system == "Darwin":
        base = home / "Library" / "Application Support"
        return {
            "firefox": [base / "Mozilla" / "NativeMessagingHosts"],
            "chrome": [
                base / "Google" / "Chrome" / "NativeMessagingHosts",
                base / "Chromium" / "NativeMessagingHosts",
            ],
        }[browser]
    if system == "Linux":
        cfg = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
        return {
            "firefox": [home / ".mozilla" / "native-messaging-hosts"],
            "chrome": [
                cfg / "google-chrome" / "NativeMessagingHosts",
                cfg / "chromium" / "NativeMessagingHosts",
            ],
        }[browser]
    if system == "Windows":
        # The path is recorded in the registry, so the file itself can live
        # anywhere - but it must live somewhere *per browser*. Firefox's
        # manifest carries allowed_extensions and Chrome's carries
        # allowed_origins; sharing one path meant installing both browsers
        # wrote Chrome's manifest over Firefox's and broke Firefox silently.
        # Local, not Roaming, AppData: the launcher beside each manifest names
        # this machine's interpreter and app_home, which mean nothing on
        # another machine a roaming profile syncs to. Not inside app_home
        # itself, because place() swaps that folder out whole on reinstall.
        return [windows_manifest_base(home) / browser]
    raise SystemExit(f"unsupported OS: {system}")


def windows_manifest_base(home: Path = None) -> Path:
    home = home or Path.home()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(home)
    return Path(base) / "abs-helper"


def legacy_windows_manifest_dir(browser: str) -> Path:
    """Where releases before the move to LOCALAPPDATA put the files, or None
    when that is the same place (no LOCALAPPDATA set)."""
    roaming = os.environ.get("APPDATA")
    if not roaming:
        return None
    old = Path(roaming) / "abs-helper" / browser
    return None if old == windows_manifest_base() / browser else old


def remove_legacy_windows_files(browser: str, dry: bool):
    """Delete the manifest and launcher an older release left in Roaming
    AppData. The registry key is rewritten to the new place either way, so
    these are only clutter - but clutter holding an old interpreter path."""
    old = legacy_windows_manifest_dir(browser)
    if old is None:
        return
    for f in (old / f"{HOST_NAME}.json", old / LAUNCHER_NAME):
        if f.exists():
            if dry:
                print(f"  would remove {f}")
            else:
                f.unlink()
                print(f"  removed {f}")
    if not dry:
        for d in (old, old.parent):
            try:
                d.rmdir()       # only if empty
            except OSError:
                pass


def host_command_path(system: str, manifest_dir: Path) -> Path:
    """What the manifest's "path" should point at on this OS.

    Always a generated launcher, never the .py itself: the browser starts the
    host with its own environment, so a shebang that says "env python3" is a
    coin flip. See write_posix_launcher.
    """
    return manifest_dir / (LAUNCHER_NAME if system == "Windows"
                           else POSIX_LAUNCHER_NAME)


def build_manifest(browser: str, chrome_ids, path: Path = None) -> dict:
    m = {
        "name": HOST_NAME,
        "description": "Audiobookshelf Helper native host",
        "path": str(path or HOST_PY),
        "type": "stdio",
    }
    if browser == "firefox":
        m["allowed_extensions"] = [GECKO_ID]
    else:
        m["allowed_origins"] = [f"chrome-extension://{i}/" for i in chrome_ids]
    return m


def bat_quote(path) -> str:
    """A path as one double-quoted word in a .bat file.

    Inside double quotes cmd takes & | < > ^ ( ) literally, but it still
    expands %NAME% - in a batch file even there - so a folder named "100%
    Books" would lose its percent sign. Doubling it is the documented escape.
    A double quote cannot appear in a Windows file name at all, so one here
    means a path from somewhere else, and quoting it is not possible.
    """
    s = str(path)
    if '"' in s:
        raise ValueError(f"a Windows path cannot contain a double quote: {s!r}")
    return '"' + s.replace("%", "%%") + '"'


def env_dir_for(host, flavour=Path):
    """Where the environment of the copy `host` belongs to lives: beside the
    absh package, which is beside absh_host.py in a release and one folder
    up from native/ in a checkout. `flavour` is the path type to build it
    with - PureWindowsPath for a .bat written by a test on another OS."""
    host = flavour(host)
    up = host.parent.parent
    in_checkout = (not Path(host.parent, "absh").is_dir()
                   and Path(up, "absh", "runtime.py").is_file())
    return (up if in_checkout else host.parent) / ENV_DIR


def write_windows_launcher(target: Path, host: Path = None, python: str = None,
                           env: Path = None):
    """A .bat that hands stdio straight through to the interpreter.

    The helper's own environment first, by the folder its `current` file
    names; then the Python it was installed with. The same guards as the
    POSIX launcher: the Python launcher `py -3` if the recorded interpreter
    has gone, and a line on stderr when the helper's files are missing
    rather than an exit with nothing said.
    """
    host_path = Path(host or HOST_PY)
    host = bat_quote(host_path)
    py = bat_quote(python or sys.executable)
    env = Path(env) if env else env_dir_for(host_path, PureWindowsPath)
    pointer = bat_quote(str(env) + "\\current")
    # %V% is expanded by cmd, so it goes in after quoting, which doubles
    # every % in the path itself. V is a hex name absh/runtime.py writes.
    venv_py = bat_quote(env)[:-1] + '\\%V%\\Scripts\\python.exe"'
    # The Python the environment was made from (absh/runtime.py, BASE).
    # Its python.exe is only a redirector to that one, and outlives it: once
    # the base is uninstalled it exits 103, "No Python at ...". So the base
    # is checked, and without it the Python below starts the helper, which
    # rebuilds the environment. "%B%" is safe in quotes: cmd expands it once,
    # before parsing, does not expand what it put in, and a Windows path
    # cannot hold the quote that would end it.
    base_rec = bat_quote(env)[:-1] + '\\%V%\\absh-base"'
    # Labels, not ( ) blocks: a ")" in a path - a user folder named
    # "Smith (Work)" - would close a block early.
    # Bytes, not text: written as text on Windows, every \r\n became \r\r\n.
    # UTF-8, with cmd told so first: it reads a batch file in the console's
    # code page, which garbles a path with an accented user name in it.
    target.write_bytes("\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        # A per-user registry setting can turn delayed expansion on for
        # every cmd, and then "!" in a quoted path is expanded too.
        "setlocal DisableDelayedExpansion",
        "rem generated by install.py - absolute interpreter, no PATH lookup",
        f"if not exist {host} goto gone",
        'set "V="',
        f"if exist {pointer} set /p V=<{pointer}",
        "if not defined V goto base",
        'set "B="',
        f"if exist {base_rec} set /p B=<{base_rec}",
        "if not defined B goto base",
        'if not exist "%B%" goto base',
        f"if not exist {venv_py} goto base",
        f"{venv_py} {host} %*",
        "exit /b %errorlevel%",
        ":base",
        f"if not exist {py} goto py",
        f"{py} {host} %*",
        "exit /b %errorlevel%",
        ":py",
        f"py -3 {host} %*",
        "exit /b %errorlevel%",
        ":gone",
        "echo Audiobookshelf Helper: its files are gone; download the helper app"
        " and run install.py again 1>&2",
        "exit /b 1",
        "",
    ]).encode("utf-8"))
    return target


def write_posix_launcher(target: Path, host: Path = None, python: str = None,
                         env: Path = None):
    """A tiny sh wrapper that execs an absolute interpreter.

    Pointing the manifest straight at absh_host.py and trusting its
    "#!/usr/bin/env python3" shebang is what broke: the browser launches a
    native host with its own minimal environment, not your shell's. If
    python3 only exists on your PATH - a conda or homebrew install, and on a
    Mac with no Command Line Tools there may be no /usr/bin/python3 at all -
    then env finds nothing, the host never starts, and the extension can only
    report that the port disconnected.

    Windows already worked this way because it has no shebangs. Now both do.

    The helper's own environment comes first: the folder its `current` file
    names (absh/runtime.py), if that has a python and the Python it was
    made from (its absh-base file) is still there. Without one - not built
    yet, or the Python it was made from removed - the Python below starts
    the helper, which builds the environment for next time.

    If that interpreter goes - a conda environment removed - the system's own
    python3 is tried before giving up, and either way stderr says why, which
    Firefox shows in its Browser Console.

    The paths go in through shlex.quote: inside double quotes sh still
    expands $, ` and \\, so a home folder with any of those in its name
    would have run part of it as a command.
    """
    host = host or HOST_PY
    env = Path(env) if env else env_dir_for(host)
    target.write_text(
        "#!/bin/sh\n"
        "# generated by install.py - absolute interpreter, no PATH lookup\n"
        f"PY={shlex.quote(str(python or sys.executable))}\n"
        '[ -x "$PY" ] || PY=/usr/bin/python3\n'
        f"ENV={shlex.quote(str(env))}\n"
        'V=\n'
        '[ -r "$ENV/current" ] && read -r V < "$ENV/current"\n'
        # Only a name absh/runtime.py could have written: hex, nothing else.
        'case "$V" in ""|*[!0-9a-f]*) V= ;; esac\n'
        'B=\n'
        '[ -n "$V" ] && [ -r "$ENV/$V/absh-base" ] && read -r B < "$ENV/$V/absh-base"\n'
        '[ -n "$V" ] && [ -x "$B" ] && [ -x "$ENV/$V/bin/python" ] && PY="$ENV/$V/bin/python"\n'
        f"HOST={shlex.quote(str(host))}\n"
        '[ -f "$HOST" ] || { echo "Audiobookshelf Helper: $HOST is gone;'
        ' download the helper app and run install.py again" >&2; exit 1; }\n'
        'exec "$PY" "$HOST" "$@"\n'
    )
    target.chmod(0o755)
    return target


def registry_key(browser: str) -> str:
    vendor = "Mozilla" if browser == "firefox" else "Google\\Chrome"
    return rf"Software\{vendor}\NativeMessagingHosts\{HOST_NAME}"


def write_windows_registry(browser: str, manifest_path: Path, remove: bool):
    import winreg  # noqa: available only on Windows
    key = registry_key(browser)
    if remove:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            print(f"  removed HKCU\\{key}")
        except FileNotFoundError:
            print(f"  (not present) HKCU\\{key}")
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(manifest_path))
    print(f"  registry HKCU\\{key} -> {manifest_path}")


def install(browser: str, chrome_ids, dry: bool, remove: bool, system: str = None,
            host: Path = None) -> int:
    system = system or platform.system()
    dirs = manifest_dirs(system, browser)
    wrote = 0
    for d in dirs:
        target = d / f"{HOST_NAME}.json"
        launcher = host_command_path(system, d)
        manifest = build_manifest(browser, chrome_ids, launcher)
        if remove:
            if dry:
                print(f"  would remove {target}")
            else:
                if target.exists():
                    target.unlink()
                    print(f"  removed {target}")
                if launcher.exists():
                    launcher.unlink()
                    print(f"  removed {launcher}")
        else:
            if dry:
                print(f"  would write {target}")
                print(f"  would write {launcher}")
            else:
                d.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(manifest, indent=2) + "\n")
                print(f"  wrote {target}")
                if system == "Windows":
                    write_windows_launcher(launcher, host)
                else:
                    write_posix_launcher(launcher, host)
                print(f"  wrote {launcher}")
            wrote += 1
        # Guarded on the *running* OS, not the target: tests exercise the
        # Windows file layout on Linux, where winreg does not exist.
        if system == "Windows" and not dry and platform.system() == "Windows":
            write_windows_registry(browser, target, remove)
    if system == "Windows":
        remove_legacy_windows_files(browser, dry)
    return wrote


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--browser", choices=["firefox", "chrome", "all"], default="all")
    ap.add_argument("--chrome-id", action="append", default=[],
                    help="Chrome extension id (repeatable). Required for Chrome; "
                         "find it at chrome://extensions with Developer mode on.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    a = ap.parse_args()

    if not HOST_PY.exists():
        raise SystemExit(f"host script not found: {HOST_PY}")
    if platform.system() != "Windows":
        HOST_PY.chmod(HOST_PY.stat().st_mode | 0o111)

    browsers = ["firefox", "chrome"] if a.browser == "all" else [a.browser]
    ids = a.chrome_id or DEFAULT_CHROME_IDS
    print(f"{'Uninstalling' if a.uninstall else 'Installing'} the helper app "
          f"({HOST_NAME}) on {platform.system()}")
    host = None if a.uninstall else place(a.dry_run)
    if host is not None:
        build_env(host, a.dry_run)
    for b in browsers:
        if b == "chrome" and not ids and not a.uninstall:
            print("  chrome: skipped - no id. Set chromeKey in "
                  "extension/identity.json, or pass --chrome-id <id>.")
            continue
        print(f"  [{b}]")
        install(b, ids, a.dry_run, a.uninstall, host=host)
    if a.uninstall:
        if a.browser == "all" and not is_checkout():
            # Before the copy goes: its environment is what can reach the
            # keychain. A checkout is a developer's, and so is its key.
            home = app_home()
            forget_key(home if (home / "absh").is_dir() else HERE, a.dry_run)
            unplace(a.dry_run)
    else:
        print()
        print(next_steps(host))
        if platform.system() == "Linux":
            found = [f for f in sandboxed_browsers() if a.browser in ("all", f[0])]
            portal = (portal_has_webextensions()
                      if any(b == "firefox" for b, _ in found) else None)
            advice = sandbox_advice(found, portal)
            if advice:
                print()
                print(advice)


def release_version():
    """The release this copy came from, or None in a checkout."""
    import re
    try:
        text = (HERE / "absh" / "version.py").read_text()
    except OSError:
        return None
    m = re.search(r'^RELEASE\s*=\s*"([^"]+)"', text, re.M)
    return m.group(1) if m and m.group(1) != "dev" else None


def next_steps(host: Path = None):
    """What to do after installing - for a downloaded release, or a checkout."""
    if is_checkout():                                   # a checkout: build and load
        return ("Next: restart the browser, then load the built extension\n"
                "  Firefox  about:debugging#/runtime/this-firefox -> "
                "extension/dist/firefox/manifest.json\n"
                "  Chrome   chrome://extensions -> Developer mode -> Load unpacked -> "
                "extension/dist/chrome")
    v = release_version()
    name = (lambda kind, ext: f"audiobookshelf-helper-{kind}-{v}.{ext}") if v else \
           (lambda kind, ext: f"audiobookshelf-helper-{kind}-<version>.{ext}")
    kept = ""
    if host and host.parent != HERE:
        kept = (f"Installed in {host.parent}.\n"
                f"You can delete {HERE} - nothing uses it now.\n\n")
    return (kept + "Next:\n"
            "  1. Quit and reopen your browser.\n"
            "  2. If the extension is not installed yet, from the same release:\n"
            f"     Firefox  open {name('firefox-extension', 'xpi')}\n"
            f"     Chrome   unzip {name('chrome-extension', 'zip')}, then\n"
            "              chrome://extensions -> Developer mode -> Load unpacked")


if __name__ == "__main__":
    main()
