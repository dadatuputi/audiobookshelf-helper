"""Replace this installation with the latest release, deliberately.

This is `absh update`, run by a person, not a background check. The helper is
the privileged half of this tool - it runs outside the browser sandbox with
your rights and writes to your filesystem - so it does not quietly fetch and
execute new code on its own schedule. You ask; it tells you what it found;
it swaps and proves the result starts before keeping it.

What makes an in-place swap safe here is the shape of the install: the
browser's manifest points at a launcher, and that launcher execs an absolute
interpreter against a fixed absh_host.py path. Replacing the files under that
path leaves both untouched, so nothing has to be re-registered.

What makes it safe to run at all is the signature. A digest GitHub reports is
computed by GitHub over whatever it was given, so anyone able to publish a
release publishes a matching one; it proves the download arrived intact and
nothing about who made it. So a release is installed only if its SHA256SUMS
is signed by a key the *installed* copy already pins (absh/release_keys.py),
the manifest names the tag that was fetched, and the archive's bytes match the
manifest. The private key is the RELEASE_SIGNING_KEY Actions secret, and only
the release workflow signs with it - the maintainer's choice, so that releasing
needs no manual step. So a signature proves a release came out of this
repository's release workflow: an asset swapped in afterwards, or a build from
anywhere else, is refused. It does not hold against someone who can run
workflows here or controls the maintainer's account; they can sign too. There is deliberately no switch to skip that: installing an unsigned
release is downloading a zip and running install.py, and a flag that does the
same thing from here would only be something to talk a person into typing.
"""
import hashlib
import json
import re
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from . import actionlog
from . import signing
from . import version as version_mod

REPO = "dadatuputi/audiobookshelf-helper"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
API = os.environ.get("ABSH_UPDATE_API", "https://api.github.com")
ASSET_PREFIX = "audiobookshelf-helper-app-"      # tools/release_version.py ASSETS

# What a usable archive has to contain. Checked before anything is replaced,
# so a release that packaged the wrong thing fails while the install is still
# whole.
REQUIRED = ("absh_host.py", "absh/__init__.py", "absh/host.py", "absh/version.py")


class UpdateError(Exception):
    """Anything that should stop the update with a sentence the user can act on.

    `reason` is a fixed word or two for what kind of failure it was. The
    action log records that, not the sentence: the sentence can name the
    install's folder or carry a network error's words, and the log holds
    names and kinds, never paths."""

    def __init__(self, message, reason="failed"):
        super().__init__(message)
        self.reason = reason


# Ceilings on what is read from the feed, all into memory. Each is many times
# what the real file is - the archive is well under 1 MB, the manifest and
# signature a few hundred bytes, a page of fifty releases about a megabyte -
# so they never get in the way of a genuine release, and a feed that answers
# with gigabytes cannot take the memory of the machine with it.
MAX_ARCHIVE = 100 * 1024 * 1024
MAX_SIGNED = 1024 * 1024            # SHA256SUMS and SHA256SUMS.sig
MAX_FEED = 10 * 1024 * 1024         # the release API's JSON


def _read_capped(r, limit, what):
    """The body of response `r`, refused if it is over `limit` bytes.

    Content-Length, when sent, refuses early; the read is capped regardless,
    because the header is the sender's claim and the body is what arrives."""
    declared = (r.headers.get("Content-Length") or "").strip()
    if declared.isdigit() and int(declared) > limit:
        raise UpdateError(f"{what} is {int(declared)} bytes, over the {limit}-byte limit",
                          reason="too large")
    raw = r.read(limit + 1)
    if len(raw) > limit:
        raise UpdateError(f"{what} is over the {limit}-byte limit", reason="too large")
    return raw


def _get(url, binary=False, timeout=30, limit=None, what=None):
    """GET `url`: parsed JSON, or the bytes if `binary`, at most `limit` bytes
    (MAX_FEED unless given)."""
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": f"absh/{version_mod.release()}",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = _read_capped(r, MAX_FEED if limit is None else limit,
                           what or "the release feed's answer")
    return raw if binary else json.loads(raw.decode("utf-8"))


def find_release(tag=None):
    """The release to install, and the native asset inside it.

    A tag can be named, which is how you go back to a known-good build - and
    the only way to exercise this at all before a newer release exists.

    Without one, the newest release this copy should be offered, as
    releases.latest chooses it. Not GitHub's own "latest": that skips
    prereleases by definition, so while every release is one it answers 404.
    """
    if not tag:
        from . import releases       # here, not at the top: it imports this module
        return releases.latest(installed_release())
    try:
        rel = _get(API + f"/repos/{REPO}/releases/tags/{tag}")
    except Exception as e:                          # network, 404, bad JSON
        raise UpdateError(f"could not reach the release feed: {e}", reason="release feed")
    if not isinstance(rel, dict):
        raise UpdateError("the release feed answered with something that is not a release",
                          reason="release feed")
    # Every signed release stays validly signed for good, so a feed that
    # answers a request for one tag with another release's genuine assets
    # would pass every check after this one - and an update to a newer tag
    # would quietly become a downgrade. What came back has to be what was
    # asked for.
    if rel.get("tag_name") != tag:
        raise UpdateError(
            f"asked for {tag}, the release feed answered with {rel.get('tag_name') or 'no tag'}; "
            "refusing a release that is not the one requested", reason="release feed")

    assets = [a for a in rel.get("assets", [])
              if a.get("name", "").startswith(ASSET_PREFIX)
              and a["name"].endswith(".zip")]
    if not assets:
        raise UpdateError(
            f"release {rel.get('tag_name', '?')} has no {ASSET_PREFIX}*.zip to install",
            reason="release feed")
    a = assets[0]
    by_name = {x.get("name"): x.get("browser_download_url")
               for x in rel.get("assets", [])}
    return {
        "tag": rel.get("tag_name", "?"),
        "name": a["name"],
        "url": a["browser_download_url"],
        # "sha256:abc..." when GitHub reports one; absent on older releases.
        # Informational only: see the module docstring for why it is not
        # what decides whether to install.
        "digest": (a.get("digest") or "").split(":")[-1] or None,
        "prerelease": bool(rel.get("prerelease")),
        # None on any release published before signing began, and on a new
        # one in the minutes between CI publishing it and the maintainer
        # attaching the signature.
        "manifest_url": by_name.get(signing.MANIFEST_NAME),
        "signature_url": by_name.get(signing.SIGNATURE_NAME),
        # The same manifest signed in OpenSSH's SSHSIG format, from the
        # release after v1.0.0-beta.9 on; checked with the system's
        # ssh-keygen where it has one (absh/signing.py).
        "sshsig_url": by_name.get(signing.SSHSIG_NAME),
    }


def install_root():
    """The directory holding absh_host.py and the absh package."""
    return Path(__file__).resolve().parent.parent


def installed_release(root=None):
    """The release string of the copy at `root`, read from its own files.

    Read from disk rather than taken from this module's import, because the
    thing being updated is the installation, not whatever happens to be on
    sys.path. In normal use they are the same file; keeping them distinct is
    what lets an update be exercised against a copy that is not the one
    running the test.
    """
    root = root or install_root()
    try:
        text = (root / "absh" / "version.py").read_text()
    except OSError:
        return "unknown"
    m = re.search(r'^RELEASE\s*=\s*"([^"]*)"', text, re.M)
    return m.group(1) if m else "unknown"


def refuse_reason(root=None):
    """Why this copy must not be updated in place, or None if it may be.

    A checkout is the important one: `absh update` in a working tree would
    overwrite the source someone is editing with a release tarball, and the
    version stamp says "dev" precisely so that is detectable.
    """
    root = root or install_root()
    if (root / ".git").exists():
        return (f"{root} is a git checkout - update it with git, not this. "
                "This command is for an installed copy of a release.")
    if installed_release(root) in ("dev", "unknown"):
        return ("this copy reports itself as \"dev\", so there is no version to "
                "update from; install a release first")
    if not os.access(root, os.W_OK):
        return f"{root} is not writable by you"
    if not signing.can_verify():
        # First: "cannot read the signing keys" would send someone to the
        # wrong fix.
        return _no_verifier(root)
    try:
        trusted_keys(root)
    except UpdateError as e:
        return str(e)
    return None


def _no_verifier(root):
    """Why this copy cannot check a signature yet, and what happens next."""
    from . import runtime
    st = runtime.status(root)
    lead = ("this copy cannot check a release's signature yet, so it will not "
            "install one: this system has no ssh-keygen that can (OpenSSH 8.1 or "
            "later), and the library that can (PyNaCl) lives in the helper's "
            "own Python environment, ")
    if st["state"] == "building":
        return lead + "which is being set up now. Try again in a minute."
    if st["state"] == "ready":
        return lead + ("which is ready; restart the browser (or run this from the "
                       "installed copy) so the helper starts in it.")
    if st["state"] == "failed":
        return lead + (f"which could not be set up: {st.get('reason')}. Fix that, "
                       "or run install.py from the latest release again.")
    if runtime.pointed_key(root):
        # There is one, for the helper's Python, and it cannot serve the
        # Python this runs on (activate would have moved there if it could).
        env, why = runtime.current_env(root)
        this = f"{sys.version_info[0]}.{sys.version_info[1]}, {sys.executable}"
        if env is not None:
            return lead + (f"which is ready in {env}, but this command is not "
                           f"running in it; run it as {runtime.env_python(env)} "
                           "-m absh.cli update.")
        return lead + (f"which has none for this Python ({this}), and the "
                       f"helper's own cannot be used: {why}. The helper builds a "
                       "new one when it next starts (restart the browser); or "
                       "run install.py from the latest release again.")
    return lead + ("which is not set up. It is built when the helper starts; "
                   "or run install.py from the latest release again.")


def trusted_keys(root=None):
    """The signing keys the copy at `root` pins, read before anything changes.

    From the installation's own absh/release_keys.py, the same way
    installed_release reads its version: what decides whether a release is
    genuine has to be the thing already on disk, never anything the release
    brings with it.
    """
    root = root or install_root()
    path = root / "absh" / "release_keys.py"
    try:
        keys = signing.read_pinned(path)
    except signing.SignatureError as e:
        raise UpdateError(
            f"cannot read the signing keys this copy trusts ({e}); reinstall it "
            f"from {RELEASES_PAGE}", reason="signing keys")
    if not keys:
        raise UpdateError(
            "this copy pins no release-signing key, so it cannot tell a genuine "
            "release from a forged one and will not install any. Download the "
            f"helper app ({ASSET_PREFIX}*.zip) from {RELEASES_PAGE} and run "
            "`python3 install.py` from it "
            "instead. (Maintainers: add the RELEASE_SIGNING_KEY secret and run the "
            "\"Pin release-signing key\" workflow, which pins its key in "
            "absh/release_keys.py.)", reason="signing keys")
    return keys


def verify_release(rel, root=None):
    """Check `rel`'s signature against the installed copy's keys.

    Returns {"sha256": the native archive's signed digest, "key": the id of the
    key that signed it}. Fetches only the manifest and its signature - a few
    hundred bytes - so `absh update --check` can say whether a release would
    be accepted without downloading the archive.
    """
    keys = trusted_keys(root)
    tag = rel["tag"]
    if not rel.get("manifest_url") or not (rel.get("signature_url") or rel.get("sshsig_url")):
        missing = (signing.SIGNATURE_NAME if rel.get("manifest_url")
                   else f"{signing.MANIFEST_NAME} or {signing.SIGNATURE_NAME}")
        raise UpdateError(
            f"release {tag} is not signed (it has no {missing}), so this copy will "
            "not install it. If it was published in the last few minutes, the "
            "signature may not be attached yet - try again later. Releases from "
            f"before signing began can only be installed by hand from {RELEASES_PAGE}.",
            reason="unsigned")
    # The system's ssh-keygen where it can, for the release's SSHSIG copy of
    # the signature: nothing the helper installed has to load for it. PyNaCl
    # for SHA256SUMS.sig otherwise - a system without such an ssh-keygen, or
    # a release from before SSHSIG.
    tool = signing.ssh_keygen() if rel.get("sshsig_url") else None
    if tool is None and not (rel.get("signature_url") and signing.available()):
        if rel.get("signature_url") or not signing.available():
            raise UpdateError(
                (f"release {tag} has no {signing.SSHSIG_NAME}, and "
                 if not rel.get("sshsig_url") else "") + _no_verifier(root),
                reason="signature")
        raise UpdateError(
            f"release {tag} is signed only in the SSHSIG format "
            f"({signing.SSHSIG_NAME}), and this system has no ssh-keygen that can "
            "check it (OpenSSH 8.1 or later), so this copy will not install it.",
            reason="signature")
    # SHA256SUMS.sig with PyNaCl is also tried when the SSHSIG copy cannot
    # be had or does not check out: against the same pinned keys, so no
    # weaker. It carries every key while one is being replaced (SSHSIG holds
    # only the new one), and a misbehaving ssh-keygen strands nobody.
    fallback = bool(rel.get("signature_url")) and signing.available()

    def fetch_sig():
        try:
            return _get(rel["signature_url"], binary=True, limit=MAX_SIGNED,
                        what=signing.SIGNATURE_NAME)
        except Exception as e:
            raise UpdateError(f"could not download release {tag}'s signature: {e}",
                              reason="download")

    try:
        manifest = _get(rel["manifest_url"], binary=True, limit=MAX_SIGNED,
                        what=signing.MANIFEST_NAME)
    except Exception as e:
        raise UpdateError(f"could not download release {tag}'s signature: {e}",
                          reason="download")
    signature = None
    if tool is not None:
        try:
            signature = _get(rel["sshsig_url"], binary=True, limit=MAX_SIGNED,
                             what=signing.SSHSIG_NAME)
        except Exception as e:
            if not fallback:
                raise UpdateError(f"could not download release {tag}'s signature: {e}",
                                  reason="download")
            tool = None
    if tool is None:
        signature = fetch_sig()

    try:
        if tool is not None:
            try:
                kid = signing.verify_sshsig(manifest, signature, keys, tool)
            except signing.SignatureError:
                if not fallback:
                    raise
                kid = signing.verify(manifest, fetch_sig(), keys)
        else:
            kid = signing.verify(manifest, signature, keys)
        signed_tag, digests = signing.parse_manifest(manifest)
    except signing.SignatureError as e:
        raise UpdateError(
            f"release {tag} failed its signature check: {e}. It will not be "
            "installed. If you trust it anyway, install it by hand from "
            f"{RELEASES_PAGE} - this command will not.", reason="signature")
    if signed_tag != tag:
        # A genuine manifest from one release attached to another: the
        # signature is real, the claim it is making here is not.
        raise UpdateError(
            f"release {tag} carries a signed manifest for {signed_tag}; refusing "
            "a signature that belongs to a different release", reason="signature")
    if rel["name"] not in digests:
        raise UpdateError(
            f"the signed manifest for {tag} does not list {rel['name']}, so "
            "there is nothing signed to install", reason="signature")
    return {"sha256": digests[rel["name"]], "key": kid}


def _extract(zip_path, dest):
    """Unpack, refusing entries that would land outside dest.

    Our own archive is flat and harmless, but the threat this command cannot
    otherwise address is a release that is not ours, and writing outside the
    install directory is the cheapest thing such an archive would try.

    extractall drops the permission bits the archive recorded, so a script
    packed executable comes out not, and a launcher or manifest pointing at
    it can no longer start it. The execute bits are put back - only those:
    the archive does not get to make anything setuid or world-writable.
    """
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest.resolve()) + os.sep):
                raise UpdateError(f"archive entry escapes the install: {info.filename}",
                                  reason="bad archive")
        z.extractall(dest)
        if os.name == "posix":
            for info in z.infolist():
                execs = (info.external_attr >> 16) & 0o111
                target = dest / info.filename
                if execs and not info.is_dir() and target.is_file():
                    target.chmod(target.stat().st_mode | execs)
    missing = [f for f in REQUIRED if not (dest / f).is_file()]
    if missing:
        raise UpdateError(f"archive is missing {', '.join(missing)}", reason="bad archive")
    return dest


def _frames(out):
    """Every length-prefixed JSON reply in a host's stdout, in order."""
    replies = []
    while len(out) >= 4:
        n = struct.unpack("<I", out[:4])[0]
        if len(out) < 4 + n:
            break
        replies.append(json.loads(out[4:4 + n].decode("utf-8")))
        out = out[4 + n:]
    return replies


def _self_check(root, timeout=30):
    """Start the new host and make it do real work, over its own protocol.

    A swap that leaves a helper which cannot start is worse than no update:
    the browser reports only that the port disconnected, and the UI that would
    explain it is the thing that stopped working. So the new code has to prove
    itself before the old code is discarded.

    Answering a ping proves it starts. Listing devices proves it can do the
    part that matters - dispatch a real command, load settings, and look at a
    volume - which a build that imports cleanly and then breaks on first use
    would not survive. It is pointed at a stand-in device made here, with a
    config path that does not exist, rather than at what is plugged in: the
    check must read nothing of the user's, must give the same answer whether
    or not a player is connected, and must not walk a large disk that happens
    to be mounted and time out on it, which would roll back a good build.
    """
    work = Path(tempfile.mkdtemp(prefix="absh-selfcheck-"))
    try:
        device = work / "PLAYER"
        (device / "AUDIOBOOKS" / "A Book").mkdir(parents=True)
        env = dict(os.environ,
                   ABSH_DEVICE_ROOTS=str(device),
                   ABSH_CONFIG=str(work / "no-config.json"))
        frames = b""
        # By request id: the helper answers ping and devices as they finish,
        # so the order they come back in is not promised.
        for msg in ({"cmd": "ping", "rid": 1}, {"cmd": "devices", "subdir": "AUDIOBOOKS", "rid": 2}):
            body = json.dumps(msg).encode("utf-8")
            frames += struct.pack("<I", len(body)) + body
        try:
            p = subprocess.run(
                [sys.executable, str(root / "absh_host.py")],
                input=frames, capture_output=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return "the new helper did not answer"
        try:
            replies = {r.get("rid"): r for r in _frames(p.stdout) if isinstance(r, dict)}
        except Exception as e:
            return f"the new helper's reply was unreadable: {e}"
        if not replies:
            return f"the new helper wrote nothing (exit {p.returncode})"
        if 1 not in replies:
            return f"the new helper did not answer a ping (exit {p.returncode})"
        if not replies[1].get("ok"):
            return f"the new helper refused a ping: {replies[1].get('error')}"
        if 2 not in replies:
            return f"the new helper answered a ping and then stopped (exit {p.returncode})"
        listed = replies[2]
        if not listed.get("ok"):
            return f"the new helper cannot list devices: {listed.get('error')}"
        seen = [d for d in listed.get("devices") or []
                if isinstance(d, dict) and Path(str(d.get("path"))) == device]
        if not seen or not seen[0].get("hasSubdir"):
            return "the new helper did not see a test device it was pointed at"
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def apply(tag=None, root=None, on_step=lambda _m: None):
    """Download, verify, swap, and prove it starts. Returns a summary dict.
    What it did, or why it would not, goes in the action log."""
    try:
        out = _apply(tag, root, on_step)
    except UpdateError as e:
        actionlog.record("update failed", tag=tag, why=e.reason)
        raise
    if out["updated"]:
        actionlog.record("update", installed=out["latest"], replaced=out["current"])
    return out


def _apply(tag, root, on_step):
    """See apply.

    Verification happens in full before the install is touched: the
    signature over the manifest by a key this copy already pins, the tag the
    manifest names, and the archive's bytes against the manifest. A failure
    at any of those leaves the installation exactly as it was.
    """
    root = root or install_root()
    why = refuse_reason(root)
    if why:
        raise UpdateError(why, reason="not updatable")

    from . import releases       # here, not at the top: it imports this module
    current = installed_release(root)
    rel = find_release(tag) if tag else releases.latest(current)
    order = releases.compare(rel["tag"], current)
    if not tag and (order == 0 or rel["tag"].lstrip("v") == current):
        return {"updated": False, "current": current, "latest": rel["tag"],
                "reason": "already on the latest release"}
    if not tag and order == -1:
        # Signed releases stay validly signed forever, so an old one being
        # presented as the latest is a downgrade, whoever arranged it. Going
        # back stays possible, but only when someone asks for it by name.
        return {"updated": False, "current": current, "latest": rel["tag"],
                "reason": f"newer than the latest release ({rel['tag']}); "
                          "name it with --tag to go back to it deliberately"}

    signed = verify_release(rel, root)
    on_step(f"signed by trusted key {signed['key']} for {rel['tag']}")

    on_step(f"downloading {rel['name']}")
    try:
        blob = _get(rel["url"], binary=True, timeout=120, limit=MAX_ARCHIVE,
                    what=rel["name"])
    except Exception as e:
        raise UpdateError(f"could not download {rel['name']}: {e}", reason="download")

    got = hashlib.sha256(blob).hexdigest()
    if got != signed["sha256"]:
        raise UpdateError(
            f"downloaded bytes do not match the digest in the signed manifest "
            f"({got[:12]}… vs {signed['sha256'][:12]}…) - this is not the "
            "archive that was signed, so it will not be installed", reason="digest mismatch")
    on_step("archive matches the signed manifest")

    work = Path(tempfile.mkdtemp(prefix="absh-update-"))
    backup = work / "backup"
    keep_work = False
    try:
        zip_path = work / rel["name"]
        zip_path.write_bytes(blob)
        new = _extract(zip_path, work / "new")

        # Keep what we are about to overwrite, so a helper that will not start
        # can be put back rather than left broken.
        backup.mkdir()
        for rel_path in _files_in(new):
            existing = root / rel_path
            if existing.is_file():
                (backup / rel_path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(existing, backup / rel_path)

        # Files the old copy never had are not in the backup, so a rollback
        # has to remove them by name or they outlive it.
        added = [p for p in _files_in(new) if not (root / p).is_file()]
        # Likewise directories: a rollback that left an empty folder the old
        # copy never had would not be the old copy.
        made = sorted({d for p in _files_in(new) for d in p.parents
                       if d != Path(".") and not (root / d).is_dir()})

        from . import runtime
        pointer = runtime.env_base(root) / runtime.POINTER
        try:
            # Bytes, so the rollback puts back exactly what was there,
            # line ending included (runtime.pointer_newline).
            pointed = pointer.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            pointed = None
        if not (new / "absh" / "runtime.py").is_file():
            # A release from before the keychain reads its key from the file
            # only. Going back to one (--tag) must not leave it without a key.
            from . import config as config_mod
            try:
                if config_mod.export_key_to_file():
                    on_step("moved the API key from the system keychain back to "
                            "the config file, where this release looks for it")
            except config_mod.KeyUnavailable as e:
                # Without it the older release would start with no key and
                # every request would fail; refuse before anything changes.
                raise UpdateError(
                    f"not installing {rel['tag']}: it reads the API key only from "
                    f"the config file, and {e}. Unlock or start the keychain and "
                    f"try again, or reinstall {rel['tag']} with its install.py and "
                    f"enter the key again", reason="key")
            except OSError as e:
                raise UpdateError(f"could not move the API key back to the config "
                                  f"file for {rel['tag']}: {e}", reason="key")

        on_step(f"replacing {current} with {rel['tag']}")
        try:
            _put(new, root)
        except OSError as e:
            # A file Windows holds open, a full disk, a permission: the swap
            # stopped partway and the install is half of each version. That
            # is as broken as a build that will not start, and gets the same
            # rollback.
            problem = f"could not replace the installed files ({e})"
        except BaseException:
            # Ctrl-C, or anything else nobody planned for, leaves the same
            # half-and-half install, and the backup is the only good copy.
            # Put it back before letting the interrupt go on its way, and if
            # that does not finish, keep the backup rather than delete it.
            try:
                _restore(backup, root, added, made)
            except BaseException:
                keep_work = True
            raise
        else:
            problem = _prepare_env(root, on_step) or _self_check(root)
        if problem:
            if pointed is not None:
                # The launcher goes back to the environment the old files use.
                try:
                    runtime._write_atomic(pointer, pointed, newline="")
                except OSError:
                    pass
            try:
                _restore(backup, root, added, made)
            except OSError as e:
                # Deleting the backup now would lose the only good copy.
                keep_work = True
                raise UpdateError(
                    f"{problem}, and could not put the previous version back "
                    f"either ({e}). The previous files are in {backup} - copy "
                    f"them over {root}, or run install.py from a release",
                    reason="rollback failed")
            raise UpdateError(f"{problem} - put the previous version back",
                              reason="rolled back")
    finally:
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)

    return {"updated": True, "current": current, "latest": rel["tag"],
            "prerelease": rel["prerelease"]}


def _prepare_env(root, on_step, timeout=None):
    """Build the new version's Python environment, by the new version's own
    absh/runtime.py, before the self-check runs in it. None, or the problem
    that rolls the update back - a version whose dependencies cannot be
    installed is not one to leave in place. Usually nothing to do: the
    environment is per requirements file, and most releases keep it."""
    from . import runtime
    script = root / "absh" / "runtime.py"
    if not script.is_file() or not runtime.requirements(root).is_file():
        return None
    on_step("setting up the helper's Python environment")
    try:
        p = subprocess.run(
            [runtime.base_python(), "-I", str(script), "build", str(root)],
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=timeout or runtime.BUILD_TIMEOUT + 60)
    except subprocess.TimeoutExpired:
        return "the new version's Python environment took too long to set up"
    except OSError as e:
        return f"could not set up the new version's Python environment ({e})"
    if p.returncode != 0:
        said = p.stderr.decode("utf-8", "replace").strip().splitlines()
        return said[-1] if said else (
            f"the new version's Python environment was not set up (exit {p.returncode})")
    return None


def _files_in(base):
    return sorted(p.relative_to(base) for p in base.rglob("*") if p.is_file())


def _put(src, root):
    """Copy every file under src over the installation at root.

    A file being replaced keeps any execute bit it had: install.py marks the
    host script executable, and a release archived somewhere that records no
    mode must not quietly take that away.

    Then the bytecode cache goes, wherever a file landed. Python reuses a .pyc
    when the source's mtime, to the second, and size match what it recorded -
    and a release's version.py is the same size as the one it replaces. A swap
    inside that second would leave the old code running from the cache, and
    the self-check that follows the swap would be vouching for it rather than
    for what was installed - and after a rollback, the cache could still hold
    the build that failed. A hash-checked or unchecked .pyc is worse still: nothing about
    the new source would invalidate it. Deleting it costs one recompile.
    """
    touched = set()
    for rel_path in _files_in(src):
        _put_one(src / rel_path, root / rel_path)
        touched.add((root / rel_path).parent)
    for d in touched:
        shutil.rmtree(d / "__pycache__", ignore_errors=True)


def _put_one(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    keep = dest.stat().st_mode & 0o111 if dest.is_file() else 0
    shutil.copy2(src, dest)
    if keep and os.name == "posix":
        dest.chmod(dest.stat().st_mode | keep)


def _same(a, b):
    # Not filecmp.cmp: it caches its answer by size and mtime, and a file
    # rewritten within the same timestamp would get the stale answer.
    try:
        if not b.is_file() or a.stat().st_size != b.stat().st_size:
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                x, y = fa.read(65536), fb.read(65536)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


def _restore(backup, root, added=(), made=()):
    """Put the backed-up files back, and remove the files and directories the
    new release added. Raises OSError naming the files that still differ.

    The swap usually failed on a file Windows holds open, and that file is
    still held and still the old one. So this goes file by file rather than
    stopping at the first error: a file that already matches its backup is
    left alone, a copy that fails is noted and the rest still go back, and
    the release's additions are removed whatever happened before. Only a file
    that ends up different from the old copy makes the rollback a failure -
    telling the user to restore by hand an install that is already back to
    the old version would only send them to do it needlessly.
    """
    failed = []
    dirs = {root}
    for rel_path in _files_in(backup):
        src, dest = backup / rel_path, root / rel_path
        dirs.add(dest.parent)
        if _same(src, dest):
            continue
        try:
            _put_one(src, dest)
        except OSError as e:
            if not _same(src, dest):
                failed.append(f"{rel_path}: {e}")
    for rel_path in added:
        dest = root / rel_path
        dirs.add(dest.parent)
        try:
            if dest.is_file():
                dest.unlink()
        except OSError as e:
            failed.append(f"{rel_path}: {e}")
    for d in dirs:
        shutil.rmtree(d / "__pycache__", ignore_errors=True)
    # Deepest first, so a directory is empty by the time its parent is tried.
    # One that is not empty holds a file already reported above, or one the
    # user put there; either way the directory itself is not worth failing on.
    for rel_dir in sorted(made, key=lambda d: len(d.parts), reverse=True):
        d = root / rel_dir
        shutil.rmtree(d / "__pycache__", ignore_errors=True)
        try:
            d.rmdir()
        except OSError:
            pass
    if failed:
        raise OSError("; ".join(failed))
