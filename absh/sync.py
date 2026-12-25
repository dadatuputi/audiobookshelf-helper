"""Moving books between the server and the device.

Everything goes through the Audiobookshelf API. There is no second path that
reaches into the library's files directly: the server is the only thing this
needs to be able to see, which is the whole point of it being self-hosted.

Three operations, none of which raise on a per-book failure - a batch of 200
must not stop because one book's tags are odd. Errors are collected and
returned.

pull   server -> device   (download)
push   device -> server   (upload, undoing the .m4a rename on the way)
remove device            (delete, with hard containment checks)
"""
import contextlib
import errno
import os
import shutil
import stat
import tempfile
import time
import unicodedata
import zipfile
from email.message import Message
from email.utils import collapse_rfc2231_value
from pathlib import Path

from . import actionlog
from . import config as config_mod
from . import embed
from . import index as index_mod
from . import tags as tags_mod
from .abs_api import AbsError
from .device import books_subdir, device_root, is_link, refuse_links, regular, stale
from .naming import (AUDIO_EXT, MAX_NAME, clean, fit, free_name, nfc, out_ext, size,
                     source_ext, target_name)


def _noop(_ev):
    pass


# Where the system has it, a file on the player is opened so that a link in
# its place fails the open instead of being followed. Every path is checked
# for links before it is written (device.refuse_links); this closes the
# moment between that look and the open. Windows has no such flag, and there
# the look alone stands.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _no_follow(path, flags):
    return os.open(path, flags | _NOFOLLOW, 0o666)


# A file being written to the player has this in front of its name until it is
# whole. The listings skip dot-names, so it is never taken for a book, and one
# left by an unplugged player is swept away by the next copy.
PART = ".absh-part-"


class DeviceGone(Exception):
    """The player went away. Not a failure of the book: the run stops there,
    and what was left is reported so it can carry on when the player is back."""


def mount_of(device_path):
    """The filesystem the device folder is on, or None when it is not a
    folder at all."""
    try:
        st = os.stat(device_path)
    except (OSError, ValueError):
        return None
    return st.st_dev if stat.S_ISDIR(st.st_mode) else None


def device_present(device_path, mount=None):
    """Whether the player is still there: its folder, and, given the
    filesystem it was on when the run started, still that one. A mount
    point named in fstab stays behind as an empty folder when the player is
    unplugged; checking for the folder alone, the rest of a run went onto
    the computer's own disk."""
    now = mount_of(device_path)
    return now is not None and (mount is None or now == mount)


def _write_whole(dst, fill, wanted=None):
    """Fill `dst` under a hidden name beside it, then rename it into place.

    Copying straight to the real name left half a book there when the player
    was unplugged, and a file that exists is a file that is skipped next
    time - so a book stayed a chapter short for good. A rename on the same
    drive is all or nothing; the hidden file, if any, goes.

    `wanted`, given the whole hidden file, says whether it is to replace
    `dst`; if not, it goes and `dst` stays. Whether it was put in place.
    """
    part = dst.with_name(PART + dst.name)
    try:
        with open(part, "wb", opener=_no_follow) as out:
            fill(out)
        if wanted is not None and not wanted(part):
            part.unlink()
            return False
        os.replace(part, dst)
        return True
    except BaseException:
        try:
            part.unlink()
        except OSError:
            pass
        raise


def _sweep_parts(device_path, root, mount=None):
    """Remove what an interrupted copy left half-written."""
    if not device_present(device_path, mount):
        return
    try:
        for p in list(root.glob(PART + "*")) + list(root.glob("*/" + PART + "*")):
            # Not in a book folder that is a link: what is there is elsewhere.
            if is_link(p.parent):
                continue
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


class Report(dict):
    """Accumulates what happened, in a shape both the CLI and the host render."""

    def __init__(self):
        super().__init__(copied=0, skipped=0, updated=0, written=0, wrote={}, failed={}, noted={},
                         uploaded=0, removed=[], freed=0, errors=[], notes=[], books=0, interrupted=[])
        # The book being copied: what is said about it is kept by its id too,
        # since two editions can share a title and "<title>: why" cannot say
        # which of them it means.
        self.book = None

    def _by_book(self, key, said):
        if self.book is not None:
            was = self[key].get(self.book)
            self[key][self.book] = f"{was}; {said}" if was else said

    def fail(self, title, why):
        self["errors"].append(f"{title}: {why}")
        self._by_book("failed", str(why))

    def note(self, title, what):
        """Worth saying, but the book is fine: not an error."""
        self["notes"].append(f"{title}: {what}")
        self._by_book("noted", str(what))


# ------------------------------------------------------------------- pull
def already_on_device(opts, item):
    """The entry name this book already occupies, or None.

    Checked before downloading rather than after. Everything comes over the
    API now, so discovering a book is already present by fetching all of it
    first would make `pull --all` cost a full re-download every time.
    """
    root = device_root(opts["devicePath"], opts.get("subdir"))
    listed = _listed(root)
    # A record of another books folder is of a book there, not here.
    for name, rec in _folder_records(opts["devicePath"], opts.get("subdir")).items():
        # The key is the player's own, and the name found here is written to
        # and deleted in: one that leads out of the books folder is no place
        # of this book's.
        if not _valid_name(name) or not isinstance(rec, dict):
            continue
        # The player's own name is the one the book is reached by: it may
        # list the name decomposed where the record has it composed. Read
        # from the listing, not asked of the disk: APFS, and Chrome's folder
        # access on a Mac, open either form by the other and Linux does not,
        # so exists() named the book one way there and the other here.
        if rec.get("itemId") and rec["itemId"] == item.get("id") and nfc(name) in listed:
            return listed[nfc(name)]
    return None


def _folder_records(device_path, subdir):
    """The index's records of the books folder `subdir`, by name."""
    return index_mod.folder_entries(index_mod.load(device_path).get("entries", {}), subdir)


def _listed(root):
    """Each name in the books folder `root`, by its composed form
    (naming.nfc). Where two names compose alike, as Linux can hold, the
    one already composed is kept: it is the one this tool wrote."""
    out = {}
    try:
        for n in sorted(p.name for p in root.iterdir()):
            if nfc(n) not in out or n == nfc(n):
                out[nfc(n)] = n
    except OSError:
        pass
    return out


def taken_names(device_path, root, subdir=None):
    """Every name in use in the books folder, and which library item holds it.

    A name is a folder's name or a file's stem: the template does not know
    yet whether a book arrives as one file or a folder of them. An index
    record whose book has since been deleted from the device holds nothing,
    and neither does one of another books folder than `subdir`, the folder
    `root` is. Names are composed (naming.nfc), as new ones are: the player
    may list them decomposed, and a new name that only looked free would
    land on a book already there.
    """
    taken = {}
    listed = _listed(root)
    for n in listed:
        taken[Path(n).stem if (root / listed[n]).is_file() else n] = None
    for name, rec in _folder_records(device_path, subdir).items():
        if (_valid_name(name) and isinstance(rec, dict)
                and rec.get("itemId") and nfc(name) in listed):
            taken[nfc(Path(name).stem if rec.get("kind") == "file" else name)] = rec["itemId"]
    return taken


def pull_book(client, item, opts, report, emit=_noop):
    """Put one server book on the device, over the API."""
    root = device_root(opts["devicePath"], opts.get("subdir"))
    name = target_name(item, opts.get("folderTemplate"))
    rename = bool(opts.get("renameM4b", True))
    title = item.get("title") or name

    def step(done, total, label):
        emit({"event": "progress", "id": item.get("id"), "title": title,
              "file": label, "done": done, "total": total})

    full = _full_item(client, item)
    if full is not None:
        return _pull_files(client, item, full, opts, report, step, root, name, rename)

    force = bool(opts.get("force"))
    have = already_on_device(opts, item)
    was = (index_mod.find(_folder_records(opts["devicePath"], opts.get("subdir")), have)
           if have else None)
    was = was if isinstance(was, dict) else {}
    # Changed on the server since it was copied: fetched again and compared,
    # and only what differs is written, as a forced copy does. Skipping it
    # would leave "Update on player" doing nothing, for good.
    changed = bool(have) and stale({"source": "index", "itemUpdatedAt": was.get("itemUpdatedAt")}, item)
    if have and not force and not changed:
        report["skipped"] += 1
        step(1, 1, have)
        return have

    if have:
        # Into the place it already has, so it is not copied twice, and
        # under the names its files have there now, which may be ones given
        # them on the player.
        name = Path(have).stem if was.get("kind") == "file" else have
        have_names = [have] if was.get("kind") == "file" else _zip_names(was)
    else:
        try:
            name = free_name(name, item, taken_names(opts["devicePath"], root, opts.get("subdir")))
        except ValueError as e:
            report.fail(title, str(e))
            return None
        have_names = []
    got = _download(client, item, root, name, rename, report, step, opts["devicePath"],
                    mount=opts.get("deviceMount"), force=force or changed, have=have,
                    have_kind=was.get("kind") if have else None, have_names=have_names)
    if got is None:
        return None
    written, entry_name, kind, src_ext = got
    if kind == "dir" and was.get("kind") == "dir":
        _drop_leftovers(root / entry_name, was, {p.name for p in written})

    if not device_present(opts["devicePath"], opts.get("deviceMount")):
        raise DeviceGone()
    _record(report, title, opts["devicePath"], entry_name, item,
            [{"name": p.name, "size": p.stat().st_size} for p in written if p.exists()],
            kind, src_ext, opts.get("subdir"))
    report["books"] += 1
    return entry_name


def _record(report, title, device_path, entry_name, item, files, kind, src_ext, subdir):
    """Write the book's record, and say so when it could not be: the book is
    on the player, but without its record the next copy takes it for one
    this tool did not copy and downloads it again in full."""
    if not index_mod.record(device_path, entry_name, item, files, kind,
                            source_ext=src_ext, subdir=subdir):
        report.note(title, "copied, but the player's index (.absh/index.json) could not be "
                           "written, so the next copy will download it again")


def _valid_name(n):
    """A plain file name, as the index should hold: none that leads out."""
    return isinstance(n, str) and n not in ("", ".", "..") and "/" not in n and "\\" not in n


def _zip_names(rec):
    """The names a book's parts have on the player, for pairing in order
    with the parts of its zip, sorted by name - or none when that order is
    not the record's.

    This path writes its record in that sorted order. A copy made file by
    file over the API writes it in the server's track order, which can
    differ: paired by place, one part's audio would go under another's
    name. Such a record (its files carry an inode) is kept only for a book
    of one file, where there is nothing to mix up; otherwise the parts get
    the names this tool gives, and the old ones go as leftovers."""
    files = _rec_files(rec)
    names = [f.get("name") for f in files if f.get("name")]
    if len(names) > 1 and any("ino" in f for f in files):
        return []
    return names


def _split_on_server(report, title, n):
    """A book that is one file on the player and in parts on the server now.
    Left as it is, and said as a note, not a failure: nothing here can put it
    right, so it would turn every pull --all red until someone does."""
    report.note(title, f"the book is now {n} file(s) on the server but not on the player; "
                       f"remove it from the player and copy it again")
    report["skipped"] += 1


def _put(dst, src_open, force, report):
    """Write one file of a downloaded book to the player: whole when it is
    not there, only the sectors that differ when forced, else left be.
    Written whole or not at all, so one that exists is complete."""
    if dst.exists() and force:
        with src_open() as src:
            n = _diff_write(dst, src)
        report["written"] += n
        report["copied" if n else "skipped"] += 1
    elif dst.exists():
        report["skipped"] += 1
    else:
        with src_open() as src:
            _write_whole(dst, lambda out: shutil.copyfileobj(src, out))
        report["written"] += dst.stat().st_size
        report["copied"] += 1


def _download_name(disposition):
    """The file name a Content-Disposition header gives, or None.

    Read with the standard library's MIME parser, which decodes RFC 2231/5987
    "filename*=UTF-8''..." values. When both forms are there, RFC 6266 4.3
    says filename* wins: Audiobookshelf (through Express) puts a plain ASCII
    fallback first, with "?" for whatever ASCII lacks."""
    msg = Message()
    msg["Content-Disposition"] = disposition
    names = [v for k, v in msg.get_params([], header="content-disposition") if k == "filename"]
    for v in names:
        if isinstance(v, tuple):
            return collapse_rfc2231_value(v)
    return names[0] if names and names[0] else None


def _length(r):
    """The size the response says it is, or None when it does not say."""
    try:
        return int(r.headers.get("Content-Length") or "")
    except (AttributeError, TypeError, ValueError):
        return None


def _room_for(r, folder):
    """Fail as a full player does when the response says it is bigger than
    the room left, before any of it is written: filled up and then thrown
    away, a book too big took minutes to fail and left the player full
    meanwhile. With no length given, the copy finds out as it goes."""
    need = _length(r)
    if need is not None and need > shutil.disk_usage(str(folder)).free:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _download_one(r, srcname, root, name, rename, report, step, device_path, mount, force, have,
                  have_kind, have_names, title):
    """Put a book that downloads as one file on the player, straight from the
    response: kept whole in the system's temp folder first, a book of a few
    GB filled memory where that folder is a RAM disk (Fedora, Arch), and
    every byte was written twice. It goes under a hidden name until whole,
    or, when it is there already and forced, only the sectors that differ
    are written as it arrives."""
    src_ext = Path(srcname).suffix.lower()
    if src_ext not in AUDIO_EXT:
        # One file that is not a book: a sign-in page from a proxy, say.
        # Put on the player under the book's name it would be taken for
        # the book, and never copied again.
        report.fail(title, f"the download is not an audio file ({srcname or 'no name given'})")
        return None
    if not device_present(device_path, mount):
        raise DeviceGone()
    ext = out_ext(srcname, rename)
    if have_kind == "dir":
        # One file now, in a folder of its own on the player: it stays
        # there, as _pull_files keeps it, rather than land beside it.
        target = root / name
        refuse_links(root, target)
        target.mkdir(parents=True, exist_ok=True)
        part = fit(clean(Path(srcname).stem), MAX_NAME - 6 - size(ext))
        dst = target / (have_names[0] if len(have_names) == 1 and _valid_name(have_names[0])
                        else f"001 - {part}{ext}")
        refuse_links(root, dst)
        step(1, 1, dst.name)
        if not dst.exists():
            # Only a file written whole needs room: one there is left be,
            # or, forced, written over in place.
            _room_for(r, target)
        _put(dst, lambda: contextlib.nullcontext(r), force, report)
        return [dst], name, "dir", src_ext
    dst = root / (have if have and list(have_names) == [have] else f"{name}{ext}")
    refuse_links(root, dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    step(1, 1, dst.name)
    if dst.exists() and not force:
        # A file this tool did not record, under the name this book gets:
        # the same size is taken for the book and left be, as before; any
        # other is replaced once the download is whole. When the server
        # gives that size up front, nothing is read or written for it, and
        # a full player holding the book still skips it rather than fail.
        had = dst.stat().st_size
        if _length(r) == had:
            report["skipped"] += 1
            return [dst], dst.name, "file", src_ext
        _room_for(r, dst.parent)
        if _write_whole(dst, lambda out: shutil.copyfileobj(r, out),
                        wanted=lambda part: part.stat().st_size != had):
            report["written"] += dst.stat().st_size
            report["copied"] += 1
        else:
            report["skipped"] += 1
    else:
        # Forced, it is compared with what is there, and only what differs
        # is written in place - a same-size file with the wrong bytes is put
        # right, and that needs no room. Not there, it is written whole.
        if not dst.exists():
            _room_for(r, dst.parent)
        _put(dst, lambda: contextlib.nullcontext(r), force, report)
    return [dst], dst.name, "file", src_ext


def _download(client, item, root, name, rename, report, step, device_path, mount=None, force=False,
              have=None, have_kind=None, have_names=()):
    """Fetch over the API. One file, or a zip for a multi-file book.

    `have` is the book's entry on the player when it is there already, and
    `have_names` the names its files have there, kept when there is one for
    each file downloaded: a book renamed on the player is written over, not
    copied beside itself.

    Raises DeviceGone if the player is not there to write to, rather than
    making its folders again: on a Mac that would put /Volumes/<player> on
    the main disk."""
    title = item.get("title") or name
    tmp = None
    try:
        step(0, 1, "downloading")
        with client.open_download(item["id"]) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            srcname = _download_name(r.headers.get("Content-Disposition") or "") or ""
            if "zip" not in ctype and not srcname.lower().endswith(".zip"):
                return _download_one(r, srcname, root, name, rename, report, step, device_path,
                                     mount, force, have, have_kind, have_names, title)
            # A zip is read out of order, from its directory at the end, so
            # it is kept aside whole first. Nothing else is.
            tmp = _spool(r)

        if not device_present(device_path, mount):
            raise DeviceGone()
        target = root / name
        if have_kind != "file":
            refuse_links(root, target)
            target.mkdir(parents=True, exist_ok=True)
        written = []
        src_ext = ""
        with zipfile.ZipFile(tmp) as z:
            members = [n for n in z.namelist() if Path(n).suffix.lower() in AUDIO_EXT]
            if not members:
                report.fail(title, "download contained no audio files")
                return None
            if have_kind == "file":
                # One file on the player. Still one on the server - zipped
                # because its folder holds a cover too - it goes over it;
                # more than one, and a folder made beside the file would
                # leave the book there twice, so as _pull_files says it.
                if len(members) != 1:
                    _split_on_server(report, title, len(members))
                    return None
                dst = root / have
                refuse_links(root, dst)
                step(1, 1, dst.name)
                _put(dst, lambda: z.open(members[0]), force, report)
                return [dst], have, "file", Path(members[0]).suffix.lower()
            keep = len(have_names) == len(members)
            for i, member in enumerate(sorted(members), 1):
                src_ext = src_ext or Path(member).suffix.lower()
                ext = out_ext(member, rename)
                # Names are rebuilt from the index, never taken from the
                # archive, so a crafted zip cannot escape the target dir.
                part = fit(clean(Path(member).stem), MAX_NAME - 6 - size(ext))
                dst = target / (have_names[i - 1] if keep and _valid_name(have_names[i - 1])
                                else f"{i:03d} - {part}{ext}")
                refuse_links(root, dst)
                step(i, len(members), dst.name)
                # One that exists is complete: a book cut off at file 20
                # carries on at 21. Forced, only what differs is written.
                _put(dst, lambda: z.open(member), force, report)
                written.append(dst)
        return written, name, "dir", src_ext

    except DeviceGone:
        raise
    except OSError as e:
        if not device_present(device_path, mount):
            raise DeviceGone() from e
        report.fail(title, f"download failed - {e}")
        return None
    except (AbsError, zipfile.BadZipFile) as e:
        report.fail(title, f"download failed - {e}")
        return None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


# ------------------------------------------------- file by file, by bytes
# With the full item from the server, a book is copied file by file and each
# file is compared with what the index says is on the player: the server's
# inode, size and mtime for that file. A file the server has not changed is
# not downloaded at all. One that did change, or a forced copy, is downloaded
# and compared with the player's copy block by block, and only the sectors
# that differ are written.
#
# Tags are Audiobookshelf's to write: asked to, it runs its own Embed
# Metadata on the book, which rewrites the files in the library, and the
# result is copied as above. The index keeps a fingerprint of the details
# that were embedded, so a book is only embedded again when they change.

BLOCK = 1 << 20      # compared at a time
SECTOR = 4096        # written at a time, when it differs
EMBED_POLL = 1.0     # seconds between asking whether an embed is done
EMBED_TIMEOUT = 1800 # a long book on a slow disk; ffmpeg only copies streams


def _full_item(client, item):
    """The item with its files, or None when the server (or a test double)
    cannot say - then the whole-book download is used, as before."""
    get = getattr(client, "item", None)
    if get is None or getattr(client, "open_file", None) is None:
        return None
    try:
        full = get(item["id"])
    except AbsError:
        return None
    return full if isinstance(full, dict) and embed.audio_files(full) else None


def _blocks(src, size=None):
    """`src` read in whole blocks, the last one shorter. A network stream
    can hand over less than was asked for; a block made of what came is
    still compared sector by sector from its start."""
    size = size or BLOCK
    while True:
        chunk = src.read(size)
        if not chunk:
            return
        if len(chunk) < size:
            buf = bytearray(chunk)
            while len(buf) < size:
                more = src.read(size - len(buf))
                if not more:
                    break
                buf += more
            chunk = bytes(buf)
        yield chunk


def _put_changed(out, pos, data, old):
    """Write the sectors of `data` at `pos` that differ from `old`."""
    written = 0
    for i in range(0, len(data), SECTOR):
        new = data[i:i + SECTOR]
        if old[i:i + SECTOR] != new:
            out.seek(pos + i)
            out.write(new)
            written += len(new)
    return written


def _diff_write(dst, src):
    """Make `dst` equal to `src`, writing only the sectors that differ.

    `src` may be the download itself. One that drops partway has changed
    some of the file and not the rest, and that file has the size of a
    whole one: it is removed, so the next copy writes it again rather than
    take it for whole."""
    written = 0
    pos = 0
    try:
        with open(dst, "r+b", opener=_no_follow) as out:
            for block in _blocks(src):
                out.seek(pos)
                written += _put_changed(out, pos, block, out.read(len(block)))
                pos += len(block)
            out.seek(0, 2)
            if out.tell() != pos:
                out.truncate(pos)
    except BaseException:
        if written:
            try:
                os.unlink(dst)
            except OSError:
                pass
        raise
    return written


class EmbedRefused(Exception):
    """Audiobookshelf would not embed: the key is not an admin's, or the
    embed failed. The book is copied as it is, and the report says why."""


_BUSY_MESSAGE = "already in queue or processing"


def _already_embedding(client, item_id, err):
    """Whether a 400 from embed-metadata means the book is being embedded.

    Audiobookshelf (2.26 through 3.0.1) answers 400 for two things: a book
    already queued or being embedded, with "Library item is already in queue
    or processing"; and a book it cannot embed at all - missing on disk, no
    audio tracks, not a book - with a bare "Bad Request". Waiting on the
    second finds no task, calls the embed done, and records tags that were
    never written. The message tells them apart; when a proxy has replaced
    it, the task list does."""
    if _BUSY_MESSAGE in (err.detail or "").lower():
        return True
    try:
        return bool(client.embedding(item_id))
    except AbsError:
        return False


def _embed_on_server(client, item_id, step):
    """Run Audiobookshelf's Embed Metadata on the book and wait for it.

    It answers at once and works as a task; a finished task drops off the
    list, so done is when the book is neither queued nor running."""
    try:
        client.embed_metadata(item_id)
    except AbsError as e:
        if e.status in (401, 403):
            raise EmbedRefused("embedding tags needs an API key that belongs to an admin in Audiobookshelf")
        if e.status != 400 or not _already_embedding(client, item_id, e):
            raise EmbedRefused(f"Audiobookshelf would not embed: {e}")
    deadline = time.monotonic() + EMBED_TIMEOUT
    while True:
        step(0, 1, "Audiobookshelf is writing tags")
        if not client.embedding(item_id):
            return
        if time.monotonic() > deadline:
            raise EmbedRefused("Audiobookshelf took too long to write tags")
        time.sleep(EMBED_POLL)


class EmbedFailed(Exception):
    """Audiobookshelf ran the embed, and its files do not hold the tags. The
    book is not copied: the copy was asked for with tags, and this one would
    go to the player without them."""


def _check_embedded(client, item, asked):
    """Ask the server what the book's files hold now, and raise EmbedFailed
    when any of them does not hold what the embed was to write.

    Audiobookshelf (2.26 through 3.0.1) takes a failed embed off its task
    list in the same moment it marks it failed, so the poll above sees it
    go just as it sees a finished one go. The files tell them apart, and
    the server can say what they hold without a download: it runs ffprobe
    on each one the embed wrote. A file it cannot answer for - the probe
    failed, or it no longer lists the inode - says nothing either way, and
    is left to the read-back after the copy. A book edited in
    Audiobookshelf after it was fetched but before the task ran holds the
    newer details, so a file is taken as tagged if it carries either."""
    probe = getattr(client, "file_tags", None)
    if probe is None:
        return
    files = embed.embedded_files(asked)
    bad = []
    for ino, name in files:
        try:
            got = probe(item["id"], ino)
        except AbsError:
            got = None
        if got is not None and embed.missing(asked, got, name):
            bad.append((ino, name, got))
    if bad:
        now = _full_item(client, item)
        if now is not None:
            bad = [b for b in bad if embed.missing(now, b[2], b[1])]
    if not bad:
        return
    why = ("Audiobookshelf could not write the tags into {}, so the book was not copied; "
           "it needs write access to the book's folder on the server - check that, then "
           "its logs, or copy without embedding tags")
    n = len(bad)
    raise EmbedFailed(why.format(f"{n} of {len(files)} files" if n < len(files)
                                 else "its files" if n > 1 else "its file"))


def _layout(entry_name, files, root, rename, kind, have_names=None):
    """Where each server file goes on the player.

    `have_names` are the names the book's files already have on the player,
    in order. When there is one for each server file they are kept, so a
    book renamed on the player is written over, not copied a second time."""
    if kind == "file":
        f = files[0]
        fname = have_names[0] if have_names else f"{entry_name}{out_ext(f['filename'], rename)}"
        return [root / fname]
    target = root / entry_name
    if have_names and len(have_names) == len(files):
        return [target / n for n in have_names]
    out = []
    for i, f in enumerate(files, 1):
        ext = out_ext(f["filename"], rename)
        part = fit(clean(Path(f["relPath"]).stem), MAX_NAME - 6 - size(ext))
        out.append(target / f"{i:03d} - {part}{ext}")
    return out


def _rec_files(rec):
    """A record's files, as far as they can be read. The index is the
    player's own file, so anything may be in it: a record that is not an
    object, or files that are not a list, list none."""
    files = rec.get("files") if isinstance(rec, dict) else None
    return [f for f in files if isinstance(f, dict)] if isinstance(files, list) else []


def _recorded_names(rec):
    """The names of the files the record says this tool wrote. From the
    player's own index, so only plain names: none that leads out."""
    return [n for n in (r.get("name") for r in _rec_files(rec))
            if isinstance(n, str) and n not in ("", ".", "..") and "/" not in n and "\\" not in n]


def _fold(name):
    """A name as a case-blind filesystem sees it, near enough: FAT and exFAT
    on the player, and a Mac's own disks, take "Part 1" and "part 1" for one
    file. NFC, then a plain lower(): folder.js does the same with
    normalize("NFC").toLowerCase(), and casefold() has no match there."""
    return unicodedata.normalize("NFC", name).lower()


def _one_folded(names, name):
    """The one of `names` that a case-blind disk takes for `name`, or None.

    For a recorded name the player does not list as such: FAT, exFAT and a
    Mac open "Old A" on a file listed "old a", so that file is the recorded
    one there, and is taken for it here too or the two would differ. Never
    one of two that fold alike: a disk that tells case apart can hold both,
    and either may be someone else's."""
    hits = [n for n in names if isinstance(n, str) and _fold(n) == _fold(name)]
    return hits[0] if len(hits) == 1 else None


def _drop_leftovers(folder, rec, kept):
    """Remove the files a book's record lists that its new layout does not.

    When the server's copy of a book gains or loses files, they are written
    under new names, and the old ones would stay beside them: the player
    would play the book twice. Only files the record says this tool wrote
    go; anything else in the folder is someone else's. A recorded name that
    differs from a kept one only in case, or that opens the same file, is
    the file just written, and stays."""
    if is_link(folder):
        return
    kept_folded = {_fold(k) for k in kept}
    for n in _recorded_names(rec or {}):
        if _fold(n) in kept_folded:
            continue
        p = folder / n
        try:
            if not p.is_file() or p.is_symlink():
                continue
            if any(_same_file(p, folder / k) for k in kept):
                continue
            p.unlink()
        except OSError:
            pass                    # a leftover is untidy, not a failed copy


def _same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _names_there(root, have, rec, files, expected):
    """The names the server's `files` have on the player now, in their
    order, or none to keep: from the book's record, or else the files in its
    folder that carry the very names `expected` (the layout this tool would
    give it now). Not any file there that looks like one of this tool's: one
    someone added would be written over with a part of the book, recorded as
    this tool's, and so deleted later as a leftover."""
    if rec.get("kind") == "file":
        return [have]
    folder = root / have
    recs = [r for r in _rec_files(rec) if _valid_name(r.get("name"))]
    # Each recorded name as the player lists it, matched by its composed
    # form: the record may have it composed where the player lists it
    # decomposed. Read from the listing, not opened by name: APFS opens
    # either form by the other and Linux does not, so the record would keep
    # one form there and the other here.
    # One listed in another case only is the recorded one on a case-blind
    # disk (_one_folded). Two recorded names that land on one file are not
    # the book's parts.
    listed = _listed(folder)
    there = [listed.get(nfc(r["name"])) or _one_folded(listed.values(), r["name"])
             for r in recs]
    if (recs and all(n and (folder / n).is_file() for n in there)
            and len({_fold(n) for n in there}) == len(there)):
        return _in_server_order([{**r, "name": n} for r, n in zip(recs, there)], files)
    want = {_fold(n): i for i, n in enumerate(expected)}
    found = {}
    try:
        for p in folder.iterdir():
            if p.is_file() and _fold(p.name) in want:
                found.setdefault(want[_fold(p.name)], p.name)
    except OSError:
        return []
    return [found[i] for i in sorted(found)]


def _in_server_order(recs, files):
    """The recorded names lined up with the server's files, or none.

    A record written file by file over the API names each file's inode, so
    each name goes back to its own file, whatever the server's order now. A
    record written from a zip lists the parts sorted by name, and the zip's
    parts are the book's files by their paths; it lines up only when the
    server lists them in that order too. Otherwise one part's audio would
    be written under another's name."""
    names = [r["name"] for r in recs]
    if len(names) == 1 == len(files):
        return names
    inos = [r.get("ino") for r in recs]
    if all(isinstance(i, str) and i for i in inos) and len(set(inos)) == len(inos):
        by_ino = dict(zip(inos, names))
        out = [by_ino.get(f["ino"]) for f in files]
        return out if all(out) else []
    paths = [f["relPath"] for f in files]
    if not any("ino" in r for r in recs) and paths == sorted(paths):
        return names
    return []


def _record_differs(rec, item, out_files):
    """Whether the index has to be written again although no file changed.

    Its files' names or tags can differ from what is there now, and so can
    the book itself: a new description moves the item's updatedAt without
    touching a file. A record left with the old time would keep the book
    marked as changed on the server for good, and every copy would pick it."""
    if not rec:
        return True
    was = rec.get("files") or []
    if not isinstance(was, list) or not all(isinstance(x, dict) for x in was):
        return True                 # the player's own file, so anything may be in it
    return ([x.get("name") for x in was] != [x["name"] for x in out_files]
            or any("ino" not in x for x in was)
            or [x.get("tags") for x in was] != [x["tags"] for x in out_files]
            or (rec.get("itemUpdatedAt") or 0) != (item.get("updatedAt") or 0)
            or any((rec.get(k) or "") != (item.get(k) or "") for k in ("title", "author", "series")))


def _spool(r):
    """Copy a download to a temp file of its own and return its path: for a
    zip, which is read out of order.

    The caller removes it once it is on the player, but only learns its name
    from here: a download that drops partway is removed here, or it stays in
    the temp folder - up to a whole book each time."""
    with tempfile.NamedTemporaryFile(delete=False) as fh:
        try:
            shutil.copyfileobj(r, fh)
        except BaseException:
            fh.close()
            try:
                os.unlink(fh.name)
            except OSError:
                pass
            raise
        return Path(fh.name)


def _pull_files(client, item, full, opts, report, step, root, name, rename):
    title = item.get("title") or name
    device_path = opts["devicePath"]
    mount = opts.get("deviceMount")
    force = bool(opts.get("force"))
    files = embed.audio_files(full)

    have = already_on_device(opts, item)
    rec = index_mod.find(_folder_records(device_path, opts.get("subdir")), have) if have else None
    rec = rec if isinstance(rec, dict) else None
    kind_now = "file" if len(files) == 1 else "dir"
    if have and rec and rec.get("kind") == "dir" and kind_now == "file":
        # A one-file book in a folder of its own: how Audiobookshelf's
        # download hands over a book whose folder holds more than its audio,
        # so older versions of this tool copied it that way. It stays so.
        kind_now = "dir"
    if have and rec and rec.get("kind") != kind_now:
        _split_on_server(report, title, len(files))
        return None

    # Tags: embedded on the server when its details differ from what was
    # embedded last time this book was copied. Its files then change on the
    # server, perhaps before Audiobookshelf notices, so each is fetched again.
    # By the name composed: the player may list a file decomposed (naming.nfc)
    # that its record has composed.
    old = {nfc(r["name"]) if isinstance(r.get("name"), str) else r.get("name"): r
           for r in _rec_files(rec)}
    digest = embed.digest(full)
    had = {r.get("tags") for r in old.values()} if old else {None}
    refetch = False
    asked = None                    # the details an embed was asked to write
    if config_mod.writes_tags(opts) and had != {digest}:
        try:
            asked = full
            _embed_on_server(client, item["id"], step)
            _check_embedded(client, item, asked)
        except EmbedFailed as e:
            report.fail(title, str(e))
            return None
        except (EmbedRefused, AbsError) as e:
            report.note(title, f"copied without tags - {e}")
            digest = None
            asked = None
        else:
            refetch = True
            full = _full_item(client, item) or full
            files = embed.audio_files(full)
            # The embed rewrote the book's files, and Audiobookshelf moves its
            # updatedAt for that. The record takes the new time, or the book
            # would show as changed on the server as soon as it was copied.
            after = full.get("updatedAt") or 0
            if isinstance(after, (int, float)) and after > (item.get("updatedAt") or 0):
                item = dict(item, updatedAt=after)
    elif had != {digest}:
        digest = None               # not embedded, or embedded before a change

    if have:
        entry_name = have
    else:
        try:
            entry_name = free_name(name, item, taken_names(device_path, root, opts.get("subdir")))
        except ValueError as e:
            report.fail(title, str(e))
            return None
    kind = kind_now
    dsts = _layout(entry_name, files, root, rename, kind)
    if have:
        dsts = _layout(entry_name, files, root, rename, kind,
                       _names_there(root, have, rec or {"kind": kind}, files, [d.name for d in dsts]))
    if kind == "file":
        entry_name = dsts[0].name
    # Before anything is looked at or written: a book folder or file that is
    # a link would be read, compared and written through to wherever it leads.
    for d in dsts:
        refuse_links(root, d)

    # A recorded name the player lists only in another case is the file it
    # opens on a case-blind disk (_one_folded), and is taken for it here too.
    # Not while a file of the recorded name is listed beside it, as a disk
    # that tells case apart can hold: that one is the recorded file.
    listed_here = _listed(dsts[0].parent) if dsts else {}

    def old_record(name):
        r = old.get(nfc(name))
        if r is None:
            k = _one_folded(old, name)
            r = old[k] if k is not None and k not in listed_here else None
        return r

    out_files = []
    src_ext = ""
    changed = False
    asking = None
    try:
        for n, (f, dst) in enumerate(zip(files, dsts), 1):
            src_ext = src_ext or Path(f["filename"]).suffix.lower()
            r = old_record(dst.name)
            same_src = bool(r) and r.get("ino") == f["ino"] and r.get("srcSize") == f["size"] \
                and r.get("srcMtime") == f["mtimeMs"]
            here = dst.is_file()
            intact = here and r is not None and dst.stat().st_size == r.get("size")
            # A book this tool copied before it kept per-file records: same
            # size as the server's file means it is the server's file.
            legacy = here and r is not None and "ino" not in r and dst.stat().st_size == f["size"]
            record = {"name": dst.name, "ino": f["ino"], "srcSize": f["size"],
                      "srcMtime": f["mtimeMs"], "tags": digest}

            if not force and not refetch and ((same_src and intact) or legacy):
                record["size"] = dst.stat().st_size
                out_files.append(record)
                continue

            asking = f
            step(n - 1, len(files), dst.name)
            # Gone since the last file: stop, rather than make the player's
            # folders again on this disk below.
            if not device_present(device_path, mount):
                raise DeviceGone()
            dst.parent.mkdir(parents=True, exist_ok=True)
            # Straight from the download to the player, as _download_one does.
            with client.open_file(item["id"], f["ino"]) as src:
                if here:
                    report["written"] += _diff_write(dst, src)
                    report["updated"] += 1
                else:
                    _write_whole(dst, lambda out: shutil.copyfileobj(src, out))
                    report["written"] += dst.stat().st_size
                    report["copied"] += 1
            changed = True
            record["size"] = dst.stat().st_size
            out_files.append(record)
    except DeviceGone:
        raise
    except OSError as e:
        if not device_present(device_path, mount):
            raise DeviceGone() from e
        report.fail(title, f"copy failed - {e}")
        return None
    except AbsError as e:
        why = f"download failed - {e}"
        if e.status == 404 and asking is not None and asking.get("listed"):
            # The inode asked for came from the server's own list of the
            # book's files, so what it lists is not on its disk.
            why += ("; Audiobookshelf lists a file for this book that it cannot find - "
                    "open the book there and choose Re-Scan")
        report.fail(title, why)
        return None

    step(len(files), len(files), entry_name)
    unwritten = set()
    if asked is not None:
        # The server said the embed was done, but it can say that of one that
        # failed: Audiobookshelf takes a failed task off its list in the same
        # moment it marks it failed. So the copies are read back. A book
        # edited in Audiobookshelf after it was fetched but before the task
        # ran holds the newer details, so a file is taken as tagged if it
        # carries either what was asked for or what the server says now.
        unwritten = {p for p, _ in embed.unwritten(asked, dsts)}
        if unwritten and full is not asked:
            unwritten &= {p for p, _ in embed.unwritten(full, dsts)}
    if unwritten:
        # Without the fingerprint recorded, the next copy asks for the tags
        # again - and, while the cause stays, downloads the book again too.
        # Most often the cause is a library folder Audiobookshelf cannot
        # write to, so the note says to look there first.
        why = ("Audiobookshelf didn't write {}; it needs write access to the book's "
               "folder on the server - check that, then its logs")
        if len(unwritten) < len(dsts):
            n = len(unwritten)
            report.note(title, f"{n} of {len(dsts)} files {'was' if n == 1 else 'were'} "
                               f"copied without tags - " + why.format("it" if n == 1 else "them"))
        else:
            report.note(title, "copied without tags - " + why.format("them"))
        for r in out_files:
            r["tags"] = None
    if kind == "dir" and rec:
        _drop_leftovers(root / entry_name, rec, {d.name for d in dsts})
    if changed or _record_differs(rec, item, out_files):
        if not device_present(device_path, mount):
            raise DeviceGone()
        _record(report, title, device_path, entry_name, item, out_files, kind, src_ext,
                opts.get("subdir"))
    if changed or not have:
        report["books"] += 1
    else:
        report["skipped"] += 1
    return entry_name


def pull(client, items, opts, emit=_noop):
    """Copy `items` to the player. If it goes away partway, stop and list
    what was not copied in report["interrupted"], rather than failing each
    remaining book in turn - the caller carries on when it is back."""
    report = Report()
    # The filesystem the player is on now; any other later means it went.
    opts = {**opts, "subdir": books_subdir(opts["devicePath"], opts.get("subdir")),
            "deviceMount": mount_of(opts["devicePath"])}
    _sweep_parts(opts["devicePath"], device_root(opts["devicePath"], opts.get("subdir")),
                 opts["deviceMount"])
    for n, item in enumerate(items, 1):
        if not device_present(opts["devicePath"], opts["deviceMount"]):
            report["interrupted"] = [i.get("id") for i in items[n - 1:]]
            break
        emit({"event": "item", "id": item.get("id"), "title": item.get("title"),
              "index": n, "count": len(items), "op": "pull"})
        before = report["written"]
        report.book = item.get("id")
        try:
            pull_book(client, item, opts, report, emit)
            # What this book put on the player, so a forced copy can say how
            # many books it changed and not only how many it checked.
            report["wrote"][item.get("id")] = report["written"] - before
        except DeviceGone:
            report["interrupted"] = [i.get("id") for i in items[n - 1:]]
            break
        except Exception as e:                      # one bad book, not the batch
            report.fail(item.get("title", "?"), str(e))
        report.book = None
    return report


# ------------------------------------------------------------------- push
def push_entry(client, entry, opts, report, emit=_noop):
    """Upload a device-only book to Audiobookshelf."""
    title = entry.get("title") or Path(entry["name"]).stem
    author = entry.get("author") or ""
    library_id = opts.get("libraryId")
    folder_id = opts.get("folderId")
    if not library_id or not folder_id:
        report.fail(title, "no target library/folder chosen for upload")
        return None

    paths = [Path(p) for p in entry.get("paths", [])]
    # Only plain files: a link put there since the look could lead anywhere
    # on this machine, and what it leads to would be uploaded.
    paths = [p for p in paths if regular(p)]
    if not paths:
        report.fail(title, "no audio files found on the device")
        return None

    # Undo the rename on the way back: the file was .m4b on the server and we
    # only called it .m4a so the player would touch it.
    files = []
    for i, p in enumerate(paths, 1):
        upload_name = p.name
        if opts.get("restoreM4b", True):
            ext = source_ext(p.name)
            if ext != p.suffix.lower():
                upload_name = p.stem + ext
        emit({"event": "progress", "title": title, "file": upload_name,
              "done": i, "total": len(paths)})
        files.append((upload_name, p))

    try:
        client.upload(library_id, folder_id, title, author, files,
                      series=entry.get("series") or None)
    except AbsError as e:
        report.fail(title, f"upload failed - {e}")
        # The status alone: the error's words can carry the server's address,
        # which the log never holds. Without one, a fixed word for what went
        # wrong ("unreachable"), so the line still says something.
        actionlog.record("push failed", title=title, library=library_id,
                         status=e.status or e.reason or "failed")
        return None

    actionlog.record("push", title=title, files=[n for n, _ in files], library=library_id,
                     folder=folder_id)
    report["uploaded"] += 1
    report["books"] += 1
    return title


def push(client, entries, opts, emit=_noop):
    report = Report()
    for n, entry in enumerate(entries, 1):
        emit({"event": "item", "title": entry.get("title"), "name": entry.get("name"),
              "index": n, "count": len(entries), "op": "push"})
        try:
            push_entry(client, entry, opts, report, emit)
        except Exception as e:
            report.fail(entry.get("title", "?"), str(e))
    return report


# ----------------------------------------------------------------- remove
def remove(names, opts, emit=_noop):
    """Delete entries from the device.

    The only destructive path, so every name is checked to be a single path
    component resolving to a real child of the device folder - no traversal,
    no symlink following, nothing outside the subdir.
    """
    opts = {**opts, "subdir": books_subdir(opts["devicePath"], opts.get("subdir"))}
    root = device_root(opts["devicePath"], opts.get("subdir"))
    mount = mount_of(opts["devicePath"])
    if mount is None:
        raise ValueError(f"device not mounted at {opts['devicePath']}")
    # device_root refused a books folder that is, or is reached through, a
    # link, so this is the player's own: a book that resolves anywhere but
    # in it leads off the player. Compared with the folder as it resolves,
    # not as typed, which on Windows and a Mac may differ only in case.
    root_r = root.resolve()
    report = Report()
    logged = {}

    for name in names:
        name = str(name)
        # What fails is kept by the name asked for as well: the extension
        # knows a removal by the entry's name, and without this it found no
        # failure under it and called the book removed.
        report.book = name
        if not device_present(opts["devicePath"], mount):
            # Another filesystem under the same folder now: whatever has
            # that name there is not the player's book.
            report.fail(name, "the player went away")
            continue
        if not name or name in (".", "..") or Path(name).name != name:
            report.fail(name, "refusing a name that is not a single entry")
            continue
        p = root / name
        if is_link(p):
            report.fail(name, "refusing a symlink")
            continue
        if not p.exists():
            report.fail(name, "not on the device")
            continue
        try:
            if p.resolve().parent != root_r:
                report.fail(name, "resolves outside the device folder")
                continue
            emit({"event": "item", "title": name, "op": "remove"})
            if p.is_dir():
                # Counted without following a link inside, as rmtree removes
                # it; os.walk would still walk into a Windows junction.
                size = 0
                for top, dirs, files in os.walk(p):
                    dirs[:] = [n for n in dirs if not is_link(Path(top) / n)]
                    size += sum(os.lstat(Path(top) / n).st_size
                                for n in files if regular(Path(top) / n))
                shutil.rmtree(p)
            else:
                size = p.stat().st_size
                p.unlink()
            report["freed"] += size
            report["removed"].append(name)
        except OSError as e:
            report.fail(name, str(e))
            # An OSError's words carry the whole path; the log says why alone.
            logged[name] = e.strerror or type(e).__name__
    report.book = None
    # Named as the player shows them, under the player's folder name: the
    # rest of the path says nothing about what was removed.
    player = Path(opts["devicePath"]).name
    where = (opts.get("subdir") or "").strip("/\\")
    for name in report["removed"]:
        actionlog.record("remove", player=player, name=f"{where}/{name}" if where else name)
    for name, why in report["failed"].items():
        actionlog.record("remove refused", player=player, name=name, why=logged.get(name, why))

    if report["removed"] and device_present(opts["devicePath"], mount):
        index_mod.forget(opts["devicePath"], report["removed"], opts.get("subdir"))
    return report
