"""`absh update`, against a release feed that is served for real.

An updater is only worth having if a bad update cannot leave the helper
broken, and a forged one cannot be installed at all, so most of what is here
is the unhappy paths. Every one of them asserts the installation was left
alone, because "refused" means nothing if the files were already swapped.

- Provenance: no key pinned, no signature, a corrupted one, one by a key the
  install does not trust, a genuine one replayed onto another release, and an
  archive whose bytes are not the ones the manifest signed - with a digest
  GitHub would happily report for them.
- The archive: missing pieces, or entries that would write outside the install.
- The swap: a build that does not start, and one that starts and answers a
  ping but cannot do real work. Both must be rolled back.

The feed is a real HTTP server on localhost rather than a patched urlopen, so
the request, the JSON shape and the downloads are all exercised as written.
Every key is generated here and thrown away.
"""
import base64
import io
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import signing  # noqa: E402
from absh import update as U  # noqa: E402

# Throwaway keys. TRUSTED is what a test install pins by default; OTHER is
# a perfectly good key that nobody pinned.
TRUSTED, OTHER, NEXT = os.urandom(32), os.urandom(32), os.urandom(32)


def pin_line(*secrets):
    return [signing.format_key(signing.public_key(s)) for s in secrets]


def build_native_zip(dest: Path, release: str, break_host=False, escape=False,
                     drop=None, break_devices=False, blind_devices=False,
                     host_mode=None, extra=None):
    """The same archive tools/package.py produces, at a chosen version.

    `host_mode` records that permission for absh_host.py instead of whatever
    the checkout's file has, the way an archive built elsewhere might."""
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        if host_mode is None:
            z.write(ROOT / "native" / "absh_host.py", "absh_host.py")
        else:
            info = zipfile.ZipInfo("absh_host.py")
            info.external_attr = (0o100000 | host_mode) << 16
            z.writestr(info, (ROOT / "native" / "absh_host.py").read_bytes())
        z.write(ROOT / "native" / "install.py", "install.py")
        z.write(ROOT / "extension" / "identity.json", "identity.json")
        z.write(ROOT / "extension" / "identity.py", "identity.py")
        for f in sorted((ROOT / "absh").glob("*.py")):
            arc = f"absh/{f.name}"
            if drop and arc == drop:
                continue
            if f.name == "version.py":
                z.writestr(arc, f'RELEASE = "{release}"\n'
                                'def release():\n    return RELEASE\n'
                                'def is_release():\n    return RELEASE != "dev"\n')
            elif f.name == "host.py" and break_host:
                # Importable but fatal on startup, which is how a bad release
                # would actually present: the browser sees only a disconnect.
                z.writestr(arc, 'raise SystemExit("this build is broken")\n')
            elif f.name == "devices.py" and break_devices:
                # Starts, imports, answers a ping - and fails the first time
                # it is asked to look at a volume.
                z.writestr(arc, f.read_text() + '\n\ndef candidates(*a, **k):\n'
                                '    raise OSError("this build cannot read a volume")\n')
            elif f.name == "devices.py" and blind_devices:
                # Answers ok and lists nothing, wherever it is pointed.
                z.writestr(arc, f.read_text() + '\n\ndef roots(system=None):\n'
                                '    return []\n')
            else:
                z.write(f, arc)
        for arc, text in (extra or {}).items():
            z.writestr(arc, text)
        if escape:
            z.writestr("../escaped.txt", "should never be written")
    return dest


def native_name(tag):
    return f"audiobookshelf-helper-app-{tag.lstrip('v')}.zip"


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


class Feed:
    """A GitHub-shaped release feed, served over localhost.

    `assets` is every file attached to the release, by name. GitHub's own
    digest is reported for each one, computed over the bytes actually served -
    which is exactly why it proves nothing about who published them.
    """

    def __init__(self, tag, assets, prerelease=True):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/download/"):
                    name = urllib.parse.unquote(self.path[len("/download/"):])
                    if name not in assets:
                        self.send_error(404)
                        return
                    body, ctype = assets[name], "application/octet-stream"
                else:
                    release = {
                        "tag_name": tag, "prerelease": prerelease,
                        "assets": [{"name": n,
                                    "browser_download_url":
                                        f"http://{outer.host}/download/{urllib.parse.quote(n)}",
                                    "digest": f"sha256:{sha(b)}"}
                                   for n, b in assets.items()],
                    }
                    # The listing is how the latest is chosen (releases.py);
                    # anything else is asking for this one release.
                    listing = self.path.split("?")[0].endswith("/releases")
                    body = json.dumps([release] if listing else release).encode()
                    ctype = "application/json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = HTTPServer(("127.0.0.1", 0), H)
        self.host = f"127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    @property
    def api(self):
        return f"http://{self.host}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class UpdateCase(unittest.TestCase):
    """A throwaway installation, and a feed offering it something newer."""

    def install(self, release="1.0.0-alpha.1", keys=(TRUSTED,)):
        root = Path(self.tmp) / "install"
        (root / "absh").mkdir(parents=True)
        shutil.copy2(ROOT / "native" / "absh_host.py", root / "absh_host.py")
        for f in (ROOT / "absh").glob("*.py"):
            shutil.copy2(f, root / "absh" / f.name)
        (root / "absh" / "version.py").write_text(
            f'RELEASE = "{release}"\n'
            'def release():\n    return RELEASE\n'
            'def is_release():\n    return RELEASE != "dev"\n')
        self.pin(root, *keys)
        return root

    def pin(self, root, *secrets):
        (root / "absh" / "release_keys.py").write_text(
            "KEYS = " + json.dumps(pin_line(*secrets)) + "\n")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="absh-upd-")
        self.root = self.install()
        self.feeds = []
        self._api = U.API

    def tearDown(self):
        for f in self.feeds:
            f.close()
        U.API = self._api
        shutil.rmtree(self.tmp, ignore_errors=True)

    def release(self, tag="v1.0.0-alpha.2", manifest_tag=None, **kw):
        """A release's assets as CI publishes them: archives and SHA256SUMS."""
        z = build_native_zip(Path(self.tmp) / f"{tag}.zip", tag.lstrip("v"), **kw)
        native = z.read_bytes()
        chrome = b"stand-in for the chrome archive"
        chrome_name = f"audiobookshelf-helper-chrome-extension-{tag.lstrip('v')}.zip"
        manifest = signing.make_manifest(manifest_tag or tag, {
            native_name(tag): sha(native), chrome_name: sha(chrome)})
        return {native_name(tag): native, chrome_name: chrome,
                signing.MANIFEST_NAME: manifest}

    def sign(self, assets, *secrets):
        """...and the signature the maintainer attaches afterwards."""
        assets[signing.SIGNATURE_NAME] = signing.sign_manifest(
            secrets or (TRUSTED,), assets[signing.MANIFEST_NAME]).encode()
        return assets

    def publish(self, tag, assets):
        feed = Feed(tag, assets)
        self.feeds.append(feed)
        U.API = feed.api
        return feed

    def serve(self, tag="v1.0.0-alpha.2", **kw):
        """The ordinary case: a release, signed with the trusted key."""
        return self.publish(tag, self.sign(self.release(tag, **kw)))

    def assertUntouched(self):
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")

    def assertRefused(self, fragment, **kw):
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root, **kw)
        self.assertIn(fragment, str(e.exception))
        self.assertUntouched()
        return str(e.exception)


class Reads(UpdateCase):
    def test_reads_the_version_of_the_copy_being_updated(self):
        # Not the version of whatever absh happens to be imported: the thing
        # under update is an installation on disk.
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertEqual(U.installed_release(Path(self.tmp) / "nothing"), "unknown")

    def test_finds_the_native_asset_its_digest_and_its_signature(self):
        self.serve("v1.0.0-alpha.2")
        rel = U.find_release()
        self.assertEqual(rel["tag"], "v1.0.0-alpha.2")
        self.assertEqual(rel["name"], "audiobookshelf-helper-app-1.0.0-alpha.2.zip")
        self.assertEqual(len(rel["digest"]), 64)
        self.assertTrue(rel["manifest_url"].endswith("/SHA256SUMS"))
        self.assertTrue(rel["signature_url"].endswith("/SHA256SUMS.sig"))

    def test_a_named_tag_is_fetched_by_name(self):
        self.serve("v1.0.0-alpha.1")
        self.assertEqual(U.find_release("v1.0.0-alpha.1")["tag"], "v1.0.0-alpha.1")

    def test_trusted_keys_come_from_the_installation_on_disk(self):
        self.pin(self.root, TRUSTED, NEXT)
        self.assertEqual(U.trusted_keys(self.root),
                         [signing.public_key(TRUSTED), signing.public_key(NEXT)])


# Whether "this directory is read-only" is a thing that can be arranged here,
# and why not when it isn't. Decided at import, because the decorator below is
# evaluated when the class body runs: os.geteuid does not exist off POSIX, and
# reaching for it there takes the whole module out of the run rather than one
# test.
NO_WRITE_TEST = (
    "chmod does not make a directory unwritable on this platform"
    if os.name != "posix"
    else "root can write anywhere" if os.geteuid() == 0
    else "")


class Refuses(UpdateCase):
    def test_a_checkout(self):
        (self.root / ".git").mkdir()
        self.assertIn("git checkout", U.refuse_reason(self.root))

    def test_a_copy_with_no_release_to_update_from(self):
        (self.root / "absh" / "version.py").write_text('RELEASE = "dev"\n')
        self.assertIn("dev", U.refuse_reason(self.root))

    @unittest.skipIf(NO_WRITE_TEST, NO_WRITE_TEST)
    def test_an_install_it_cannot_write(self):
        self.root.chmod(0o555)
        try:
            self.assertIn("not writable", U.refuse_reason(self.root))
        finally:
            self.root.chmod(0o755)

    def test_an_archive_missing_what_it_needs(self):
        self.serve("v1.0.0-alpha.2", drop="absh/host.py")
        self.assertRefused("missing")

    def test_an_archive_that_would_write_outside_the_install(self):
        self.serve("v1.0.0-alpha.2", escape=True)
        self.assertRefused("escapes")
        self.assertFalse((Path(self.tmp) / "escaped.txt").exists())


class RefusesWithoutProvenance(UpdateCase):
    """Each of these is a release that anyone able to publish could make."""

    def test_a_copy_that_pins_no_key_says_what_to_do(self):
        self.pin(self.root)                     # KEYS = []
        self.serve("v1.0.0-alpha.2")
        why = U.refuse_reason(self.root)
        self.assertIn("pins no release-signing key", why)
        # The user is told the way round it, and the maintainer the fix.
        self.assertIn("install.py", why)
        self.assertIn("Pin release-signing key", why)
        self.assertIn("absh/release_keys.py", why)
        self.assertRefused("pins no release-signing key")

    def test_a_copy_whose_key_list_is_missing_pins_nothing(self):
        (self.root / "absh" / "release_keys.py").unlink()
        self.assertIn("pins no release-signing key", U.refuse_reason(self.root))

    def test_a_key_list_that_does_not_parse_is_not_read_as_empty(self):
        (self.root / "absh" / "release_keys.py").write_text('KEYS = ["ed25519:nonsense"]\n')
        self.assertIn("cannot read the signing keys", U.refuse_reason(self.root))

    def test_the_key_list_is_read_not_run(self):
        # The trust list is data. A file that would do something if imported
        # is read for its KEYS and nothing else.
        marker = Path(self.tmp) / "ran"
        (self.root / "absh" / "release_keys.py").write_text(
            f"open({str(marker)!r}, 'w').close()\nKEYS = {json.dumps(pin_line(TRUSTED))}\n")
        self.assertIsNone(U.refuse_reason(self.root))
        self.assertFalse(marker.exists())

    def test_an_unsigned_release(self):
        # Every release published before signing existed looks like this.
        self.publish("v1.0.0-alpha.2", self.release("v1.0.0-alpha.2"))
        why = self.assertRefused("is not signed")
        self.assertIn("by hand", why)

    def test_a_release_with_no_manifest_either(self):
        assets = self.release("v1.0.0-alpha.2")
        del assets[signing.MANIFEST_NAME]
        self.publish("v1.0.0-alpha.2", assets)
        self.assertRefused("is not signed")

    def test_a_corrupted_signature(self):
        assets = self.sign(self.release())
        line = assets[signing.SIGNATURE_NAME].decode().splitlines()
        kind, kid, sig = line[1].split()
        raw = bytearray(base64.b64decode(sig))
        raw[10] ^= 0x01
        line[1] = f"{kind} {kid} {base64.b64encode(bytes(raw)).decode()}"
        assets[signing.SIGNATURE_NAME] = ("\n".join(line) + "\n").encode()
        self.publish("v1.0.0-alpha.2", assets)
        self.assertRefused("has been altered")

    def test_a_manifest_changed_after_it_was_signed(self):
        assets = self.sign(self.release())
        assets[signing.MANIFEST_NAME] += (sha(b"x") + "  extra.zip\n").encode()
        self.publish("v1.0.0-alpha.2", assets)
        self.assertRefused("has been altered")

    def test_a_signature_by_a_key_this_copy_does_not_pin(self):
        self.publish("v1.0.0-alpha.2", self.sign(self.release(), OTHER))
        why = self.assertRefused("does not trust")
        self.assertIn(signing.key_id(signing.public_key(OTHER)), why)

    def test_a_signature_that_borrows_a_pinned_keys_id(self):
        # The id on the line only says which key to try; claiming the trusted
        # key's id with another key's signature is still a forgery.
        assets = self.sign(self.release(), OTHER)
        assets[signing.SIGNATURE_NAME] = assets[signing.SIGNATURE_NAME].replace(
            signing.key_id(signing.public_key(OTHER)).encode(),
            signing.key_id(signing.public_key(TRUSTED)).encode())
        self.publish("v1.0.0-alpha.2", assets)
        self.assertRefused("has been altered")

    def test_a_genuine_signature_replayed_onto_another_release(self):
        # Signed for real, for alpha.3 - and attached to a release calling
        # itself alpha.2. The signature verifies; the claim does not.
        assets = self.sign(self.release("v1.0.0-alpha.2", manifest_tag="v1.0.0-alpha.3"))
        self.publish("v1.0.0-alpha.2", assets)
        self.assertRefused("belongs to a different release")

    def test_an_archive_that_is_not_the_one_that_was_signed(self):
        # The manifest and signature are genuine; the archive beside them was
        # swapped afterwards. GitHub's digest matches the swapped bytes, as it
        # would for anyone who can upload an asset.
        assets = self.sign(self.release("v1.0.0-alpha.2"))
        other = build_native_zip(Path(self.tmp) / "other.zip", "9.9.9")
        assets[native_name("v1.0.0-alpha.2")] = other.read_bytes()
        self.publish("v1.0.0-alpha.2", assets)
        why = self.assertRefused("signed manifest")
        self.assertIn("digest", why)

    def test_a_manifest_that_does_not_list_the_archive(self):
        assets = self.release("v1.0.0-alpha.2")
        assets[signing.MANIFEST_NAME] = signing.make_manifest(
            "v1.0.0-alpha.2", {"audiobookshelf-helper-chrome-1.0.0-alpha.2.zip": sha(b"c")})
        self.publish("v1.0.0-alpha.2", self.sign(assets))
        self.assertRefused("does not list")

    def test_going_back_by_name_still_needs_a_signature(self):
        self.publish("v1.0.0-alpha.1", self.release("v1.0.0-alpha.1"))
        self.assertRefused("is not signed", tag="v1.0.0-alpha.1")


class RefusesAnotherTag(UpdateCase):
    """The feed answers a request for one tag with another release.

    Every signed release stays validly signed for good, so a feed that
    answers /tags/v9 with v1's genuine assets would pass every signature
    check and take the helper back to v1. What was asked for is checked
    against what came back before anything else is."""

    def test_find_release_refuses_a_release_it_did_not_ask_for(self):
        self.serve("v1.0.0-alpha.1")
        with self.assertRaises(U.UpdateError) as e:
            U.find_release("v1.0.0-alpha.9")
        self.assertIn("v1.0.0-alpha.9", str(e.exception))
        self.assertIn("v1.0.0-alpha.1", str(e.exception))

    def test_an_update_by_name_is_not_turned_into_a_downgrade(self):
        shutil.rmtree(self.root)
        self.root = self.install("1.0.0-alpha.3")
        self.serve("v1.0.0-alpha.2")
        with self.assertRaises(U.UpdateError) as e:
            U.apply(tag="v1.0.0-alpha.9", root=self.root)
        self.assertIn("asked for v1.0.0-alpha.9", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.3")


class RefusesOversizeDownloads(UpdateCase):
    """Nothing from the feed is read into memory without a ceiling. The
    ceilings are lowered here so the tests need not serve 100 MB."""

    def test_an_archive_over_the_cap(self):
        self.serve("v1.0.0-alpha.2")
        with mock.patch.object(U, "MAX_ARCHIVE", 1000):
            why = self.assertRefused("over the 1000-byte limit")
        self.assertIn(native_name("v1.0.0-alpha.2"), why)

    def test_a_manifest_or_signature_over_the_cap(self):
        self.serve("v1.0.0-alpha.2")
        with mock.patch.object(U, "MAX_SIGNED", 10):
            self.assertRefused("over the 10-byte limit")

    def test_a_feed_answer_over_the_cap(self):
        self.serve("v1.0.0-alpha.2")
        with mock.patch.object(U, "MAX_FEED", 50):
            self.assertRefused("over the 50-byte limit")

    def test_a_body_longer_than_its_header_said_is_still_capped(self):
        class Lying(io.BytesIO):
            headers = {"Content-Length": "5"}
        with self.assertRaises(U.UpdateError) as e:
            U._read_capped(Lying(b"x" * 100), 50, "a file")
        self.assertIn("over the 50-byte limit", str(e.exception))

    def test_a_body_at_the_cap_is_read(self):
        class Exact(io.BytesIO):
            headers = {}
        self.assertEqual(U._read_capped(Exact(b"x" * 50), 50, "a file"), b"x" * 50)


class Applies(UpdateCase):
    def test_swaps_the_installation_and_reports_it(self):
        self.serve("v1.0.0-alpha.2")
        steps = []
        out = U.apply(root=self.root, on_step=steps.append)
        self.assertTrue(out["updated"])
        self.assertEqual(out["current"], "1.0.0-alpha.1")
        self.assertEqual(out["latest"], "v1.0.0-alpha.2")
        # The installation on disk is the new one, and it still runs.
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.2")
        self.assertIsNone(U._self_check(self.root))
        self.assertTrue(any("signed by trusted key" in s for s in steps), steps)

    def test_says_so_rather_than_working_when_already_current(self):
        self.serve("v1.0.0-alpha.1")
        out = U.apply(root=self.root)
        self.assertFalse(out["updated"])
        self.assertIn("latest", out["reason"])

    def test_does_not_go_backwards_unless_asked_by_name(self):
        # An older release being presented as the latest - by mistake or by
        # someone who can mark releases - is not an update.
        shutil.rmtree(self.root)
        self.root = self.install("1.0.0-alpha.3")
        self.serve("v1.0.0-alpha.2")
        out = U.apply(root=self.root)
        self.assertFalse(out["updated"])
        self.assertIn("--tag", out["reason"])
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.3")

    def test_a_named_tag_installs_even_when_it_is_not_newer(self):
        # Going back to a known-good build is the point, and it is also the
        # only way to exercise any of this before a newer release exists.
        self.serve("v1.0.0-alpha.1")
        out = U.apply(tag="v1.0.0-alpha.1", root=self.root)
        self.assertTrue(out["updated"])

    def test_a_second_pinned_key_is_trusted_too(self):
        # Rotation, step two: a copy that pins both accepts the new key alone.
        self.pin(self.root, TRUSTED, NEXT)
        self.publish("v1.0.0-alpha.2", self.sign(self.release(), NEXT))
        self.assertTrue(U.apply(root=self.root)["updated"])

    def test_a_release_signed_by_old_and_new_keys_installs_on_either(self):
        # Rotation, step three: one release, two signatures, so a copy that
        # never learned the new key still verifies against the old one.
        self.publish("v1.0.0-alpha.2", self.sign(self.release(), NEXT, TRUSTED))
        self.assertTrue(U.apply(root=self.root)["updated"])

    def test_puts_the_old_version_back_when_the_new_one_will_not_start(self):
        """The failure this whole command has to survive."""
        self.serve("v1.0.0-alpha.2", break_host=True)
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root)
        self.assertIn("put the previous version back", str(e.exception))
        # Restored, and provably working rather than merely present.
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertIsNone(U._self_check(self.root),
                          "the helper does not start after the rollback")

    def test_puts_the_old_version_back_when_the_new_one_answers_but_cannot_work(self):
        # Starts, imports, answers ping. A ping-only check would keep it.
        self.serve("v1.0.0-alpha.2", break_devices=True)
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root)
        self.assertIn("cannot list devices", str(e.exception))
        self.assertIn("put the previous version back", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertIsNone(U._self_check(self.root))

    def test_puts_the_old_version_back_when_the_new_one_sees_nothing(self):
        self.serve("v1.0.0-alpha.2", blind_devices=True)
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root)
        self.assertIn("did not see a test device", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")


def installed_files(root):
    """Every file of an installation, less bytecode the swap is free to drop."""
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts)


def failing_copy(after, also_from=()):
    """shutil.copy2 that copies `after` files out of the new release and then
    fails the way a locked file or a full disk would - and fails every copy
    out of a directory named in `also_from` outright."""
    real = shutil.copy2
    count = [0]

    def copy2(src, dst, *a, **k):
        parts = Path(src).parts
        if any(d in parts for d in also_from):
            raise PermissionError(13, "Permission denied", str(dst))
        if "new" in parts:
            count[0] += 1
            if count[0] > after:
                raise OSError(28, "No space left on device", str(dst))
        return real(src, dst, *a, **k)
    return copy2


class SurvivesAFailedSwap(UpdateCase):
    """A swap can stop partway - a file Windows holds open, a full disk, a
    permission - and leave half of each version. That must be rolled back
    like a build that will not start, not left for the next launch to find."""

    def test_puts_the_old_version_back_when_copying_fails_partway(self):
        before = installed_files(self.root)
        self.serve("v1.0.0-alpha.2")
        with mock.patch.object(U.shutil, "copy2", failing_copy(after=4)):
            with self.assertRaises(U.UpdateError) as e:
                U.apply(root=self.root)
        self.assertIn("could not replace", str(e.exception))
        self.assertIn("No space left", str(e.exception))
        self.assertIn("put the previous version back", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        # Nothing of the new release is left behind, including files the old
        # copy never had (this install has no install.py or identity.json).
        self.assertEqual(installed_files(self.root), before)
        self.assertIsNone(U._self_check(self.root),
                          "the helper does not start after the rollback")

    def test_keeps_the_backup_and_says_where_when_the_rollback_fails_too(self):
        self.serve("v1.0.0-alpha.2")
        # Fail after absh/version.py has been replaced: a rollback that cannot
        # write back the files the swap actually changed has failed. (One that
        # meets only files still matching the old copy has nothing to do.)
        changed = len(list((ROOT / "absh").glob("*.py")))
        with mock.patch.object(U.shutil, "copy2",
                               failing_copy(after=changed, also_from=("backup",))):
            with self.assertRaises(U.UpdateError) as e:
                U.apply(root=self.root)
        msg = str(e.exception)
        self.assertIn("could not put the previous version back", msg)
        kept = Path(msg.split("previous files are in ")[1].split(" - ")[0])
        try:
            self.assertTrue((kept / "absh" / "version.py").is_file(), msg)
            self.assertIn("1.0.0-alpha.1", (kept / "absh" / "version.py").read_text())
        finally:
            shutil.rmtree(kept.parent, ignore_errors=True)



def interrupted_copy(after):
    """shutil.copy2 that copies `after` files out of the new release and then
    stops the way Ctrl-C would - not an OSError, so nothing expects it."""
    real = shutil.copy2
    count = [0]

    def copy2(src, dst, *a, **k):
        if "new" in Path(src).parts:
            count[0] += 1
            if count[0] > after:
                raise KeyboardInterrupt
        return real(src, dst, *a, **k)
    return copy2


class SurvivesAnInterruptedSwap(UpdateCase):
    """Ctrl-C, or any exception nobody planned for, can land in the middle of
    the swap too. The install is just as half-and-half as after a full disk,
    and the backup is the only good copy, so it must be put back - or kept -
    before the interrupt goes on its way."""

    def work_dirs(self):
        made = []
        real = tempfile.mkdtemp

        def mkdtemp(*a, **k):
            made.append(Path(real(*a, dir=self.tmp, **{x: y for x, y in k.items() if x != "dir"})))
            return str(made[-1])
        return made, mock.patch.object(U.tempfile, "mkdtemp", mkdtemp)

    def test_puts_the_old_version_back_and_still_stops(self):
        before = installed_files(self.root)
        self.serve("v1.0.0-alpha.2")
        made, patch = self.work_dirs()
        # Stop once absh/version.py has been replaced, so the swap did change
        # what is installed.
        changed = len(list((ROOT / "absh").glob("*.py")))
        with patch, mock.patch.object(U.shutil, "copy2", interrupted_copy(after=changed)):
            with self.assertRaises(KeyboardInterrupt):
                U.apply(root=self.root)
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertEqual(installed_files(self.root), before)
        self.assertIsNone(U._self_check(self.root))
        # Back in place, so the backup is no longer needed.
        self.assertFalse(made[0].exists())

    def test_keeps_the_backup_when_the_rollback_cannot_finish(self):
        self.serve("v1.0.0-alpha.2")
        made, patch = self.work_dirs()
        changed = len(list((ROOT / "absh").glob("*.py")))
        real = interrupted_copy(after=changed)

        def copy2(src, dst, *a, **k):
            if "backup" in Path(src).parts:
                raise PermissionError(13, "Permission denied", str(dst))
            return real(src, dst, *a, **k)
        with patch, mock.patch.object(U.shutil, "copy2", copy2):
            with self.assertRaises(KeyboardInterrupt):
                U.apply(root=self.root)
        self.assertTrue((made[0] / "backup" / "absh" / "version.py").is_file())
        self.assertIn("1.0.0-alpha.1",
                      (made[0] / "backup" / "absh" / "version.py").read_text())


def locked_copy(name):
    """shutil.copy2 that cannot write over the installed `name`, in either
    direction - the way Windows refuses a file some process holds open, for as
    long as it is held. Reading it into the backup still works."""
    real = shutil.copy2

    def copy2(src, dst, *a, **k):
        if Path(dst).name == name and "install" in Path(dst).parts:
            raise PermissionError(13, "The process cannot access the file", str(dst))
        return real(src, dst, *a, **k)
    return copy2


class RollsBackPastALockedFile(UpdateCase):
    """The locked file that stopped the swap is still locked when the rollback
    runs, and still the old one. The rollback must step past it rather than
    stop there and tell the user to restore by hand an install that is
    already back to the old version."""

    def test_a_file_locked_throughout_does_not_fail_the_rollback(self):
        before = installed_files(self.root)
        old_host = (self.root / "absh_host.py").read_bytes()
        self.serve("v1.0.0-alpha.2")
        # absh_host.py sorts after absh/version.py, so the swap has already
        # changed the version by the time it reaches the locked file.
        with mock.patch.object(U.shutil, "copy2", locked_copy("absh_host.py")):
            with self.assertRaises(U.UpdateError) as e:
                U.apply(root=self.root)
        msg = str(e.exception)
        self.assertIn("could not replace", msg)
        self.assertNotIn("could not put the previous version back", msg)
        self.assertIn("put the previous version back", msg)
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertEqual((self.root / "absh_host.py").read_bytes(), old_host)
        # The release's additions are gone too, though a copy failed first.
        self.assertEqual(installed_files(self.root), before)
        self.assertIsNone(U._self_check(self.root))

    def test_still_fails_when_a_changed_file_cannot_go_back(self):
        # version.py did change, so a rollback that cannot write it has not
        # put the old version back, and must say so.
        self.serve("v1.0.0-alpha.2", break_host=True)
        real = shutil.copy2

        def copy2(src, dst, *a, **k):
            if "backup" in Path(src).parts and Path(dst).name == "version.py":
                raise PermissionError(13, "Permission denied", str(dst))
            return real(src, dst, *a, **k)
        with mock.patch.object(U.shutil, "copy2", copy2):
            with self.assertRaises(U.UpdateError) as e:
                U.apply(root=self.root)
        msg = str(e.exception)
        self.assertIn("could not put the previous version back", msg)
        self.assertIn("version.py", msg)
        self.assertNotIn("host.py", msg.split("either (")[1].split(")")[0])
        kept = Path(msg.split("previous files are in ")[1].split(" - ")[0])
        shutil.rmtree(kept.parent, ignore_errors=True)
        # Everything else did go back.
        self.assertNotIn("this build is broken",
                         (self.root / "absh" / "host.py").read_text())


class RollsBackNewDirectories(UpdateCase):
    def test_a_directory_the_release_added_goes_with_it(self):
        before = installed_files(self.root)
        self.serve("v1.0.0-alpha.2", break_host=True,
                   extra={"absh/plugins/extra/one.py": "X = 1\n"})
        with self.assertRaises(U.UpdateError):
            U.apply(root=self.root)
        self.assertEqual(installed_files(self.root), before)
        self.assertFalse((self.root / "absh" / "plugins").exists())

    def test_its_bytecode_cache_goes_too_and_old_directories_stay(self):
        root = Path(self.tmp) / "r"
        backup = Path(self.tmp) / "b"
        (backup / "absh").mkdir(parents=True)
        (backup / "absh" / "a.py").write_text("old\n")
        (root / "absh" / "__pycache__").mkdir(parents=True)
        (root / "absh" / "a.py").write_text("new\n")
        (root / "keep").mkdir()                       # existed before
        new_dir = root / "absh" / "plugins"
        (new_dir / "__pycache__").mkdir(parents=True)
        (new_dir / "__pycache__" / "p.cpython-312.pyc").write_bytes(b"x")
        (new_dir / "p.py").write_text("p\n")
        U._restore(backup, root, added=[Path("absh/plugins/p.py")],
                   made=[Path("absh/plugins")])
        self.assertEqual((root / "absh" / "a.py").read_text(), "old\n")
        self.assertFalse(new_dir.exists())
        self.assertFalse((root / "absh" / "__pycache__").exists())
        self.assertTrue((root / "keep").is_dir())


class Environment(UpdateCase):
    """The helper's own Python environment (absh/runtime.py) and the update."""

    def failing_runtime(self, pointer_to=None):
        """This checkout's runtime.py, except that building fails as pip does
        when it cannot install a pinned dependency - after moving `current`,
        if asked, the way a build that got further would."""
        src = (ROOT / "absh" / "runtime.py").read_text(encoding="utf-8")
        tail = 'if __name__ == "__main__":\n    sys.exit(main())\n'
        self.assertIn(tail, src)
        move = (f"    (Path(sys.argv[2]) / ENV_DIR).mkdir(exist_ok=True)\n"
                f"    (Path(sys.argv[2]) / ENV_DIR / POINTER).write_text({pointer_to!r})\n"
                if pointer_to else "")
        return src.replace(tail, 'if __name__ == "__main__":\n' + move +
                           '    sys.exit("ERROR: no matching distribution for pynacl")\n')

    def test_refuses_when_it_cannot_check_a_signature(self):
        # No PyNaCl and no ssh-keygen that can check SSHSIG: nothing weaker
        # is tried in their place.
        with mock.patch.object(signing, "available", return_value=False), \
                mock.patch.object(signing, "ssh_keygen", return_value=None):
            why = U.refuse_reason(self.root)
        self.assertIn("PyNaCl", why)
        self.assertIn("will not install", why)

    def test_puts_the_old_version_back_when_the_new_environment_cannot_be_built(self):
        pointer = self.root / "absh-venv" / "current"
        pointer.parent.mkdir()
        pointer.write_text("0123456789abcdef\n")
        self.serve("v1.0.0-alpha.2", drop="absh/runtime.py", extra={
            "absh/runtime.py": self.failing_runtime(pointer_to="feedfacefeedface\n"),
            "absh/requirements.txt": "pynacl==0 --hash=sha256:" + "0" * 64 + "\n"})
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root)
        self.assertIn("no matching distribution for pynacl", str(e.exception))
        self.assertIn("put the previous version back", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertFalse((self.root / "absh" / "requirements.txt").exists())
        # The launcher is pointed back at the environment the old files use.
        self.assertEqual(pointer.read_text(), "0123456789abcdef\n")
        self.assertIsNone(U._self_check(self.root))

    def test_a_release_without_requirements_builds_nothing(self):
        self.serve("v1.0.0-alpha.2")
        with mock.patch.object(U.subprocess, "run", wraps=U.subprocess.run) as run:
            self.assertTrue(U.apply(root=self.root)["updated"])
        self.assertFalse(any("runtime.py" in " ".join(map(str, c.args[0]))
                             for c in run.call_args_list))

    def test_going_back_before_the_keychain_puts_the_key_in_the_file(self):
        # A release with no absh/runtime.py reads the key from the file only.
        self.serve("v1.0.0-alpha.2", drop="absh/runtime.py")
        from absh import config as config_mod
        with mock.patch.object(config_mod, "export_key_to_file", return_value=True) as ex:
            steps = []
            self.assertTrue(U.apply(root=self.root, on_step=steps.append)["updated"])
        ex.assert_called_once_with()
        self.assertTrue(any("back to the config file" in m for m in steps), steps)

    def test_going_back_before_the_keychain_without_the_key_is_refused(self):
        # The old release would find no key and the helper would stop
        # working, so nothing is replaced and the reason is given.
        self.serve("v1.0.0-alpha.2", drop="absh/runtime.py")
        from absh import config as config_mod
        why = config_mod.KeyUnavailable("the system keychain did not answer")
        with mock.patch.object(config_mod, "export_key_to_file", side_effect=why):
            with self.assertRaises(U.UpdateError) as e:
                U.apply(root=self.root)
        self.assertEqual(e.exception.reason, "key")
        self.assertIn("did not answer", str(e.exception))
        self.assertIn("v1.0.0-alpha.2", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")

    def test_a_release_with_the_keychain_leaves_the_key_where_it_is(self):
        self.serve("v1.0.0-alpha.2")
        from absh import config as config_mod
        with mock.patch.object(config_mod, "export_key_to_file") as ex:
            U.apply(root=self.root)
        ex.assert_not_called()


class ComparesBytes(unittest.TestCase):
    def test_a_file_rewritten_with_the_same_size_and_mtime_is_not_the_same(self):
        # filecmp caches by (size, mtime), so a file rewritten within the
        # same timestamp would be reported unchanged by an earlier answer.
        d = Path(tempfile.mkdtemp(prefix="absh-same-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        a, b = d / "a", d / "b"
        a.write_bytes(b"old bytes")
        b.write_bytes(b"old bytes")
        st = b.stat()
        self.assertTrue(U._same(a, b))
        b.write_bytes(b"new bytes")
        os.utime(b, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertFalse(U._same(a, b))

    def test_files_of_different_length_differ(self):
        d = Path(tempfile.mkdtemp(prefix="absh-same-"))
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        (d / "a").write_bytes(b"x" * 70000)
        (d / "b").write_bytes(b"x" * 70001)
        self.assertFalse(U._same(d / "a", d / "b"))
        self.assertFalse(U._same(d / "a", d / "missing"))
        self.assertTrue(U._same(d / "a", d / "a"))


from sshsig_keys import TOOL as SSH_TOOL, WHY_NOT as NO_SSH, SshKey  # noqa: E402


def no_pynacl():
    def refuse():
        raise signing.SignatureError("PyNaCl is not available")
    return mock.patch.object(signing, "_nacl", refuse)


@unittest.skipUnless(SSH_TOOL, NO_SSH)
class SshSig(UpdateCase):
    """SHA256SUMS.sshsig, checked with the system's ssh-keygen: preferred
    where there is one, and enough on its own without PyNaCl."""

    def setUp(self):
        super().setUp()
        self.ssh = SshKey()
        self.addCleanup(self.ssh.close)
        # The installation pins the ssh key beside TRUSTED.
        (self.root / "absh" / "release_keys.py").write_text(
            "KEYS = " + json.dumps(pin_line(TRUSTED) + [signing.format_key(self.ssh.public)])
            + "\n")

    def serve_both(self, sig_by=None, drop_sig=False, then=None):
        assets = self.sign(self.release("v1.0.0-alpha.2"), *(sig_by or (TRUSTED,)))
        if drop_sig:
            del assets[signing.SIGNATURE_NAME]
        assets[signing.SSHSIG_NAME] = self.ssh.sign(assets[signing.MANIFEST_NAME])
        if then:
            then(assets)
        return self.publish("v1.0.0-alpha.2", assets)

    def test_finds_the_sshsig_asset(self):
        self.serve_both()
        self.assertTrue(U.find_release()["sshsig_url"].endswith("/SHA256SUMS.sshsig"))

    def test_ssh_keygen_is_preferred(self):
        # SHA256SUMS.sig by a key nobody pinned: accepted all the same,
        # because the SSHSIG copy is the one checked.
        self.serve_both(sig_by=(OTHER,))
        steps = []
        self.assertTrue(U.apply(root=self.root, on_step=steps.append)["updated"])
        kid = signing.key_id(self.ssh.public)
        self.assertTrue(any(kid in s for s in steps), steps)

    def test_updates_without_pynacl(self):
        self.serve_both(drop_sig=True)
        with no_pynacl():
            self.assertIsNone(U.refuse_reason(self.root))
            self.assertTrue(U.apply(root=self.root)["updated"])

    def test_a_changed_manifest_is_refused(self):
        def change(assets):
            assets[signing.MANIFEST_NAME] += (sha(b"x") + "  extra.zip\n").encode()
        self.serve_both(then=change)
        self.assertRefused("has been altered")

    def resign(self, assets):
        other = SshKey()
        self.addCleanup(other.close)
        assets[signing.SSHSIG_NAME] = other.sign(assets[signing.MANIFEST_NAME])

    def test_an_sshsig_by_another_key_and_no_good_sig_is_refused(self):
        self.serve_both(sig_by=(OTHER,), then=self.resign)
        self.assertRefused("does not trust")

    def test_an_sshsig_by_another_key_and_no_pynacl_is_refused(self):
        self.serve_both(then=self.resign)
        with no_pynacl():
            self.assertRefused("has been altered")

    def test_a_good_sig_beside_an_sshsig_it_does_not_cover(self):
        # While a key is replaced, SHA256SUMS.sig carries both keys and
        # SHA256SUMS.sshsig only the new one; a copy pinning only the old
        # key still updates through the first.
        self.serve_both(then=self.resign)
        self.assertTrue(U.apply(root=self.root)["updated"])

    def test_an_sshsig_that_cannot_be_downloaded_falls_back(self):
        self.serve_both()
        real = U._get

        def flaky(url, *a, **kw):
            if url.endswith(signing.SSHSIG_NAME):
                raise OSError("connection reset")
            return real(url, *a, **kw)
        with mock.patch.object(U, "_get", flaky):
            self.assertTrue(U.apply(root=self.root)["updated"])

    def test_a_release_from_before_sshsig_still_needs_pynacl(self):
        self.serve()                                     # SHA256SUMS.sig only
        with no_pynacl():
            why = self.assertRefused("has no SHA256SUMS.sshsig")
            self.assertIn("PyNaCl", why)

    def test_falls_back_to_pynacl_without_ssh_keygen(self):
        self.serve_both()
        with mock.patch.object(signing, "ssh_keygen", lambda *a: None):
            steps = []
            self.assertTrue(U.apply(root=self.root, on_step=steps.append)["updated"])
            kid = signing.key_id(signing.public_key(TRUSTED))
            self.assertTrue(any(kid in s for s in steps), steps)

    def test_sshsig_only_and_no_ssh_keygen(self):
        self.serve_both(drop_sig=True)
        with mock.patch.object(signing, "ssh_keygen", lambda *a: None):
            self.assertRefused("no ssh-keygen that can check it")

    def test_neither_verifier_refuses_up_front(self):
        with no_pynacl(), mock.patch.object(signing, "ssh_keygen", lambda *a: None):
            why = U.refuse_reason(self.root)
        self.assertIn("check a release's signature", why)


class SelfCheck(UpdateCase):
    def test_does_not_depend_on_what_is_plugged_in_or_configured(self):
        # Whatever this machine has mounted or configured, the check looks
        # only at the stand-in it makes - so it passes in CI with no player,
        # and never reads a user's real device or settings.
        saved = {k: os.environ.get(k) for k in ("ABSH_DEVICE_ROOTS", "ABSH_CONFIG")}
        os.environ["ABSH_DEVICE_ROOTS"] = str(Path(self.tmp) / "nowhere")
        bad = Path(self.tmp) / "config.json"
        bad.write_text('{"subdir": "../../escape"}')
        os.environ["ABSH_CONFIG"] = str(bad)
        try:
            self.assertIsNone(U._self_check(self.root))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class Cli(UpdateCase):
    """`absh update --check`, run as a user would: from the installed copy."""

    def check(self):
        env = dict(os.environ, ABSH_UPDATE_API=U.API, NO_COLOR="1",
                   ABSH_CONFIG=str(Path(self.tmp) / "none.json"))
        return subprocess.run([sys.executable, "-m", "absh.cli", "update", "--check"],
                              cwd=str(self.root), env=env, capture_output=True,
                              text=True, timeout=60)

    def test_says_a_signed_release_is_good(self):
        self.serve("v1.0.0-alpha.2")
        p = self.check()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("signature   good", p.stdout)

    def test_says_an_unsigned_one_will_be_refused(self):
        self.publish("v1.0.0-alpha.2", self.release("v1.0.0-alpha.2"))
        p = self.check()
        self.assertEqual(p.returncode, 1)
        self.assertIn("not signed", p.stdout)
        self.assertNotIn("run `absh update`", p.stdout)


def unchecked_bytecode(root):
    """Compile the installed package into .pyc files Python will trust without
    looking at the source at all.

    The deterministic form of a hazard that is otherwise a race: an ordinary
    .pyc is reused when the source's mtime-to-the-second and size match, and
    a release's version.py is the same size as the one it replaces. Unchecked
    pycs are also what some packagers ship."""
    import importlib.util
    import py_compile
    for f in (root / "absh").glob("*.py"):
        py_compile.compile(str(f), cfile=importlib.util.cache_from_source(str(f)),
                           doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH)


class SwapsCleanly(UpdateCase):
    """What the swap leaves behind is the release, not traces of the old copy."""

    def test_old_bytecode_cannot_vouch_for_a_broken_build(self):
        # Without clearing the cache, the self-check imports the old, working
        # host.py from bytecode, passes, and the broken build is kept.
        unchecked_bytecode(self.root)
        self.serve("v1.0.0-alpha.2", break_host=True)
        with self.assertRaises(U.UpdateError) as e:
            U.apply(root=self.root)
        self.assertIn("put the previous version back", str(e.exception))
        self.assertEqual(U.installed_release(self.root), "1.0.0-alpha.1")
        self.assertIsNone(U._self_check(self.root), "the rollback does not start")

    def test_the_next_helper_runs_the_new_code_not_the_cached_old(self):
        unchecked_bytecode(self.root)
        self.serve("v1.0.0-alpha.2")
        self.assertTrue(U.apply(root=self.root)["updated"])
        p = subprocess.run(
            [sys.executable, "-c", "from absh import version; print(version.release())"],
            cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.stdout.strip(), "1.0.0-alpha.2", p.stderr)

    @unittest.skipIf(os.name != "posix", "execute bits are a POSIX permission")
    def test_an_executable_in_the_archive_comes_out_executable(self):
        # extractall drops the mode the archive recorded; a manifest pointing
        # at the script would then find nothing it can start.
        (self.root / "absh_host.py").chmod(0o644)
        self.serve("v1.0.0-alpha.2", host_mode=0o755)
        self.assertTrue(U.apply(root=self.root)["updated"])
        self.assertTrue(os.access(self.root / "absh_host.py", os.X_OK))

    @unittest.skipIf(os.name != "posix", "execute bits are a POSIX permission")
    def test_an_installed_executable_stays_executable(self):
        # install.py marks the host executable; an archive that records no
        # mode for it does not get to take that away.
        (self.root / "absh_host.py").chmod(0o755)
        self.serve("v1.0.0-alpha.2", host_mode=0o644)
        self.assertTrue(U.apply(root=self.root)["updated"])
        self.assertTrue(os.access(self.root / "absh_host.py", os.X_OK))

    @unittest.skipIf(os.name != "posix", "execute bits are a POSIX permission")
    def test_the_archive_cannot_grant_more_than_execute(self):
        (self.root / "absh_host.py").chmod(0o644)
        self.serve("v1.0.0-alpha.2", host_mode=0o4777)
        self.assertTrue(U.apply(root=self.root)["updated"])
        mode = (self.root / "absh_host.py").stat().st_mode
        self.assertFalse(mode & 0o4000, "setuid came from the archive")
        self.assertFalse(mode & 0o002, "world-writable came from the archive")


class Orders(unittest.TestCase):
    """The downgrade guard uses the same ordering as the choice of latest
    (releases.py, tested in full in test_host_update.py), so the two cannot
    disagree about which way is forward."""

    def test_release_strings_sort_as_releases(self):
        from absh import releases
        seq = ["1.0.0-alpha", "1.0.0-alpha.1", "v1.0.0-alpha.2", "1.0.0-alpha.10",
               "1.0.0-beta.1", "1.0.0-rc.1", "1.0.0", "1.0.1-alpha.1", "1.0.1", "1.10.0"]
        for older, newer in zip(seq, seq[1:]):
            self.assertEqual(releases.compare(older, newer), -1, (older, newer))
        self.assertIsNone(releases.compare("dev", "1.0.0"))


if __name__ == "__main__":
    unittest.main()
