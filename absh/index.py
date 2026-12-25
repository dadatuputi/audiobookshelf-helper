"""The sidecar index kept on the device.

Matching a folder on a USB stick back to a library item is the hard problem in
this tool. Folder names are lossy (a template turns "The Hobbit" into
"Tolkien - The Hobbit"), tags are inconsistent, and the player may have
scribbled its own files everywhere.

So whenever this tool puts a book on a device, it writes down what it was:
item id, name, size, files. That makes the common case exact and instant.
Books it did *not* put there - side-loaded by hand - fall back to tags, which
is what device.py does.

The file lives at <device>/.absh/index.json. Losing it is not fatal; the worst
case is that everything falls back to tag matching.
"""
import json
import os
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from . import atomic
from .naming import nfc, safe_subdir

INDEX_DIR = ".absh"
INDEX_NAME = "index.json"
VERSION = 1

# The host answers a status while a copy runs, each on its own thread. Both
# change the index by reading the whole file, changing it and writing it
# back, so without this one could write over the other's change: a record
# lost that way makes its book look absent, and it is copied a second time.
# Every read-modify-write below holds it. It covers the threads of one
# process only: an `absh pull` run from a terminal beside the host is another
# process, and the two can still write over each other's change.
_LOCK = threading.RLock()


def index_path(device_path):
    return Path(device_path) / INDEX_DIR / INDEX_NAME


def load(device_path):
    """Read the index, tolerating anything - a device is removable media.
    One reached through a link is no index of this player's: it is not read."""
    p = index_path(device_path)
    if _linked(device_path, p):
        return {"version": VERSION, "entries": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": VERSION, "entries": {}}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        return {"version": VERSION, "entries": {}}
    data.setdefault("version", VERSION)
    return data


def save(device_path, data):
    """Write atomically: a half-written index on a yanked USB stick is worse
    than no index, because it would silently orphan every book on it.

    Whether it was written: the caller says so when it was not, since a lost
    record means the book is copied again in full next time."""
    p = index_path(device_path)
    # Through a link, the index and the temp file beside it would be written
    # wherever the link leads, off the player.
    if _linked(device_path, p):
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    data = {"version": VERSION, "updatedAt": _now(), "entries": data.get("entries", {})}
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".index-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        atomic.replace(tmp, p)
    except OSError:
        # FAT32 on a cheap player can refuse things; never let bookkeeping
        # break an otherwise successful copy.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def _linked(device_path, p):
    # device.py imports this module, so its link test is taken when needed.
    from .device import link_under
    return link_under(device_path, p) is not None


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def books_folder(subdir):
    """The books folder as a record holds it: "/"-joined, as safe_subdir
    leaves it."""
    return "/".join(safe_subdir(subdir).parts)


def _folder_key(subdir):
    # FAT and exFAT on the player take "Audiobooks" and "AUDIOBOOKS" for one
    # folder. NFC, then a plain lower(), as folder.js does. On a player
    # formatted case-sensitive (ext4, say) those are two folders, and this
    # takes one's records for the other's: a look at either judges both, so a
    # book in the one not looked at loses its record and is then shown as one
    # this tool did not copy. Players are almost all FAT or exFAT, and a
    # record lost costs only that, so the common case wins.
    return unicodedata.normalize("NFC", books_folder(subdir)).lower()


def in_folder(rec, subdir):
    """Whether record `rec` is of a book in the books folder `subdir`, for a
    record keyed by name alone, as all were before keys held the folder.
    The index is the whole player's, so such a record under a name the
    folder looked at holds may be of a book of that name in another folder.
    A record with no folder is from before records held one, and counts as
    this folder's, as prune treats it.
    """
    f = rec.get("subdir") if isinstance(rec, dict) else None
    return not isinstance(f, str) or _folder_key(f) == _folder_key(subdir)


def key(subdir, name):
    """The key a record of `name` in the books folder `subdir` is kept
    under: "<folder>/<name>", the name composed. Keyed by name alone, a book
    of one name in two books folders had one record: the second copy wrote
    over the first's, and that book then looked like one this tool never
    copied."""
    return f"{books_folder(subdir)}/{nfc(name)}"


def _split(k):
    """(folder, name) of key `k`. The folder is None for a key of the old
    shape, the name alone, and "" for a key no record of this tool's has:
    one whose folder is not a books folder as books_folder writes it ("../x",
    say). The index is the player's own file, so anything may be in it."""
    if not isinstance(k, str):
        return "", ""
    if "/" not in k:
        return None, k
    folder, name = k.rsplit("/", 1)
    return (folder, name) if folder and books_folder(folder) == folder else ("", "")


def _mine(k, rec, subdir):
    """The name of key `k` if its record is of the books folder `subdir`,
    else None. The folder is matched as the player matches it (_folder_key)."""
    folder, name = _split(k)
    if folder is None:
        return name if in_folder(rec, subdir) else None
    return name if folder and _folder_key(folder) == _folder_key(subdir) else None


def folder_entries(entries, subdir):
    """The records of the books folder `subdir`, by name: those keyed with
    their folder first, in the index's order, then those of the old shape
    that in_folder says are this folder's, unless one of the first already
    holds a name that composes alike. folder.js folderEntries does the same."""
    new, old = {}, {}
    for k, rec in entries.items():
        name = _mine(k, rec, subdir)
        if name is not None:
            (old if _split(k)[0] is None else new).setdefault(name, rec)
    held = {nfc(n) for n in new}
    for n, rec in old.items():
        if nfc(n) not in held:
            new[n] = rec
    return new


def _same(k, subdir, name):
    """Whether key `k` is of the book `name` in the books folder `subdir`,
    the folder as the player matches it and the name composed."""
    folder, n = _split(k)
    return bool(folder) and _folder_key(folder) == _folder_key(subdir) and nfc(n) == nfc(name)


def _migrate(entries):
    """Move each record keyed by name alone that holds its folder under the
    key of that folder, as a write now keys it. One whose book already has a
    record keyed with its folder goes: that one is read in its place. One
    with no folder stays as it is until a look claims it (prune)."""
    for k in list(entries):
        rec = entries[k]
        if _split(k)[0] is not None or not isinstance(rec, dict):
            continue
        f = rec.get("subdir")
        if not isinstance(f, str):
            continue
        entries.pop(k)
        if not any(_same(o, f, k) for o in entries):
            entries[key(f, k)] = rec


def record(device_path, name, item, files, kind, source_ext="", subdir=None):
    """Note that `name` on the device is library item `item`, in the books
    folder `subdir`. Whether the index was written."""
    with _LOCK:
        return _record(device_path, name, item, files, kind, source_ext, subdir)


def _record(device_path, name, item, files, kind, source_ext, subdir):
    data = load(device_path)
    # Keyed composed, as names are written: the name may be the player's
    # own, listed decomposed (naming.nfc), and the book's record composed.
    name = nfc(name)
    entries = data.setdefault("entries", {})
    _migrate(entries)
    # Any other record of this book - keyed with the folder in another case,
    # the name decomposed, or by its name alone with no folder said - is the
    # one written now: it goes, so the book does not have two.
    for k in [k for k in entries if _same(k, subdir, name) or (
            _split(k)[0] is None and nfc(k) == name and in_folder(entries[k], subdir))]:
        entries.pop(k)
    rec = entries[key(subdir, name)] = {
        "itemId": item.get("id"),
        "title": item.get("title") or "",
        "author": item.get("author") or "",
        "series": item.get("series") or "",
        "kind": kind,
        "sourceExt": source_ext,
        "bytes": sum(f.get("size", 0) for f in files),
        "files": files,
        "itemUpdatedAt": item.get("updatedAt") or 0,
        "syncedAt": _now(),
    }
    # No folder given is the default one, where the copy went: safe_subdir
    # says AUDIOBOOKS for nothing, as folder.js does.
    rec["subdir"] = books_folder(subdir)
    return save(device_path, data)


def find(entries, name):
    """The record of `name` in `entries`, one folder's (folder_entries), by
    the name as given or composed (naming.nfc): the player may list it
    decomposed."""
    if name in entries:
        return entries[name]
    return next((v for k, v in entries.items() if nfc(k) == nfc(name)), None)


def forget(device_path, names, subdir=None):
    """Drop the records of `names` in the books folder `subdir` - called
    after a successful delete. A book of the same name in another books
    folder is still there, and keeps its record. No `subdir` is the default
    folder, as everywhere else."""
    with _LOCK:
        data = load(device_path)
        entries = data.setdefault("entries", {})
        # The names come as the player lists them, the keys as written.
        gone = {nfc(n) for n in names}
        dropped = []
        for k in list(entries):
            name = _mine(k, entries[k], subdir)
            if name is not None and nfc(name) in gone and entries.pop(k, None) is not None:
                dropped.append(k)
        if dropped:
            _migrate(entries)
            save(device_path, data)
        return dropped


def prune(device_path, present_names, seen=None, subdir=None):
    """Remove records for anything no longer on the device.

    Someone deleting a folder in Finder is normal; the index should not keep
    claiming the book is there.

    `present_names` is what the books folder `subdir` holds, so only records
    of that folder can be judged by it. The index is the whole player's, and
    a book in another folder - the one set before the setting changed - is
    not gone because this one lacks it. Records written before each one held
    its folder are this folder's: every look used to drop whatever the folder
    it looked at did not have, so what survived was in the folder looked at
    last, which is the one set now. One found here is marked as this folder's
    so that a later look elsewhere leaves it be. No `subdir` is the default
    folder, as everywhere else, not every folder.

    `seen` is the index's entries as they were when the caller looked at the
    device. A record that has changed since was made by a copy that ran in
    the meantime, for a book the look could not have seen, so it is kept.

    The names are compared composed (naming.nfc): the player may list them
    decomposed.
    """
    present_names = {nfc(n) for n in present_names}
    with _LOCK:
        data = load(device_path)
        entries = data.setdefault("entries", {})

        def unchanged(n):
            return seen is None or seen.get(n) == entries[n]

        # Each key of this folder's, with the name it is of.
        mine = {k: n for k, n in ((k, _mine(k, entries[k], subdir)) for k in entries)
                if n is not None}
        stale = [k for k, n in mine.items() if nfc(n) not in present_names and unchanged(k)]
        for k in stale:
            entries.pop(k, None)
        claimed = [k for k, n in mine.items() if nfc(n) in present_names and unchanged(k)
                   and _split(k)[0] is None and isinstance(entries[k], dict) and entries[k]
                   and not isinstance(entries[k].get("subdir"), str)]
        for k in claimed:
            entries[k]["subdir"] = books_folder(subdir)
        if stale or claimed:
            _migrate(entries)
            save(device_path, data)
        return stale
