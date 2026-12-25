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

The arithmetic is PyNaCl's (libsodium), installed in the helper's own
environment (absh/runtime.py). libsodium refuses a public key or an R of
small order, which matters here: OpenSSL's Ed25519 accepts the identity
point as a key with one fixed signature for every message. Pinned keys are
also checked to be points of the prime-order group. Without PyNaCl nothing
verifies and nothing signs: the error says why, and `absh update` refuses
rather than fall back to anything weaker.

Nothing here decides which keys to trust. That is the installed copy's
absh/release_keys.py, read by the updater from the installation it is about
to replace - never from the release being installed, which would let a
release vouch for itself.
"""
import ast
import base64
import binascii
import hashlib
import re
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


def read_pinned(path, check_points=True):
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


def parse_pinned(source, path="release_keys.py", check_points=True):
    """read_pinned over text already in hand, such as a tagged revision's.

    With check_points false the list is only parsed - each entry must still
    be a well-formed 32-byte key - and PyNaCl is not needed. That is for
    tools that only count the keys, such as packaging on a runner without
    the helper's requirements. Nothing is lost for whoever verifies with
    such a list: verify_one refuses a key that is not of prime order.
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
                if check_points and not is_valid_public_key(k):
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
