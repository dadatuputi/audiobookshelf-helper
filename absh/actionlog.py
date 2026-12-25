"""A record of what the helper changed: books removed from the player,
books uploaded to the server, folders marked as the player, updates of the
helper itself, and builds of its Python environment (absh/runtime.py, which
records through this when it runs as the build command).

The engine writes to the "absh.actions" logger and never configures it, so
a library call or a test writes nothing; the command line and the native
host attach a file with to(). The file is absh.log beside the config file
(~/.config/absh/ unless --config or $ABSH_CONFIG say otherwise), rotated at
1 MB with three old files kept.

Each line is a timestamp, the action, and its details as key="value" pairs.
Values are JSON strings, so a book title with a newline in it cannot forge a
line of its own. Only names are written: book and file names as they are on
the player, the player's folder name, and server ids, with an HTTP status or
a system error message (never its path) for what failed. The one full path
is the folder an adopt marks as the player, which is what it changed. Never
the API key or the server's address.
"""
import contextlib
import json
import logging
import os

from . import config as config_mod

log = logging.getLogger("absh.actions")
log.setLevel(logging.INFO)
# Kept out of whatever a host program has set up for its root logger.
log.propagate = False

MAX_BYTES = 1024 * 1024
BACKUPS = 3


def log_path(config_path=None):
    return config_mod.config_path(config_path).parent / "absh.log"


def record(action, **details):
    """One line: the action and its details. Never raises: the record of an
    action going wrong must not stop the action."""
    try:
        log.info("%s %s", action, " ".join(f"{k}={json.dumps(v, ensure_ascii=False)}"
                                            for k, v in details.items() if v is not None))
    except Exception:
        pass


class _File(logging.Handler):
    """Opens the file, appends one line and closes it again, for each line.

    The standard RotatingFileHandler keeps the file open and renames it to
    rotate. On Windows a file another process holds open cannot be renamed,
    and the native host and the command line can both have absh.log: there
    every line after a failed rollover was dropped. Held open by no one,
    the file rotates when it can and is appended to when it cannot.

    The folder is made when there is first something to write, so a run that
    changes nothing leaves nothing behind. A line that cannot be written is
    let go in silence: logging's own report of it goes to stderr, which
    paints over the curses screen, and the action must go on regardless."""

    def __init__(self, path):
        super().__init__()
        self.path = os.fspath(path)

    def emit(self, record):
        try:
            line = self.format(record) + "\n"
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._rotate(len(line.encode("utf-8")))
            # \n on every system, so a line reads the same wherever it was written.
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line)
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        pass

    def _rotate(self, adding):
        try:
            if os.path.getsize(self.path) + adding <= MAX_BYTES:
                return
            for i in range(BACKUPS - 1, 0, -1):
                if os.path.exists(f"{self.path}.{i}"):
                    os.replace(f"{self.path}.{i}", f"{self.path}.{i + 1}")
            os.replace(self.path, f"{self.path}.1")
        except OSError:
            pass


@contextlib.contextmanager
def to(config_path=None):
    """Write the record to the log file for as long as this lasts."""
    path = log_path(config_path)
    handler = _File(path)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s",
                                           datefmt="%Y-%m-%dT%H:%M:%S%z"))
    log.addHandler(handler)
    try:
        yield path
    finally:
        log.removeHandler(handler)
        handler.close()
