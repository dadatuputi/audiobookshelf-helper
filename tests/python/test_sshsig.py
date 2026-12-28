"""SHA256SUMS.sshsig: the release signature in OpenSSH's SSHSIG format,
checked with the system's ssh-keygen (absh/signing.py)."""
import importlib.util
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from sshsig_keys import ROOT, TOOL, WHY_NOT, SshKey  # noqa: E402
from absh import signing  # noqa: E402

MANIFEST = signing.make_manifest("v1.2.3", {"audiobookshelf-helper-app-1.2.3.zip": "ab" * 32})


@unittest.skipUnless(TOOL, WHY_NOT)
class Verifies(unittest.TestCase):
    def setUp(self):
        self.key, self.other = SshKey(), SshKey()

    def tearDown(self):
        self.key.close()
        self.other.close()

    def test_a_genuine_signature_names_the_key_that_made_it(self):
        sig = self.key.sign(MANIFEST)
        kid = signing.verify_sshsig(MANIFEST, sig, [self.other.public, self.key.public], TOOL)
        self.assertEqual(kid, signing.key_id(self.key.public))

    def test_the_allowed_signers_line_is_the_key_ssh_keygen_wrote(self):
        pub = self.key.path.with_suffix(".pub").read_text().split()
        self.assertEqual(signing.ssh_public_key(self.key.public), f"{pub[0]} {pub[1]}")

    def refused(self, manifest, sig, keys):
        with self.assertRaises(signing.SignatureError):
            signing.verify_sshsig(manifest, sig, keys, TOOL)

    def test_a_changed_manifest(self):
        self.refused(MANIFEST + b"x", self.key.sign(MANIFEST), [self.key.public])

    def test_a_key_that_is_not_pinned(self):
        self.refused(MANIFEST, self.other.sign(MANIFEST), [self.key.public])

    def test_a_signature_made_for_another_purpose(self):
        # Same key, same bytes, another namespace (say, a git commit
        # signature): not a release signature.
        self.refused(MANIFEST, self.key.sign(MANIFEST, namespace="git"), [self.key.public])

    def test_a_damaged_signature(self):
        sig = bytearray(self.key.sign(MANIFEST))
        body = sig.index(b"\n") + 40
        sig[body] = ord("A") if sig[body] != ord("A") else ord("B")
        self.refused(MANIFEST, bytes(sig), [self.key.public])

    def test_what_is_not_an_ssh_signature(self):
        self.refused(MANIFEST, b"ed25519 abc def\n", [self.key.public])
        self.refused(MANIFEST, None, [self.key.public])

    def test_no_keys(self):
        self.refused(MANIFEST, self.key.sign(MANIFEST), [])

    def test_a_small_order_key_is_never_asked(self):
        identity = bytes([1]) + bytes(31)
        self.refused(MANIFEST, self.key.sign(MANIFEST), [identity])


class FindsTheTool(unittest.TestCase):
    """An ssh-keygen is used only if it passes a known-answer check."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="absh-fake-ssh-"))

    def fake(self, text, code):
        if os.name == "nt":
            self.skipTest("platform: a fake ssh-keygen here is a shell script")
        f = self.dir / f"ssh-keygen-{code}"
        f.write_text(f"#!/bin/sh\necho '{text}' >&2\nexit {code}\n")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
        return f

    def test_an_openssh_older_than_8_1_is_not_used(self):
        self.assertIsNone(signing.ssh_keygen([self.fake("illegal option -- Y", 1)]))

    def test_one_that_says_yes_to_anything_is_not_used(self):
        self.assertIsNone(signing.ssh_keygen([self.fake("Good signature", 0)]))

    def test_one_that_does_not_exist_is_not_used(self):
        self.assertIsNone(signing.ssh_keygen([self.dir / "nothing"]))

    @unittest.skipUnless(TOOL, WHY_NOT)
    def test_a_real_one_is(self):
        self.assertEqual(signing.ssh_keygen([self.dir / "nothing", self.fake("x", 0), TOOL]),
                         TOOL)

    @unittest.skipUnless(os.environ.get("CI") and sys.platform in ("linux", "darwin", "win32"),
                         "only CI's runners promise an ssh-keygen with SSHSIG")
    def test_ci_runners_have_one(self):
        # So the tests above that need one cannot all skip quietly on a
        # system where detection broke.
        self.assertIsNotNone(signing.ssh_keygen(), WHY_NOT)

    def test_one_that_ignores_which_signer_is_allowed_is_not_used(self):
        if os.name == "nt":
            self.skipTest("platform: a fake ssh-keygen here is a shell script")
        f = self.dir / "ssh-keygen-anykey"
        # Good for the test signature over the right bytes, whatever key
        # the allowed signers file names.
        f.write_text("#!/bin/sh\n[ \"$(cat)\" = 'audiobookshelf-helper ssh-keygen check' ] "
                     "&& exit 0\nexit 1\n")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
        self.assertIsNone(signing.ssh_keygen([f]))

    def test_the_known_answer_key_is_never_pinned(self):
        pinned = signing.read_pinned(ROOT / "absh" / "release_keys.py")
        for k in (signing._KAT_KEY, signing._KAT_OTHER):
            self.assertNotIn(signing.parse_key(k), pinned)

    def test_only_fixed_system_paths_are_looked_at(self):
        for p in signing._system_ssh_keygens():
            self.assertTrue(p.is_absolute(), p)


_spec = importlib.util.spec_from_file_location("sign_release", ROOT / "tools" / "sign_release.py")
SR = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SR)
HAS_CRYPTOGRAPHY = importlib.util.find_spec("cryptography") is not None


@unittest.skipUnless(TOOL and HAS_CRYPTOGRAPHY,
                     "the release signer needs ssh-keygen and cryptography (Linux, in CI)")
class Signs(unittest.TestCase):
    def test_the_signer_makes_what_the_helper_accepts(self):
        seed = os.urandom(32)
        sig = SR.sign_sshsig(seed, MANIFEST)
        self.assertTrue(sig.startswith(b"-----BEGIN SSH SIGNATURE-----"))
        self.assertEqual(signing.verify_sshsig(MANIFEST, sig, [signing.public_key(seed)], TOOL),
                         signing.key_id(signing.public_key(seed)))

    def test_one_key_two_formats(self):
        # SHA256SUMS.sig and SHA256SUMS.sshsig, made from the same secret,
        # are checked against the same pinned key.
        seed = os.urandom(32)
        pub = signing.public_key(seed)
        signing.verify(MANIFEST, signing.sign_manifest([seed], MANIFEST).encode(), [pub])
        signing.verify_sshsig(MANIFEST, SR.sign_sshsig(seed, MANIFEST), [pub], TOOL)

    def test_the_key_file_does_not_outlive_the_signature(self):
        before = set(Path(tempfile.gettempdir()).glob("absh-sign-*"))
        SR.sign_sshsig(os.urandom(32), MANIFEST)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("absh-sign-*")), before)


if __name__ == "__main__":
    unittest.main()
