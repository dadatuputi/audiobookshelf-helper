"""Settings, shared by the CLI, the TUI and the native host.

Precedence, lowest first: built-in defaults, the config file, environment
variables, explicit arguments. That order is what lets the extension pass its
own settings down to the host per-request while the CLI reads them from disk.

The file lives at ~/.config/absh/config.json (or $ABSH_CONFIG). It is written
with owner-only permissions, because it can hold the API key.

Where the API key is kept: in the system's credential store (the macOS
Keychain, Windows Credential Manager, the Secret Service on Linux) through
`keyring`, when the helper's environment has it and a store answers. The file
then says "apiKeyStore": "keychain" in place of the key. Where no store
answers - keyring not installed yet, a Linux machine with no Secret Service,
a session with no desktop - the key stays in the file, as it always was.

A key already in the file moves to the store only once the store has taken
it and given the same key back; then, and only then, is it removed from the
file. A key in the file wins over one in the store, so a key saved where the
store could not be reached is the key used. A file named with --config or
$ABSH_CONFIG keeps its key in itself: that is a file someone chose on
purpose - a script's, a container's, a test's - and the store has one entry
per user, not per file.
"""
import json
import os
import tempfile
import threading
from pathlib import Path

from . import atomic

DEFAULTS = {
    "absUrl": "",
    "apiKey": "",
    "libraryId": "",
    "folderId": "",
    "devicePath": "",
    "subdir": "AUDIOBOOKS",
    "folderTemplate": "{author} - {title}",
    "renameM4b": True,
    "restoreM4b": True,
    # Write Audiobookshelf's own tags into books as they are copied:
    # "ask" each time, "always" or "never".
    "writeTags": "ask",
}


def writes_tags(cfg):
    """Whether a copy writes tags. A request may carry a plain yes or no -
    the answer to "ask" - which wins over the setting."""
    v = cfg.get("writeTags")
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("always", "yes", "true", "1", "on")

# Everything is settable from the environment, which is how you drive this in
# a script or a container without writing a config file.
ENV = {k: "ABSH_" + "".join("_" + c.lower() if c.isupper() else c for c in k).upper()
       for k in DEFAULTS}

SECRET_KEYS = {"apiKey"}

KEYRING_SERVICE = "audiobookshelf-helper"
KEYRING_USER = "apiKey"
STORE_FIELD = "apiKeyStore"
KEYCHAIN = "keychain"
# A store can wait on a person: a locked Secret Service collection, or a
# Keychain asking whether this Python may read an item. The helper must not
# hang on that, so a store that does not answer in time is treated as absent.
KEYRING_TIMEOUT = 10


class _Keychain:
    """The credential store, or why there is none. One per process."""

    def __init__(self):
        self.problem = None
        self._backend = None
        self._probed = False
        self._lock = threading.Lock()

    def _call(self, fn, *args):
        box = {}

        def run():
            try:
                box["value"] = fn(*args)
            except Exception as e:              # any backend failure is "no store"
                box["error"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(KEYRING_TIMEOUT)
        if t.is_alive():
            self.problem = "the system keychain did not answer"
            self._backend = None
            raise TimeoutError(self.problem)
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def backend(self):
        with self._lock:
            if self._probed:
                return self._backend
            self._probed = True
            if os.environ.get("ABSH_KEYRING", "").lower() in ("off", "0", "no"):
                self.problem = "turned off by ABSH_KEYRING"
                return None
            try:
                import keyring
            except ImportError:
                self.problem = ("keyring is not installed here (the helper's "
                                "environment is not ready)")
                return None
            try:
                kr = self._call(keyring.get_keyring)
            except Exception as e:
                self.problem = self.problem or f"no usable system keychain: {e}"
                return None
            # keyring's fail and null backends have priority 0 or below:
            # present, but nowhere to keep anything.
            try:
                priority = float(getattr(kr, "priority", 0))
            except Exception:
                priority = 0
            if priority <= 0:
                self.problem = (f"no system keychain answers here "
                                f"({type(kr).__module__}.{type(kr).__name__})")
                return None
            self._backend = kr
            return kr

    def get(self):
        kr = self.backend()
        if kr is None:
            return None
        try:
            return self._call(kr.get_password, KEYRING_SERVICE, KEYRING_USER)
        except Exception as e:
            self.problem = f"the system keychain could not be read: {e}"
            return None

    def put(self, value):
        """Store `value` and read it back; True only if it came back equal."""
        kr = self.backend()
        if kr is None:
            return False
        try:
            self._call(kr.set_password, KEYRING_SERVICE, KEYRING_USER, value)
            back = self._call(kr.get_password, KEYRING_SERVICE, KEYRING_USER)
        except Exception as e:
            self.problem = f"the system keychain could not store the key: {e}"
            return False
        if back != value:
            self.problem = "the system keychain gave back a different key"
            return False
        return True

    def delete(self):
        """Remove the entry. True if the store answered - whether or not
        there was one to remove - and False, with `problem` set, if not."""
        kr = self.backend()
        if kr is None:
            return False
        try:
            self._call(kr.delete_password, KEYRING_SERVICE, KEYRING_USER)
        except TimeoutError:
            return False
        except Exception as e:
            try:
                from keyring.errors import PasswordDeleteError
            except ImportError:
                PasswordDeleteError = ()
            if PasswordDeleteError and isinstance(e, PasswordDeleteError):
                return True                     # nothing there to remove
            self.problem = f"the system keychain could not remove the key: {e}"
            return False
        return True


keychain = _Keychain()


def _uses_keychain(path):
    """Only the per-user file; see the module docstring."""
    return not path and not os.environ.get("ABSH_CONFIG")


def config_path(path=None):
    """The file in use: the one given with --config, else $ABSH_CONFIG, else
    the per-user default."""
    if path:
        return Path(path)
    if os.environ.get("ABSH_CONFIG"):
        return Path(os.environ["ABSH_CONFIG"])
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "absh" / "config.json"


def _read(p):
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load(overrides=None, path=None, secret=True, migrate=False):
    """Merge defaults, file, environment and explicit overrides.

    secret=False leaves out a key kept in the keychain - for a caller that
    only wants the other settings, so it does not ask the store for nothing.
    The key is not looked up when the environment or the overrides give one.

    migrate=True moves a key found in the file into the keychain (_migrate).
    The command line asks for that; the browser's requests do not, because
    writing to the store can raise a prompt (a locked GNOME keyring, the
    macOS Keychain asking about a new Python), and a request - a ping above
    all - must not wait on one.
    """
    cfg = dict(DEFAULTS)
    p = config_path(path)
    data = _read(p)
    cfg.update({k: v for k, v in data.items() if k in DEFAULTS})

    given = (overrides or {}).get("apiKey") or os.environ.get(ENV["apiKey"])
    if _uses_keychain(path) and not given:
        if data.get("apiKey"):
            if migrate:
                _migrate(p, data)
        elif secret and data.get(STORE_FIELD) == KEYCHAIN:
            cfg["apiKey"] = keychain.get() or ""

    for key, env in ENV.items():
        if os.environ.get(env) is not None:
            raw = os.environ[env]
            cfg[key] = _coerce(DEFAULTS[key], raw)

    for k, v in (overrides or {}).items():
        if v is not None and k in DEFAULTS:
            cfg[k] = v
    return cfg


def _coerce(default, raw):
    if isinstance(default, bool):
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    return raw


def save(cfg, path=None):
    """Write every setting in `cfg`, the key where update() would put it."""
    return update({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, path=path)


def _write(data, p):
    """Write the file owner-only from the start, then swap it in.

    It holds an API key. Written in place and chmodded afterwards, a new file
    sat readable by anyone on the machine (a usual umask) until the chmod, and
    for good where chmod fails. mkstemp creates the file 0600 with O_EXCL on
    POSIX, and the swap keeps that mode; on Windows the mode means nothing,
    and the file is as private as the user's profile it lives in. The swap
    also means a crash mid-write leaves the old settings, not half of them.
    """
    # Through a symlink to where it points - a config kept with dotfiles -
    # rather than over the link itself.
    target = Path(os.path.realpath(p))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix="." + target.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        atomic.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def remember(key, value, path=None):
    """Change one setting in the file. See update()."""
    return update({key: value}, path=path)


def _migrate(p, data):
    """Move a key from the file into the keychain, if the keychain will
    hold it. The file is rewritten only after the keychain has given the
    same key back; any failure leaves the file as it was."""
    if keychain.backend() is None or not keychain.put(data["apiKey"]):
        return False
    fresh = _read(p)
    if fresh.get("apiKey") != data["apiKey"]:
        return False                            # changed under us: next time
    fresh.pop("apiKey", None)
    fresh[STORE_FIELD] = KEYCHAIN
    try:
        _write(fresh, p)
    except OSError:
        return False
    return True


def key_storage(path=None):
    """Where the stored key is: "keychain", "file" or "none", and why a
    keychain is not used, for `absh config` and `absh doctor`."""
    data = _read(config_path(path))
    if data.get("apiKey"):
        if not _uses_keychain(path):
            return "file", "a file named with --config or $ABSH_CONFIG keeps its own key"
        return "file", None if keychain.backend() else keychain.problem
    if data.get(STORE_FIELD) == KEYCHAIN:
        return KEYCHAIN, None if keychain.backend() else keychain.problem
    return "none", None


class KeyUnavailable(Exception):
    """The file says the key is in the keychain, and the keychain did not
    give it back."""


def export_key_to_file(path=None):
    """Put a key kept in the keychain back in the file, for a release that
    predates the keychain and would otherwise find no key. Returns whether
    there was one to move.

    Raises KeyUnavailable if the key is in the keychain and cannot be had:
    going back to such a release then would leave it with no key at all, so
    the caller should not.
    """
    p = config_path(path)
    data = _read(p)
    if data.get(STORE_FIELD) != KEYCHAIN or data.get("apiKey"):
        return False
    value = keychain.get()
    if not value:
        if keychain.problem:
            raise KeyUnavailable(
                f"the API key is in the system keychain, which could not give "
                f"it: {keychain.problem}")
        raise KeyUnavailable("the config file says the API key is in the system "
                             "keychain, but the keychain holds no key for the helper")
    data["apiKey"] = value
    data.pop(STORE_FIELD, None)
    _write(data, p)
    return True


def forget_keychain_key():
    """Remove the helper's API key from the system keychain, for uninstall,
    and stop the config file saying it is there. None when done (or there
    was nothing to remove); otherwise why not, and nothing is changed.

    The rest of the config file stays, as uninstall leaves it. Only the
    per-user file's key is ever in the keychain (_uses_keychain).
    """
    if not keychain.delete():
        return keychain.problem or "the system keychain did not answer"
    p = config_path()
    data = _read(p)
    if data.get(STORE_FIELD) == KEYCHAIN:
        data.pop(STORE_FIELD)
        _write(data, p)
    return None


def update(changes, path=None):
    """Change some settings in the file, leaving the rest of the file as it
    was. The merged settings a run works with also hold the environment and
    this run's flags; saving those would quietly copy, say, an API key from
    the environment into the file. Keys this version does not know are kept
    too, so a file shared with a newer version loses nothing, and defaults
    are not written, so a later change to a default still reaches the file."""
    p = config_path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    changes = dict(changes)
    if "apiKey" in changes:
        value = changes.pop("apiKey")
        if value and _uses_keychain(path) and keychain.put(value):
            data.pop("apiKey", None)
            data[STORE_FIELD] = KEYCHAIN
        else:
            # Into the file: no store, a chosen file, or the key cleared. A
            # stale copy in the store must not outlive it, though the key in
            # the file would win over it anyway.
            data["apiKey"] = value
            if data.pop(STORE_FIELD, None) == KEYCHAIN or not value:
                if _uses_keychain(path):
                    keychain.delete()
    data.update(changes)
    return _write(data, p)


def key_in_keychain(path=None):
    """Whether the config file says its key is in the keychain, asked of
    the file alone, without reading the keychain."""
    if not _uses_keychain(path):
        return False
    data = _read(config_path(path))
    return not data.get("apiKey") and data.get(STORE_FIELD) == KEYCHAIN


def redacted(cfg, key_kept=False):
    """A copy safe to print or log. key_kept: a key is stored for these
    settings though `cfg` was loaded without it (load's secret=False), and
    is shown as set."""
    out = dict(cfg)
    for k in SECRET_KEYS:
        if out.get(k):
            out[k] = "***"
    if key_kept and not out.get("apiKey"):
        out["apiKey"] = "***"
    return out


def missing(cfg, need_server=True, need_device=True, key_kept=False):
    """What still has to be set before an operation can run. key_kept: a
    key is stored for these settings though `cfg` was loaded without it, so
    it counts as set; whether the keychain will give it is for the command
    that needs it to find out."""
    gaps = []
    if need_server:
        if not cfg.get("absUrl"):
            gaps.append("absUrl (your Audiobookshelf URL)")
        if not cfg.get("apiKey") and not key_kept:
            if (_uses_keychain(None) and keychain.problem
                    and _read(config_path()).get(STORE_FIELD) == KEYCHAIN):
                gaps.append(f"apiKey (it is kept in the system keychain, which "
                            f"cannot be read here: {keychain.problem}; give it "
                            "again with `absh config --key` to keep it in the file)")
            else:
                gaps.append("apiKey (Settings -> API Keys)")
    if need_device and not cfg.get("devicePath"):
        gaps.append("devicePath (where the player mounts)")
    return gaps
