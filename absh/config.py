"""Settings, shared by the CLI, the TUI and the native host.

Precedence, lowest first: built-in defaults, the config file, environment
variables, explicit arguments. That order is what lets the extension pass its
own settings down to the host per-request while the CLI reads them from disk.

The file lives at ~/.config/absh/config.json (or $ABSH_CONFIG). It holds an API
key, so it is written with owner-only permissions.
"""
import json
import os
import tempfile
import time
from pathlib import Path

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
    # Write a cue sheet of the book's chapters beside it, for Rockbox: used
    # for files with no chapters inside them, and on builds before
    # 2026-10-27, which read none inside a file. Off: other players show
    # the .cue files as clutter.
    "writeCues": False,
}


def writes_tags(cfg):
    """Whether a copy writes tags. A request may carry a plain yes or no -
    the answer to "ask" - which wins over the setting."""
    v = cfg.get("writeTags")
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("always", "yes", "true", "1", "on")


def writes_cues(cfg):
    """Whether a copy writes cue sheets: a plain yes or no, or words for one
    from a hand-edited file or the environment."""
    v = cfg.get("writeCues")
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("yes", "true", "1", "on")


# Everything is settable from the environment, which is how you drive this in
# a script or a container without writing a config file.
ENV = {k: "ABSH_" + "".join("_" + c.lower() if c.isupper() else c for c in k).upper()
       for k in DEFAULTS}

SECRET_KEYS = {"apiKey"}


def config_path(path=None):
    """The file in use: the one given with --config, else $ABSH_CONFIG, else
    the per-user default."""
    if path:
        return Path(path)
    if os.environ.get("ABSH_CONFIG"):
        return Path(os.environ["ABSH_CONFIG"])
    base = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(base) / "absh" / "config.json"


def load(overrides=None, path=None):
    """Merge defaults, file, environment and explicit overrides."""
    cfg = dict(DEFAULTS)
    p = config_path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass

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
    return _write({k: cfg.get(k, v) for k, v in DEFAULTS.items()}, config_path(path))


# On Windows a file another process has open - the other helper reading it,
# an editor, a virus scanner looking at what just changed - cannot be replaced,
# and os.replace raises PermissionError. That lasts a moment, so try again for
# about 150 ms before giving up. Elsewhere PermissionError means the folder is
# not writable, and the few retries cost no more than that.
_REPLACE_DELAYS = (0.01, 0.02, 0.04, 0.08)


def _replace(src, dst):
    for delay in _REPLACE_DELAYS:
        try:
            return os.replace(src, dst)
        except PermissionError:
            time.sleep(delay)
    return os.replace(src, dst)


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
        _replace(tmp, target)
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
    data.update(changes)
    return _write(data, p)


def redacted(cfg):
    """A copy safe to print or log."""
    out = dict(cfg)
    for k in SECRET_KEYS:
        if out.get(k):
            out[k] = "***"
    return out


def missing(cfg, need_server=True, need_device=True):
    """What still has to be set before an operation can run."""
    gaps = []
    if need_server:
        if not cfg.get("absUrl"):
            gaps.append("absUrl (your Audiobookshelf URL)")
        if not cfg.get("apiKey"):
            gaps.append("apiKey (Settings -> API Keys)")
    if need_device and not cfg.get("devicePath"):
        gaps.append("devicePath (where the player mounts)")
    return gaps
