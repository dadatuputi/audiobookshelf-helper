"""What a signed release looks like, and how to tell whether one is ours.

A release carries one manifest, SHA256SUMS, listing the sha256 and name of
every archive the workflow built, and one detached signature over it,
SHA256SUMS.sig, made by the release workflow with the key held in the
RELEASE_SIGNING_KEY Actions secret. Signing the list rather than each file keeps it to one signature
per release however many archives there are, and keeps the manifest readable
by `sha256sum -c`, which ignores the "#" lines.

The manifest names its tag. Without that, a genuine signature over an old
release's manifest could be attached to a new release and still verify; with
it, the updater can insist the manifest it was handed is for the release it
asked for.

    # audiobookshelf-helper release manifest v1
    # tag v1.0.0
    <sha256>  audiobookshelf-helper-app-1.0.0.zip
    ...

The signature file has one line per key, so a release can be signed by an
old and a new key at once while installed copies move from one to the other:

    # audiobookshelf-helper release signature v1
    ed25519 <key id> <base64 signature>

Each release also carries the same manifest's signature in OpenSSH's
standard SSHSIG format, SHA256SUMS.sshsig, made with the same key. A helper
checks that one with the system's own `ssh-keygen -Y verify` (OpenSSH 8.1
or later, at a fixed system path, never one found on PATH) whenever the
system has it: the system's own packaged tool, so nothing the helper
installed has to load, and nothing has to be set up first. Where there is no such ssh-keygen
(Windows without its OpenSSH client feature, RHEL 8's OpenSSH 8.0, minimal
Linux installs), and for releases from before SSHSIG, it checks
SHA256SUMS.sig with PyNaCl as before.

The arithmetic for SHA256SUMS.sig is PyNaCl's (libsodium), installed in the
helper's own environment (absh/runtime.py). libsodium refuses a public key or an R of
small order, which matters here: OpenSSL's Ed25519 accepts the identity
point as a key with one fixed signature for every message. Pinned keys are
also checked to be points of the prime-order group. With neither PyNaCl
nor a usable ssh-keygen nothing verifies: the error says why, and `absh
update` refuses rather than fall back to anything weaker.

Nothing here decides which keys to trust. That is the installed copy's
absh/release_keys.py, read by the updater from the installation it is about
to replace - never from the release being installed, which would let a
release vouch for itself.
"""
import ast
import base64
import binascii
import hashlib
import os
import re
import struct
import subprocess
import tempfile
from pathlib import Path


class SignatureError(Exception):
    """A manifest, signature or key that cannot be accepted, and why."""


def _nacl():
    """PyNaCl's signing module and low-level bindings, or SignatureError.

    Imported when first needed, not with this module: the CLI's other
    commands, and tools that only read a manifest, work without it.
    """
    try:
        import nacl.bindings
        import nacl.exceptions
        import nacl.signing
    except ImportError as e:
        raise SignatureError(
            "the library that checks release signatures (PyNaCl) is not "
            f"available to this Python ({e}). It is installed in the helper's "
            "own environment, which is built when the helper is installed or "
            "first started; `absh doctor` says what state it is in")
    return nacl


def available():
    """Whether signatures can be checked here at all."""
    try:
        _nacl()
    except SignatureError:
        return False
    return True


def is_valid_public_key(public):
    """True if `public` encodes a point of the prime-order group, other than
    the neutral element - the only keys a real private key can produce. A key
    of small order lets anyone forge signatures under it."""
    if not isinstance(public, bytes) or len(public) != 32:
        return False
    return bool(_nacl().bindings.crypto_core_ed25519_is_valid_point(public))


# The y coordinates of edwards25519's points of small order, as libsodium's
# ge25519_has_small_order lists them (canonical, plus the non-canonical
# encodings p and p+1 of 0 and 1). A public key whose y is one of these,
# with either sign bit, lets anyone forge signatures under it.
_P = 2 ** 255 - 19
_SMALL_ORDER_Y = frozenset((
    0, 1, _P - 1, _P, _P + 1,
    2707385501144840649318225287225658788936804267575313519463743609750303402022,
    55188659117513257062467267217118295137698188065244968500265048394206261417927,
))


def has_small_order(public):
    """True for a key of small order, by table: no curve arithmetic, and no
    library needed. is_valid_public_key is stricter (it also refuses
    mixed-order and off-curve encodings) and is used wherever PyNaCl is."""
    y = int.from_bytes(public, "little") & ((1 << 255) - 1)
    return y in _SMALL_ORDER_Y


def acceptable_key(public):
    """The point check for a pinned key: PyNaCl's prime-order check where it
    is available, else at least the small-order table."""
    if not isinstance(public, bytes) or len(public) != 32:
        return False
    if available():
        return is_valid_public_key(public)
    return not has_small_order(public)


def public_key(secret):
    """The 32-byte public key for a 32-byte private key (RFC 8032's seed)."""
    if not isinstance(secret, bytes) or len(secret) != 32:
        raise ValueError("an Ed25519 private key is 32 bytes")
    return bytes(_nacl().signing.SigningKey(secret).verify_key)


def sign(secret, message):
    """The 64-byte RFC 8032 signature. Deterministic, so the same key and
    manifest give the same bytes whichever correct implementation made them."""
    if not isinstance(secret, bytes) or len(secret) != 32:
        raise ValueError("an Ed25519 private key is 32 bytes")
    return _nacl().signing.SigningKey(secret).sign(message).signature


def verify_one(public, message, signature):
    """True only for a valid signature by `public` over `message`; malformed
    input of any kind is False. Raises SignatureError only when there is no
    library to ask."""
    nacl = _nacl()
    if not isinstance(public, bytes) or not isinstance(signature, bytes):
        return False
    if len(public) != 32 or len(signature) != 64:
        return False
    if not is_valid_public_key(public):
        return False
    try:
        nacl.signing.VerifyKey(public).verify(message, signature)
    except (nacl.exceptions.BadSignatureError, ValueError, TypeError):
        return False
    return True

MANIFEST_NAME = "SHA256SUMS"
SIGNATURE_NAME = "SHA256SUMS.sig"
SSHSIG_NAME = "SHA256SUMS.sshsig"
# SSHSIG's namespace: a signature made for this purpose cannot be passed off
# as one for another (a git commit, a file signed with the same key).
SSH_NAMESPACE = "audiobookshelf-helper-release"
MANIFEST_HEADER = "# audiobookshelf-helper release manifest v1"
SIGNATURE_HEADER = "# audiobookshelf-helper release signature v1"
KEY_PREFIX = "ed25519:"

_LINE = re.compile(r"^([0-9a-f]{64})  ([^\s/\\]+)$")


# ----------------------------------------------------------------- keys
def format_key(public):
    return KEY_PREFIX + base64.b64encode(public).decode("ascii")


def parse_key(text):
    """32 raw bytes from "ed25519:<base64>", or SignatureError."""
    text = (text or "").strip()
    if not text.startswith(KEY_PREFIX):
        raise SignatureError(f"{text!r} is not an {KEY_PREFIX}<base64> key")
    try:
        raw = base64.b64decode(text[len(KEY_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
        raise SignatureError(f"{text!r} is not valid base64")
    if len(raw) != 32:
        raise SignatureError(f"{text!r} is {len(raw)} bytes, not 32")
    return raw


def key_id(public):
    """A short, stable name for a key, for messages and the signature file."""
    return hashlib.sha256(public).hexdigest()[:16]


def read_pinned(path, check_points=None):
    """The keys listed in a release_keys.py, without executing it.

    Parsed rather than imported because the file being read is usually not
    the module this process imported - it is the installation on disk - and
    because importing is running code, which is the wrong way to read a
    trust list. A missing file is no keys; a malformed one is an error, not
    an empty list, so a typo cannot quietly look like "nothing pinned".
    """
    try:
        source = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as e:
        raise SignatureError(f"cannot read {path}: {e}")
    return parse_pinned(source, path, check_points)


def parse_pinned(source, path="release_keys.py", check_points=None):
    """read_pinned over text already in hand, such as a tagged revision's.

    check_points None (the default) or true checks each key with
    acceptable_key: of prime order where PyNaCl is available, and at least
    not of small order where it is not (a helper that verifies with
    ssh-keygen alone).

    With check_points false the list is only parsed - each entry must still
    be a well-formed 32-byte key - and PyNaCl is not needed. That is for
    tools that only count the keys, such as packaging on a runner without
    the helper's requirements. Nothing is lost for whoever verifies with
    such a list: verify_one refuses a key that is not of prime order, and
    verify_sshsig one that acceptable_key refuses.
    """
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as e:
        raise SignatureError(f"{path} is not valid Python: {e}")
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "KEYS"):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError):
                raise SignatureError(f"KEYS in {path} must be a plain list of strings")
            if not isinstance(value, (list, tuple)):
                raise SignatureError(f"KEYS in {path} must be a list")
            out = []
            for entry in value:
                if not isinstance(entry, str):
                    raise SignatureError(f"KEYS in {path} holds {entry!r}, not a key string")
                k = parse_key(entry)
                if check_points is not False and not acceptable_key(k):
                    # A small-order key would accept a forged signature for
                    # any release, so a line like that is an error to read,
                    # not a key that quietly never matches.
                    raise SignatureError(
                        f"KEYS in {path} holds {entry!r}, which is not a usable "
                        "Ed25519 public key (not a point of prime order)")
                if k not in out:
                    out.append(k)
            return out
    raise SignatureError(f"{path} does not define KEYS")


# ------------------------------------------------------------- manifest
def make_manifest(tag, digests):
    """The manifest bytes for `tag`, from {asset name: sha256 hex}."""
    if not tag or any(c.isspace() for c in tag):
        raise SignatureError(f"tag {tag!r} cannot go in a manifest")
    lines = [MANIFEST_HEADER, f"# tag {tag}"]
    for name in sorted(digests):
        line = f"{digests[name]}  {name}"
        if not _LINE.match(line):
            raise SignatureError(f"cannot list {name!r} in a manifest")
        lines.append(line)
    return ("\n".join(lines) + "\n").encode("utf-8")


def manifest_for(tag, paths):
    """make_manifest over files on disk, named by their basenames."""
    digests = {}
    for p in paths:
        p = Path(p)
        digests[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
    return make_manifest(tag, digests)


def parse_manifest(data):
    """(tag, {name: sha256}) from manifest bytes, strictly.

    Strict because these are the bytes the signature covers: anything this
    does not understand is refused rather than skipped, so there is no line
    a signer saw one way and the updater reads another.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SignatureError("the manifest is not UTF-8 text")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) < 2 or lines[0] != MANIFEST_HEADER:
        raise SignatureError("the manifest is not an audiobookshelf-helper release manifest")
    m = re.match(r"^# tag (\S+)$", lines[1])
    if not m:
        raise SignatureError("the manifest does not name its tag")
    digests = {}
    for line in lines[2:]:
        hit = _LINE.match(line)
        if not hit:
            raise SignatureError(f"the manifest has a line it should not: {line[:80]!r}")
        if hit.group(2) in digests:
            raise SignatureError(f"the manifest lists {hit.group(2)} twice")
        digests[hit.group(2)] = hit.group(1)
    return m.group(1), digests


# ------------------------------------------------------------ signature
def sign_manifest(secrets, manifest):
    """Signature-file text: one line per private key in `secrets`."""
    lines = [SIGNATURE_HEADER]
    for secret in secrets:
        pub = public_key(secret)
        sig = sign(secret, manifest)
        lines.append(f"ed25519 {key_id(pub)} {base64.b64encode(sig).decode('ascii')}")
    return "\n".join(lines) + "\n"


def parse_signature(data):
    """[(key id, 64-byte signature)] from signature-file bytes."""
    try:
        text = data.decode("utf-8") if isinstance(data, bytes) else data
    except UnicodeDecodeError:
        raise SignatureError("the signature file is not UTF-8 text")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[0] != SIGNATURE_HEADER:
        raise SignatureError("the signature file is not an audiobookshelf-helper signature")
    out = []
    for line in lines[1:]:
        parts = line.split()
        if len(parts) != 3 or parts[0] != "ed25519":
            raise SignatureError(f"the signature file has a line it should not: {line[:80]!r}")
        try:
            sig = base64.b64decode(parts[2], validate=True)
        except (binascii.Error, ValueError):
            raise SignatureError("the signature file holds a signature that is not base64")
        out.append((parts[1], sig))
    if not out:
        raise SignatureError("the signature file holds no signatures")
    return out


def verify(manifest, signature, keys):
    """The id of the trusted key that signed `manifest`, or SignatureError.

    Every line is tried against every pinned key it could belong to; one
    good pair is enough. The id on a line only says which key to try - it is
    never trusted on its own, so a line claiming a pinned key's id with a
    signature that does not verify is a failure, not a match.
    """
    if not keys:
        raise SignatureError("no signing key is pinned")
    pinned = {key_id(k): k for k in keys}
    lines = parse_signature(signature)
    for kid, sig in lines:
        k = pinned.get(kid)
        if k is not None and verify_one(k, manifest, sig):
            return kid
    known = [kid for kid, _ in lines if kid in pinned]
    if known:
        raise SignatureError(
            f"the signature claims key {known[0]}, which this copy trusts, but does "
            "not verify - the manifest or its signature has been altered")
    raise SignatureError(
        "it is signed only by key " + ", ".join(kid for kid, _ in lines)
        + ", which this copy does not trust")


# --------------------------------------------------------------- SSHSIG
def _ssh_string(b):
    return struct.pack(">I", len(b)) + b


def ssh_public_key(public):
    """`ssh-ed25519 <base64>` for a 32-byte Ed25519 public key: the same key,
    in the form OpenSSH's allowed_signers file takes (RFC 8709)."""
    blob = _ssh_string(b"ssh-ed25519") + _ssh_string(public)
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")


def allowed_signers(keys):
    """allowed_signers text naming each key by its key id, limited to this
    project's namespace."""
    return "".join(f'{key_id(k)} namespaces="{SSH_NAMESPACE}" {ssh_public_key(k)}\n'
                   for k in keys)


def _system_ssh_keygens():
    """Where the operating system's own ssh-keygen lives. Fixed paths only:
    a PATH the browser hands the helper could name anything."""
    if os.name == "nt":
        root = _windows_dir()
        # Sysnative first: a 32-bit Python on 64-bit Windows sees SysWOW64
        # as System32, and there is no OpenSSH there.
        return [Path(root) / d / "OpenSSH" / "ssh-keygen.exe"
                for d in ("Sysnative", "System32")]
    return [Path("/usr/bin/ssh-keygen"), Path("/bin/ssh-keygen")]


def _windows_dir():
    """The Windows folder, from Windows itself rather than the environment
    the browser started the helper with."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        n = ctypes.windll.kernel32.GetSystemWindowsDirectoryW(buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except (ImportError, AttributeError, OSError):
        pass
    return r"C:\Windows"


# A known answer: an SSHSIG signature over _KAT_MESSAGE by the key made from
# 32 zero bytes - a test key anyone can sign with, so it is never pinned and
# is used for nothing but this. An ssh-keygen is used only if it accepts this,
# refuses the same signature over other bytes, and refuses it when only
# another key is allowed: an OpenSSH without SSHSIG, a binary that fails to
# start, or one that says yes to the wrong bytes or the wrong signer, is not.
_KAT_KEY = "ed25519:O2onvM62pC1io6jQKm8Nc2UyFXcd4kOmOsBIoYtZ2ik="
_KAT_OTHER = "ed25519:iojj3XQJ8ZX9UtstPLpdcspnCb8dlBIb83SIAbQPb1w="   # 32 bytes of 1
_KAT_MESSAGE = b"audiobookshelf-helper ssh-keygen check\n"
_KAT_SIG = b"""-----BEGIN SSH SIGNATURE-----
U1NIU0lHAAAAAQAAADMAAAALc3NoLWVkMjU1MTkAAAAgO2onvM62pC1io6jQKm8Nc2UyFX
cd4kOmOsBIoYtZ2ikAAAAdYXVkaW9ib29rc2hlbGYtaGVscGVyLXJlbGVhc2UAAAAAAAAA
BnNoYTUxMgAAAFMAAAALc3NoLWVkMjU1MTkAAABAd0xVcHex9Jcz/RG7Wq1Y1gu8CwfyD3
DUtvqMgIIYvYshvWtpSK807T6uzAZb1VyE3kYTJTSESGKNSUy2xd15Aw==
-----END SSH SIGNATURE-----
"""

_FOUND = {}


def ssh_keygen(candidates=None):
    """The system's ssh-keygen if it checks SSHSIG signatures correctly
    (OpenSSH 8.1 or later), else None. The system's own is looked for once
    per process: the helper asks on every ping."""
    if candidates is None:
        # Only a tool that passed is remembered, so installing OpenSSH
        # needs no restart.
        if _FOUND.get("system") is None:
            _FOUND["system"] = _find_ssh_keygen(_system_ssh_keygens())
        return _FOUND["system"]
    return _find_ssh_keygen(candidates)


def _find_ssh_keygen(candidates):
    key = parse_key(_KAT_KEY)
    for path in candidates:
        path = Path(path)
        if not path.is_file():
            continue
        if not _says_yes(_KAT_MESSAGE, _KAT_SIG, key, path):
            continue
        if _says_yes(_KAT_MESSAGE + b"x", _KAT_SIG, key, path):
            continue                         # to the wrong bytes
        if _says_yes(_KAT_MESSAGE, _KAT_SIG, parse_key(_KAT_OTHER), path):
            continue                         # to the wrong signer
        return path
    return None


def can_verify(tool=None):
    """Whether this copy can check a release's signature at all: with the
    system's ssh-keygen, or with PyNaCl."""
    return bool(tool or ssh_keygen()) or available()


def _says_yes(manifest, sshsig, key, tool):
    try:
        _ssh_verify_one(manifest, sshsig, key, tool, timeout=10)
    except SignatureError:
        return False
    return True


# No console window flashing up from a helper the browser started.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ssh_verify_one(manifest, sshsig, key, tool, timeout=30):
    """Nothing if `tool` says `sshsig` is `key`'s signature over `manifest`
    in this project's namespace, else SignatureError."""
    with tempfile.TemporaryDirectory(prefix="absh-sshsig-") as d:
        sig = Path(d) / "sig"
        sig.write_bytes(sshsig)
        allowed = Path(d) / "allowed"
        allowed.write_text(allowed_signers([key]), encoding="utf-8")
        try:
            p = subprocess.run(
                [str(tool), "-Y", "verify", "-f", str(allowed), "-I", key_id(key),
                 "-n", SSH_NAMESPACE, "-s", str(sig)],
                input=manifest, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=timeout, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SignatureError(f"could not run {tool}: {e}")
    if p.returncode != 0:
        raise SignatureError("not a valid signature by this key")


def verify_sshsig(manifest, sshsig, keys, tool):
    """The id of the pinned key whose SSHSIG signature over `manifest` this
    is, checked by `tool` (the system ssh-keygen), or SignatureError.

    One key at a time, each as the only entry of its own allowed_signers
    file under its own key id, so the id returned is the key that matched
    and not ssh-keygen's word for it."""
    keys = [k for k in keys if acceptable_key(k)]
    if not keys:
        raise SignatureError("no signing key is pinned")
    if not isinstance(sshsig, bytes) or not sshsig.startswith(b"-----BEGIN SSH SIGNATURE-----"):
        raise SignatureError(f"{SSHSIG_NAME} is not an SSH signature")
    for k in keys:
        try:
            _ssh_verify_one(manifest, sshsig, k, tool)
        except SignatureError:
            continue
        return key_id(k)
    raise SignatureError(
        f"{SSHSIG_NAME} is not a valid signature over this manifest by any key "
        "this copy trusts - the manifest or its signature has been altered, or "
        "it was signed by another key")
