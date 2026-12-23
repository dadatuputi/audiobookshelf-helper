#!/usr/bin/env python3
"""
Turn a git tag into the version strings each store will actually accept.

The two browsers disagree about what a version may look like, and neither
accepts semver prereleases as written:

  Chrome   1 to 4 dot-separated integers, 0-65535. "1.0.0-alpha.1" is rejected
           outright, so the prerelease is folded into a fourth component.
  Firefox  the same shape: 1 to 4 integers of at most 9 digits, no leading
           zeros. Letters used to be allowed - 1.0.0a1 even sorted *below*
           1.0.0, which is exactly the ordering a prerelease wants - but
           Mozilla removed them, and web-ext lint now rejects the old form
           as VERSION_FORMAT_INVALID. So both stores get the same numbers.

That costs the prerelease ordering: 1.0.0.1 sorts *above* 1.0.0 for both.
It does not matter here because a prerelease never reaches either store's
listed channel - Firefox prereleases are signed unlisted and carry no
update_url, so nothing auto-updates across the two.

    python3 tools/release_version.py v1.0.0-alpha.1
    python3 tools/release_version.py v1.0.0-alpha.1 --field chrome
"""
import argparse, json, re, sys

TAG = re.compile(r"""
    ^v?
    (?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)
    (?:-(?P<kind>alpha|beta|rc)\.?(?P<num>0|[1-9]\d*)?)?
    $""", re.X)
# No leading zeros in the number, as semver requires: rc.01 read as rc.1
# would give version strings that no longer match the tag. A bare 0 still
# matches so that it gets the clearer "1 to 99" error below.

# Keeps prereleases ordered among themselves inside Chrome's fourth component.
# Each kind owns a block of 100, so the number has to stay within 1-99: 0 would
# make alpha.0 x.y.z.0, which browsers read as the stable x.y.z, and 100 would
# run into the next kind's block (alpha.101 and beta.1 both x.y.z.101).
OFFSET = {"alpha": 0, "beta": 100, "rc": 200}
MAX_NUM = 99

# What both stores will accept: 1-4 integers, <=9 digits, no leading zeros.
VALID = re.compile(r"^(0|[1-9]\d{0,8})(\.(0|[1-9]\d{0,8})){0,3}$")


# What each release file is called, by what it is for. Someone choosing from
# the release page reads these names and nothing else, so they say it plainly:
# which browser an extension is for, and that the helper is an app for the
# computer. tools/package.py makes them; tools/verify_release.py checks them.
PROJECT = "audiobookshelf-helper"
ASSETS = {
    "app": "app",                                      # the helper; install.py
    "chrome": "chrome-extension",
    "firefox": "firefox-extension-unsigned",           # what AMO signs
    "source": "source-code",                           # for AMO's source review
}
XPI = "firefox-extension"                              # AMO's signed build of it


def asset_name(kind: str, semver: str) -> str:
    return f"{PROJECT}-{ASSETS[kind]}-{semver}.zip"


def xpi_name(semver: str) -> str:
    return f"{PROJECT}-{XPI}-{semver}.xpi"


def parse_tag(tag: str) -> dict:
    m = TAG.match((tag or "").strip())
    if not m:
        raise ValueError(
            f"tag {tag!r} is not vMAJOR.MINOR.PATCH[-alpha|beta|rc[.N]]")
    major, minor, patch = m.group("major"), m.group("minor"), m.group("patch")
    kind, num = m.group("kind"), int(m.group("num") or 1)
    base = f"{major}.{minor}.{patch}"

    if not kind:
        return {"tag": tag, "semver": base, "base": base, "prerelease": False,
                "kind": "", "firefox": base, "chrome": base}

    if not 1 <= num <= MAX_NUM:
        raise ValueError(
            f"tag {tag!r}: prerelease number must be 1 to {MAX_NUM}, got {num}")
    ordinal = OFFSET[kind] + num
    return {
        "tag": tag,
        "semver": f"{base}-{kind}.{num}",
        "base": base,
        "prerelease": True,
        "kind": kind,
        # Both stores take the same numeric form; see the note above on why
        # the fourth component sorting above the base is harmless here.
        "firefox": f"{base}.{ordinal}",
        "chrome": f"{base}.{ordinal}",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tag")
    ap.add_argument("--field", help="print just this field")
    a = ap.parse_args()
    try:
        info = parse_tag(a.tag)
    except ValueError as e:
        sys.exit(str(e))
    if a.field:
        v = info[a.field]
        print(json.dumps(v) if isinstance(v, bool) else v)
    else:
        print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
