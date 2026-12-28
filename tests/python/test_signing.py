"""The signature check `absh update` rests on: Ed25519, and the release format.

The arithmetic is PyNaCl's (libsodium). What is established here is that the
way signing.py uses it is RFC 8032's Ed25519 - section 7.1's test vectors,
byte for byte, which is also what makes a signature made now readable by the
plain-Python verifier in releases up to v1.0.0-beta.8 - and that it says no to
everything it should: a flipped bit anywhere, the wrong key, the
non-canonical encodings the RFC requires refusing, keys and R of small order
(which OpenSSL's Ed25519 would accept), and input of the wrong shape, which
must be a "no" rather than an exception.

Then the manifest and signature files, which are parsed strictly because they
are what the signature covers, and the trust list, which is read as data.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import signing  # noqa: E402

# The group order and the field prime, for building non-canonical encodings.
L = 2 ** 252 + 27742317777372353535851937790883648493
P = 2 ** 255 - 19

# RFC 8032 section 7.1: (secret key, public key, message, signature), in hex.
RFC8032 = {
    "TEST 1": (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bac"
        "c61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    "TEST 2": (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e"
        "458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    "TEST 3": (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290"
        "ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    "TEST 1024": (
        "f5e5767cf153319517630f226876b86c8160cc583bc013744c6bf255f5cc0ee5",
        "278117fc144c72340f67d0f2316e8386ceffbf2b2428c9c51fef7c597f1d426e",
        "08b8b2b733424243760fe426a4b54908632110a66c2f6591eabd3345e3e4eb98fa6e264bf09efe12"
        "ee50f8f54e9f77b1e355f6c50544e23fb1433ddf73be84d879de7c0046dc4996d9e773f4bc9efe57"
        "38829adb26c81b37c93a1b270b20329d658675fc6ea534e0810a4432826bf58c941efb65d57a338b"
        "bd2e26640f89ffbc1a858efcb8550ee3a5e1998bd177e93a7363c344fe6b199ee5d02e82d522c4fe"
        "ba15452f80288a821a579116ec6dad2b3b310da903401aa62100ab5d1a36553e06203b33890cc9b8"
        "32f79ef80560ccb9a39ce767967ed628c6ad573cb116dbefefd75499da96bd68a8a97b928a8bbc10"
        "3b6621fcde2beca1231d206be6cd9ec7aff6f6c94fcd7204ed3455c68c83f4a41da4af2b74ef5c53"
        "f1d8ac70bdcb7ed185ce81bd84359d44254d95629e9855a94a7c1958d1f8ada5d0532ed8a5aa3fb2"
        "d17ba70eb6248e594e1a2297acbbb39d502f1a8c6eb6f1ce22b3de1a1f40cc24554119a831a9aad6"
        "079cad88425de6bde1a9187ebb6092cf67bf2b13fd65f27088d78b7e883c8759d2c4f5c65adb7553"
        "878ad575f9fad878e80a0c9ba63bcbcc2732e69485bbc9c90bfbd62481d9089beccf80cfe2df16a2"
        "cf65bd92dd597b0707e0917af48bbb75fed413d238f5555a7a569d80c3414a8d0859dc65a46128ba"
        "b27af87a71314f318c782b23ebfe808b82b0ce26401d2e22f04d83d1255dc51addd3b75a2b1ae078"
        "4504df543af8969be3ea7082ff7fc9888c144da2af58429ec96031dbcad3dad9af0dcbaaaf268cb8"
        "fcffead94f3c7ca495e056a9b47acdb751fb73e666c6c655ade8297297d07ad1ba5e43f1bca32301"
        "651339e22904cc8c42f58c30c04aafdb038dda0847dd988dcda6f3bfd15c4b4c4525004aa06eeff8"
        "ca61783aacec57fb3d1f92b0fe2fd1a85f6724517b65e614ad6808d6f6ee34dff7310fdc82aebfd9"
        "04b01e1dc54b2927094b2db68d6f903b68401adebf5a7e08d78ff4ef5d63653a65040cf9bfd4aca7"
        "984a74d37145986780fc0b16ac451649de6188a7dbdf191f64b5fc5e2ab47b57f7f7276cd419c17a"
        "3ca8e1b939ae49e488acba6b965610b5480109c8b17b80e1b7b750dfc7598d5d5011fd2dcc5600a3"
        "2ef5b52a1ecc820e308aa342721aac0943bf6686b64b2579376504ccc493d97e6aed3fb0f9cd71a4"
        "3dd497f01f17c0e2cb3797aa2a2f256656168e6c496afc5fb93246f6b1116398a346f1a641f3b041"
        "e989f7914f90cc2c7fff357876e506b50d334ba77c225bc307ba537152f3f1610e4eafe595f6d9d9"
        "0d11faa933a15ef1369546868a7f3a45a96768d40fd9d03412c091c6315cf4fde7cb68606937380d"
        "b2eaaa707b4c4185c32eddcdd306705e4dc1ffc872eeee475a64dfac86aba41c0618983f8741c5ef"
        "68d3a101e8a3b8cac60c905c15fc910840b94c00a0b9d0",
        "0aab4c900501b3e24d7cdf4663326a3a87df5e4843b2cbdb67cbf6e460fec350aa5371b1508f9f45"
        "28ecea23c436d94b5e8fcd4f681e30a6ac00a9704a188a03"),
    "TEST SHA(abc)": (
        "833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
        "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
        # SHA-512("abc"), which is itself the message.
        "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a2192992a274fc1a8"
        "36ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f",
        "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ec"
        "fdfbc7c66431e0303dca179c138ac17ad9bef1177331a704"),
}


def vectors():
    for name, row in RFC8032.items():
        yield (name, *(bytes.fromhex(x) for x in row))


class Rfc8032(unittest.TestCase):
    def test_the_message_vectors_are_the_lengths_the_rfc_gives(self):
        lengths = {name: len(msg) for name, _, _, msg, _ in vectors()}
        self.assertEqual(lengths, {"TEST 1": 0, "TEST 2": 1, "TEST 3": 2,
                                   "TEST 1024": 1023, "TEST SHA(abc)": 64})

    def test_public_keys(self):
        for name, sk, pk, _, _ in vectors():
            with self.subTest(name):
                self.assertEqual(signing.public_key(sk), pk)

    def test_signatures(self):
        for name, sk, _, msg, sig in vectors():
            with self.subTest(name):
                self.assertEqual(signing.sign(sk, msg), sig)

    def test_verification(self):
        for name, _, pk, msg, sig in vectors():
            with self.subTest(name):
                self.assertTrue(signing.verify_one(pk, msg, sig))


class Refuses(unittest.TestCase):
    def setUp(self):
        _, self.sk, self.pk, self.msg, self.sig = list(vectors())[2]   # TEST 3

    def test_any_flipped_bit_in_the_signature(self):
        for i in range(0, 512, 7):
            bad = bytearray(self.sig)
            bad[i // 8] ^= 1 << (i % 8)
            self.assertFalse(signing.verify_one(self.pk, self.msg, bytes(bad)), i)

    def test_a_different_message(self):
        self.assertFalse(signing.verify_one(self.pk, self.msg + b"\x00", self.sig))
        self.assertFalse(signing.verify_one(self.pk, b"\xaf\x83", self.sig))

    def test_a_different_key(self):
        other = signing.public_key(os.urandom(32))
        self.assertFalse(signing.verify_one(other, self.msg, self.sig))

    def test_a_non_canonical_s(self):
        # S + L verifies under a sloppy implementation and is the same
        # signature in every way that matters; RFC 8032 requires refusing it.
        s = int.from_bytes(self.sig[32:], "little") + L
        self.assertLess(s, 2 ** 256)
        bad = self.sig[:32] + s.to_bytes(32, "little")
        self.assertFalse(signing.verify_one(self.pk, self.msg, bad))

    def test_a_non_canonical_point(self):
        # y >= p is not a valid encoding even when y - p would be.
        bad = (P + 1).to_bytes(32, "little")
        self.assertFalse(signing.verify_one(bad, self.msg, self.sig))

    def test_input_of_the_wrong_shape_is_a_no_not_an_exception(self):
        for pk, sig in ((self.pk[:31], self.sig), (self.pk, self.sig[:63]),
                        (self.pk + b"\x00", self.sig), (b"", b""),
                        ("not bytes", self.sig), (self.pk, None)):
            self.assertFalse(signing.verify_one(pk, self.msg, sig))

    def test_round_trip_with_fresh_keys(self):
        for n in (0, 1, 100, 5000):
            sk, msg = os.urandom(32), os.urandom(n)
            self.assertTrue(signing.verify_one(signing.public_key(sk), msg, signing.sign(sk, msg)))


# The eight points of small order on edwards25519, in canonical encoding (the
# list libsodium refuses). Each is a valid point; together with the base point
# they generate the whole curve, whose order is 8 * L.
SMALL_ORDER = [bytes.fromhex(h) for h in (
    "0100000000000000000000000000000000000000000000000000000000000000",   # 1, the identity
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",   # 2
    "0000000000000000000000000000000000000000000000000000000000000000",   # 4
    "0000000000000000000000000000000000000000000000000000000000000080",   # 4
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",   # 8
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03fa",   # 8
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",   # 8
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc85",   # 8
)]
IDENTITY = SMALL_ORDER[0]
P = 2 ** 255 - 19


class SmallOrderTable(unittest.TestCase):
    """has_small_order is the check used where PyNaCl is not: every small
    order point, in every encoding libsodium refuses for that reason, is in
    it, and ordinary keys are not."""

    def encodings(self):
        for A in SMALL_ORDER:
            y = int.from_bytes(A, "little") & ((1 << 255) - 1)
            for yy in {y, y + P} if y + P < (1 << 255) else {y}:
                for sign in (0, 1 << 255):
                    yield (yy | sign).to_bytes(32, "little")

    def test_every_small_order_encoding_is_in_the_table(self):
        for enc in self.encodings():
            self.assertTrue(signing.has_small_order(enc), enc.hex())
            self.assertFalse(signing.is_valid_public_key(enc), enc.hex())

    def test_ordinary_keys_are_not(self):
        for _ in range(64):
            self.assertFalse(signing.has_small_order(signing.public_key(os.urandom(32))))


class SmallOrder(unittest.TestCase):
    """Points outside the prime-order group, which RFC 8032 leaves to the verifier.

    Verification here is the RFC's cofactorless equation, [s]B = R + [h]A. With
    A of small order, [h]A is one of eight points whatever the message, so a
    signature can be built without any private key: A = identity and
    R = identity, s = 0 satisfies the equation for every message. A key like
    that in release_keys.py would let anyone sign any release. So keys must be
    of prime order, and R must not be of small order, which is what libsodium
    checks too.
    """

    def test_the_identity_key_signs_nothing(self):
        forged = IDENTITY + bytes(32)
        for msg in (b"", b"any release at all", os.urandom(100)):
            self.assertFalse(signing.verify_one(IDENTITY, msg, forged))

    def test_no_small_order_key_verifies_anything(self):
        msg = b"a release"
        for A in SMALL_ORDER:
            for R in SMALL_ORDER:
                for s in (0, 1):
                    sig = R + s.to_bytes(32, "little")
                    self.assertFalse(signing.verify_one(A, msg, sig), (A.hex(), R.hex(), s))

    # Both made with the plain-Python Ed25519 this project used to carry
    # (absh/ed25519.py, removed under K1), whose internals could build them.

    # A' = A + T, T of order 2, for the key with seed bytes(range(32)): a key
    # that is not of prime order. With h even, [h]T vanishes, so the holder of
    # A's secret made this signature over b"a release", which satisfies the
    # verification equation under A' - one key, two encodings. Only the
    # prime-order check can refuse it.
    MIXED_KEY = bytes.fromhex(
        "ea5ef8400c31ef41e28f22e718b43f66981b29cf645af2a0e223799bedaace47")
    MIXED_SIG = bytes.fromhex(
        "c9a3f86aae465f0e56513864510f3997561fa2c9e85ea21dc2292309f3cd6022"
        "c4e92aa99f5350f7747adf931c95f3d10a2c2dc87c346792f63ae0254b10610a")
    # R = identity and s = h * a for the same seed's real key: the equation
    # holds, but it is not a signature the RFC's signer would ever produce.
    SMALL_R_SIG = bytes.fromhex(
        "0100000000000000000000000000000000000000000000000000000000000000"
        "f455b984c1aded952e529d7c6972589221f7502098a9baac47f82594d4c01a0e")

    def test_a_key_with_a_small_order_component_is_refused(self):
        self.assertFalse(signing.is_valid_public_key(self.MIXED_KEY))
        self.assertFalse(signing.verify_one(self.MIXED_KEY, b"a release", self.MIXED_SIG))
        with self.assertRaises(signing.SignatureError):
            signing.parse_pinned(f'KEYS = ["{signing.format_key(self.MIXED_KEY)}"]\n')

    def test_a_small_order_r_is_refused(self):
        A = signing.public_key(bytes(range(32)))
        self.assertFalse(signing.verify_one(A, b"a release", self.SMALL_R_SIG))

    def test_a_pinned_small_order_key_is_an_error_not_a_key(self):
        # Refused when the trust list is read, so a bad line fails loudly
        # (and fails the shipped-list test) instead of quietly never matching.
        for A in SMALL_ORDER:
            src = f'KEYS = ["{signing.format_key(A)}"]\n'
            with self.assertRaises(signing.SignatureError, msg=A.hex()):
                signing.parse_pinned(src)

    def test_ordinary_keys_still_verify(self):
        for _ in range(8):
            sk, msg = os.urandom(32), os.urandom(40)
            pk = signing.public_key(sk)
            self.assertTrue(signing.verify_one(pk, msg, signing.sign(sk, msg)))
            self.assertEqual(signing.parse_pinned(f'KEYS = ["{signing.format_key(pk)}"]\n'), [pk])


class TestPinnedWithoutLibrary(unittest.TestCase):
    """Packaging only counts the pinned keys, on CI runners that do not have
    PyNaCl, so reading the list can be done by parsing alone. Anything that
    verifies still checks every key's point, because verify_one does."""

    def setUp(self):
        self.pk = signing.public_key(bytes(range(32)))
        self.src = f'KEYS = ["{signing.format_key(self.pk)}"]\n'

    def no_library(self):
        def refuse():
            raise signing.SignatureError("PyNaCl is not available")
        return mock.patch.object(signing, "_nacl", refuse)

    def test_parsing_alone_needs_no_library(self):
        with self.no_library():
            self.assertEqual(signing.parse_pinned(self.src, check_points=False), [self.pk])
            # The default still checks, by table: a helper that verifies
            # with ssh-keygen alone reads its keys this way.
            self.assertEqual(signing.parse_pinned(self.src), [self.pk])
            for A in SMALL_ORDER:
                with self.assertRaises(signing.SignatureError):
                    signing.parse_pinned(f'KEYS = ["{signing.format_key(A)}"]\n')

    def test_parsing_alone_still_refuses_what_is_not_a_key(self):
        with self.no_library():
            for bad in ('KEYS = ["ed25519:abc"]\n', 'KEYS = [1]\n', "KEYS = 1\n", "X = []\n"):
                with self.assertRaises(signing.SignatureError, msg=bad):
                    signing.parse_pinned(bad, check_points=False)

    def test_an_unchecked_small_order_key_still_verifies_nothing(self):
        for A in SMALL_ORDER:
            keys = signing.parse_pinned(f'KEYS = ["{signing.format_key(A)}"]\n',
                                        check_points=False)
            sig = ("# audiobookshelf-helper release signature v1\n"
                   f"ed25519 {signing.key_id(A)} " + "A" * 86 + "==\n").encode()
            with self.assertRaises(signing.SignatureError):
                signing.verify(b"a release", sig, keys)

    def test_read_pinned_passes_it_on(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "release_keys.py")
            path.write_text(self.src, encoding="utf-8")
            with self.no_library():
                self.assertEqual(signing.read_pinned(path, check_points=False), [self.pk])


def _openssl_ed25519():
    """openssl, if it is on PATH and can make Ed25519 signatures, else None."""
    exe = shutil.which("openssl")
    if not exe:
        return None
    with tempfile.TemporaryDirectory() as d:
        key, msg = Path(d, "k.pem"), Path(d, "m")
        msg.write_bytes(b"x")
        try:
            subprocess.run([exe, "genpkey", "-algorithm", "ed25519", "-out", str(key)],
                           check=True, capture_output=True, timeout=30)
            subprocess.run([exe, "pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", str(msg)],
                           check=True, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None
    return exe


@unittest.skipUnless(_openssl_ed25519(), "no openssl with Ed25519 on PATH")
class AgainstOpenSSL(unittest.TestCase):
    """Signatures from an independent implementation still verify, and only them."""

    def test_openssl_signatures_verify_and_tampered_ones_do_not(self):
        exe = shutil.which("openssl")
        with tempfile.TemporaryDirectory() as d:
            key, pub, msgf = Path(d, "k.pem"), Path(d, "k.der"), Path(d, "m")
            for i in range(6):
                subprocess.run([exe, "genpkey", "-algorithm", "ed25519", "-out", str(key)],
                               check=True, capture_output=True, timeout=30)
                subprocess.run([exe, "pkey", "-in", str(key), "-pubout", "-outform", "DER",
                                "-out", str(pub)], check=True, capture_output=True, timeout=30)
                pk = pub.read_bytes()[-32:]     # SubjectPublicKeyInfo ends in the raw key
                msg = os.urandom(1 + i * 37)    # openssl 3.0 refuses an empty -rawin input
                msgf.write_bytes(msg)
                sig = subprocess.run([exe, "pkeyutl", "-sign", "-rawin", "-inkey", str(key),
                                      "-in", str(msgf)], check=True, capture_output=True,
                                     timeout=30).stdout
                self.assertEqual(len(sig), 64)
                self.assertTrue(signing.verify_one(pk, msg, sig), i)
                self.assertFalse(signing.verify_one(pk, msg + b"!", sig), i)
                bad = bytearray(sig)
                bad[i] ^= 1
                self.assertFalse(signing.verify_one(pk, msg, bytes(bad)), i)


class Manifest(unittest.TestCase):
    DIGESTS = {"b.zip": "1" * 64, "a.zip": "2" * 64}

    def test_round_trips_and_names_its_tag(self):
        data = signing.make_manifest("v1.2.3", self.DIGESTS)
        self.assertEqual(signing.parse_manifest(data), ("v1.2.3", self.DIGESTS))
        lines = data.decode().splitlines()
        self.assertEqual(lines[:2], [signing.MANIFEST_HEADER, "# tag v1.2.3"])
        # sha256sum -c format below the comments, sorted so it is stable.
        self.assertEqual(lines[2:], ["2" * 64 + "  a.zip", "1" * 64 + "  b.zip"])

    def test_refuses_anything_it_does_not_understand(self):
        good = signing.make_manifest("v1.2.3", self.DIGESTS)
        for bad in (b"", good.replace(b"manifest v1", b"manifest v2"),
                    good.replace(b"# tag v1.2.3", b"# tag"),
                    good + b"# a comment the signer may not have read\n",
                    good + b"1" * 64 + b"  a.zip\n",                  # listed twice
                    good + b"3" * 64 + b"  ../escape.zip\n",
                    good + b"3" * 64 + b" c.zip\n",                   # one space
                    good.replace(b"\n", b"\r\n"),
                    b"\xff" + good):
            with self.assertRaises(signing.SignatureError, msg=bad[:80]):
                signing.parse_manifest(bad)

    def test_will_not_write_a_name_it_could_not_read_back(self):
        for name in ("has space.zip", "dir/a.zip", ""):
            with self.assertRaises(signing.SignatureError):
                signing.make_manifest("v1", {name: "0" * 64})


class Signature(unittest.TestCase):
    def setUp(self):
        self.a, self.b = os.urandom(32), os.urandom(32)
        self.manifest = signing.make_manifest("v1", {"x.zip": "0" * 64})

    def test_verifies_against_whichever_pinned_key_signed(self):
        sig = signing.sign_manifest([self.a, self.b], self.manifest).encode()
        for keys in ([signing.public_key(self.a)], [signing.public_key(self.b)]):
            self.assertIn(signing.verify(self.manifest, sig, keys),
                          {signing.key_id(k) for k in keys})

    def test_refuses_with_no_keys_at_all(self):
        sig = signing.sign_manifest([self.a], self.manifest).encode()
        with self.assertRaises(signing.SignatureError):
            signing.verify(self.manifest, sig, [])

    def test_refuses_a_malformed_signature_file(self):
        keys = [signing.public_key(self.a)]
        for bad in (b"", b"ed25519 abc def\n", (signing.SIGNATURE_HEADER + "\n").encode(),
                    (signing.SIGNATURE_HEADER + "\nrsa abc def\n").encode(),
                    (signing.SIGNATURE_HEADER + "\ned25519 abc !!!\n").encode()):
            with self.assertRaises(signing.SignatureError):
                signing.verify(self.manifest, bad, keys)


class PinnedKeys(unittest.TestCase):
    def write(self, text):
        d = Path(tempfile.mkdtemp(prefix="absh-keys-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        (d / "release_keys.py").write_text(text)
        return d / "release_keys.py"

    def test_reads_the_list(self):
        pk = signing.public_key(os.urandom(32))
        path = self.write(f'"""doc"""\nKEYS = [\n    "{signing.format_key(pk)}",  # someone\n]\n')
        self.assertEqual(signing.read_pinned(path), [pk])

    def test_the_shipped_list_parses(self):
        # Empty until the maintainer pins a key, but always readable.
        signing.read_pinned(ROOT / "absh" / "release_keys.py")

    def test_a_missing_file_is_no_keys(self):
        self.assertEqual(signing.read_pinned(Path(tempfile.gettempdir()) / "no-such-keys.py"), [])

    def test_anything_else_is_an_error_not_an_empty_list(self):
        for text in ("KEYS = [", "NOT_KEYS = []\n", "KEYS = some_function()\n",
                     "KEYS = 'ed25519:abc'\n", "KEYS = [1]\n", 'KEYS = ["ed25519:AAAA"]\n',
                     'KEYS = ["rsa:AAAA"]\n'):
            with self.assertRaises(signing.SignatureError, msg=text):
                signing.read_pinned(self.write(text))


if __name__ == "__main__":
    unittest.main()
