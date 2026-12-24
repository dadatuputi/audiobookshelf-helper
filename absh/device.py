"""What is actually on the player, and how it lines up with the server.

Produces the three-way view everything else is built on:

    both        on the server and on the device
    server_only on the server, not on the device   -> can be pulled
    device_only on the device, not on the server   -> can be pushed

Identity comes from the sidecar index first (exact, for anything this tool put
there), then from the file's own tags, then from the folder name. A book only
counts as device_only once all three have failed to find it on the server -
otherwise a tagging quirk would offer to upload a book the server already has.
"""
import math
import os
import shutil
import stat
from pathlib import Path

from . import index as index_mod
from . import tags as tags_mod
from .naming import AUDIO_EXT, legacy_subdir, nfc, norm_key, safe_subdir, target_name

INDEX_DIRNAME = ".absh"


def books_subdir(device_path, subdir):
    """The books folder setting to use on this player: `subdir`, or the
    folder an earlier version made of it, while that one is there and the
    one named now is not.

    Names once dropped every letter outside ASCII, so "Lydbøker" was made as
    "Lydbker" and "Аудиокниги" as AUDIOBOOKS. Named now, the player would
    look empty and the next copy would put every book again in a new folder.
    The folder is returned as a setting that names it, so the index records
    made then, which hold it by that name, stay this folder's. A folder that
    no setting names now ("..." was one) is left behind, as one FAT or exFAT
    cannot hold anyway."""
    new, old = safe_subdir(subdir), legacy_subdir(subdir)
    if old == new or safe_subdir(old.as_posix()) != old:
        return subdir
    base = Path(device_path)
    if _plain_dir(base, base / old) and not _plain_dir(base, base / new):
        return old.as_posix()
    return subdir


class LinkOnPlayer(ValueError):
    """A link on the player where the books folder, a book or one of its
    files should be. The player is someone else's disk: a stick formatted
    ext4, HFS+ or APFS can hold a link to anywhere on this machine, and
    followed, remove deleted ~/Music through an AUDIOBOOKS that led to ~,
    and pull wrote the server's bytes over a file a book's name led to."""


# lstat does not call a Windows junction (a link to a folder that needs no
# privilege to make) a link before Python 3.12, so the reparse tag is read as
# well. The tag, not the reparse-point attribute: OneDrive placeholders and
# deduplicated files carry that attribute too, and are plain files. The stat
# module names these tags only on Windows; the values are Windows' own.
_LINK_TAGS = (getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
              getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003))


def is_link(p):
    """Whether `p` itself is a link of any kind, not what it leads to."""
    try:
        st = os.lstat(p)
    except (OSError, ValueError):
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in _LINK_TAGS


def link_under(base, path):
    """The first part of `path`, from folder `base` down, that is a link, as
    a "/"-joined path from `base`; or None. `base` itself, the player's own
    folder, is the person's choice and is not looked at: /Volumes/PLAYER or
    a macOS /tmp is a link above it and harmless."""
    base, path = Path(base), Path(path)
    cur = base
    for part in path.relative_to(base).parts:
        cur = cur / part
        if is_link(cur):
            return cur.relative_to(base).as_posix()
    return None


def refuse_links(base, path):
    """Raise LinkOnPlayer if any part of `path` below `base` is a link. Said
    by its place on the player alone: the rest of the path is the person's."""
    hit = link_under(base, path)
    if hit is not None:
        raise LinkOnPlayer(f"\"{hit}\" on the player is a link; it is left alone, "
                           f"and nothing is read or written through it")


def _plain_dir(base, p):
    """Whether `p` is a folder reached from `base` through no link."""
    try:
        return link_under(base, p) is None and stat.S_ISDIR(os.lstat(p).st_mode)
    except (OSError, ValueError):
        return False


def device_root(device_path, subdir):
    """The books folder on the player. Refused (LinkOnPlayer) when it, or a
    folder on the way to it, is a link: every look, copy and removal starts
    here, and through a link would act on whatever it leads to."""
    root = Path(device_path) / safe_subdir(subdir)
    refuse_links(device_path, root)
    return root


def hidden(rel):
    """Whether a path inside a book folder is hidden: any part of it starts
    with a dot. macOS writes an AppleDouble "._01.mp3" beside each file it
    copies to a FAT card, and a stopped copy leaves its ".absh-part-" folder;
    both end in an audio suffix, but neither is a track of the book, to count,
    read tags from or upload. folder.js skips the same."""
    return any(part.startswith(".") for part in Path(rel).parts)


def regular(p):
    """Whether `p` is a plain file in its own right: not a link, which could
    lead anywhere on this machine - a link to ~/.config was listed as a track,
    read for tags and uploaded by push - and not a pipe or a device. Chrome's
    folder mode never sees a link either, so the two list the same books."""
    try:
        return stat.S_ISREG(os.lstat(p).st_mode)
    except OSError:
        return False


def _dir_stats(d):
    """Every plain file under folder `d`, at any depth, without going
    through a linked folder."""
    found = []
    for top, dirs, names in os.walk(d, followlinks=False):
        # followlinks=False still walks into a Windows junction.
        dirs[:] = [n for n in dirs if not is_link(Path(top) / n)]
        found += [Path(top) / n for n in names]
    total = count = 0
    files = []
    for p in sorted(found):
        if regular(p) and not hidden(p.relative_to(d)):
            size = p.stat().st_size
            total += size
            count += 1
            if p.suffix.lower() in AUDIO_EXT:
                files.append(p)
    return total, count, files


def _item_id(rec):
    """A record's library item id, or None. An id that is not text cannot be
    looked up - a list is not even a key - and would fail the whole status
    rather than the one book. folder.js reads it the same way."""
    v = rec.get("itemId")
    return v if isinstance(v, str) and v else None


def _item_time(rec):
    """When the server last changed the book, as the record has it, or 0.
    Only a finite number: text cannot be compared with the server's time,
    and a bool is no time. NaN and infinity are not JSON the browser reads,
    and status goes to the browser."""
    v = rec.get("itemUpdatedAt")
    if (isinstance(v, bool) or not isinstance(v, (int, float))
            or (isinstance(v, float) and not math.isfinite(v))):
        return 0
    return v


def scan(device_path, subdir, folder_template="{author} - {title}", read_tags=True):
    """Every book-shaped thing under <device>/<subdir>.

    A book is either one audio file or one folder of them. Anything else -
    the player's own database files, a stray cover - is ignored rather than
    reported, because the shelf is for books.
    """
    subdir = books_subdir(device_path, subdir)
    root = device_root(device_path, subdir)
    if not root.is_dir():
        return []

    idx = index_mod.load(device_path).get("entries", {})
    # By the name composed: the player may list it decomposed (naming.nfc).
    # The first of two keys that compose alike wins, as folder.js has it.
    by_nfc = {}
    for k, v in idx.items():
        by_nfc.setdefault(nfc(k), v)
    out = []
    for p in sorted(root.iterdir()):
        if p.name.startswith(".") or p.name == INDEX_DIRNAME or is_link(p):
            continue
        if p.is_dir():
            size, count, files = _dir_stats(p)
            if not files:
                continue
            entry = {"name": p.name, "kind": "dir", "bytes": size,
                     "files": count, "paths": [str(f) for f in files]}
        elif regular(p) and p.suffix.lower() in AUDIO_EXT:
            entry = {"name": p.name, "kind": "file", "bytes": p.stat().st_size,
                     "files": 1, "paths": [str(p)]}
        else:
            continue

        # Under this name, but perhaps of a same-named book in another folder.
        # The index is the player's own file, so anything may be in it: a
        # record that is not an object is no record, and files that are not a
        # list say nothing of tags. folder.js reads it the same way.
        rec = by_nfc.get(nfc(p.name))
        if isinstance(rec, dict) and rec and index_mod.in_folder(rec, subdir):
            files = rec.get("files") if isinstance(rec.get("files"), list) else []
            entry.update({"itemId": _item_id(rec), "title": rec.get("title") or p.stem,
                          "author": rec.get("author") or "", "series": rec.get("series") or "",
                          "source": "index", "itemUpdatedAt": _item_time(rec),
                          "tagged": bool(files) and all(
                              f.get("tags") for f in files if isinstance(f, dict))})
        elif read_tags:
            t = tags_mod.read_book([Path(x) for x in entry["paths"]])
            # For a folder, the per-file title is usually a chapter name. The
            # album is the book; failing that the folder is a better guess
            # than "Part 1".
            title = (t.get("album") or p.name) if entry["kind"] == "dir" else t.get("title")
            entry.update({"itemId": None, "title": title or p.stem,
                          "author": t.get("author") or "", "series": "",
                          "source": "tags" if (t.get("title") or t.get("author")) else "name"})
        else:
            entry.update({"itemId": None, "title": p.stem, "author": "",
                          "series": "", "source": "name"})
        out.append(entry)

    # Anything the index still claims for this folder but the folder no
    # longer has was deleted outside this tool; stop reporting it. Only this
    # folder's records: the index is the whole player's. Only records as they
    # were when this looked: a copy running beside it may have added one since.
    index_mod.prune(device_path, {nfc(e["name"]) for e in out}, seen=idx, subdir=subdir)
    return out


def free_space(device_path):
    try:
        u = shutil.disk_usage(str(device_path))
        return {"free": u.free, "total": u.total, "used": u.used}
    except OSError:
        return {}


def stale(entry, item):
    """Whether the server has changed this book since it was copied: its
    details or its files. Only known for books this tool copied."""
    if entry.get("source") != "index":
        return False
    then, now = entry.get("itemUpdatedAt") or 0, item.get("updatedAt") or 0
    return bool(then and now and now > then)


def diff(server_items, device_entries, folder_template="{author} - {title}"):
    """Line the two sides up.

    Matching runs id -> expected-device-name -> normalised title/author, in
    that order, each one only for what the previous did not resolve.
    """
    by_id = {i["id"]: i for i in server_items if i.get("id")}
    by_name = {}
    by_key = {}
    for i in server_items:
        by_name.setdefault(nfc(target_name(i, folder_template)), i)
        k = norm_key(i.get("title"), i.get("author"))
        if k is not None:
            by_key.setdefault(k, i)

    both, device_only = [], []
    matched_ids = set()

    for e in device_entries:
        item = None
        how = None
        if e.get("itemId") and e["itemId"] in by_id:
            item, how = by_id[e["itemId"]], "id"
        if item is None:
            stem = nfc(Path(e["name"]).stem if e["kind"] == "file" else e["name"])
            if stem in by_name:
                item, how = by_name[stem], "name"
        if item is None and (e.get("title") or e.get("author")):
            k = norm_key(e.get("title"), e.get("author"))
            if k is not None and k in by_key:
                item, how = by_key[k], "tags"
        if item is not None:
            matched_ids.add(item["id"])
            both.append({**e, "item": item, "itemId": item["id"], "matchedBy": how,
                         "stale": stale(e, item)})
        else:
            device_only.append(e)

    server_only = [i for i in server_items if i["id"] not in matched_ids]
    return {"both": both, "serverOnly": server_only, "deviceOnly": device_only}


def status(device_path, subdir, server_items, folder_template="{author} - {title}",
           read_tags=True):
    """The whole picture, ready to render."""
    entries = scan(device_path, subdir, folder_template, read_tags=read_tags)
    d = diff(server_items, entries, folder_template)
    d["free"] = free_space(device_path)
    d["onDeviceBytes"] = sum(e["bytes"] for e in entries)
    return d
