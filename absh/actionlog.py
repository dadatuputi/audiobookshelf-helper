"""A record of what the helper changed: books removed from the player,
books uploaded to the server, folders marked as the player, and updates of
the helper itself.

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
import logging.handlers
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


class _File(logging.handlers.RotatingFileHandler):
    """Makes its folder when there is first something to write, so a run
    that changes nothing leaves nothing behind. Where it cannot, logging
    says so on stderr and the command still runs."""

    def _open(self):
        os.makedirs(os.path.dirname(self.baseFilename), exist_ok=True)
        return super()._open()


@contextlib.contextmanager
def to(config_path=None):
    """Write the record to the log file for as long as this lasts."""
    path = log_path(config_path)
    handler = _File(path, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s",
                                           datefmt="%Y-%m-%dT%H:%M:%S%z"))
    log.addHandler(handler)
    try:
        yield path
    finally:
        log.removeHandler(handler)
        handler.close()
