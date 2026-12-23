"""Read the metadata embedded in an audio file.

Needed because a book that is on the device but not on the server has no
library item to describe it - the only thing that knows what it is, is the file
itself.

mutagen is used when it is importable, because it handles the long tail. It is
optional on purpose: the native messaging host is launched by the browser with
whatever Python is on PATH, and must not fail because a package is missing. The
fallback below parses just the handful of fields this tool needs, straight out
of the MP4 atom tree and the ID3v2 frame list.
"""
import os
import re
import struct
from pathlib import Path

try:  # pragma: no cover - presence depends on the environment
    import mutagen
except Exception:  # pragma: no cover
    mutagen = None

EMPTY = {"title": "", "author": "", "album": "", "series": "", "track": 0, "duration": 0.0}


# ------------------------------------------------------------------ MP4/M4A
def _mp4_atoms(data, start, end):
    """Yield (name, payload_start, payload_end) for atoms in a byte range."""
    i = start
    while i + 8 <= end:
        size = struct.unpack(">I", data[i:i + 4])[0]
        name = data[i + 4:i + 8]
        if size == 1:                      # 64-bit extended size
            if i + 16 > end:
                return
            size = struct.unpack(">Q", data[i + 8:i + 16])[0]
            body = i + 16
        elif size == 0:                    # runs to the end of the file
            size = end - i
            body = i + 8
        else:
            body = i + 8
        if size < 8 or i + size > end:
            return
        yield name, body, i + size
        i += size


def _mp4_find(data, path, start=0, end=None):
    """Walk a path of atom names, e.g. (b"moov", b"udta", b"meta")."""
    end = len(data) if end is None else end
    for name, body, stop in _mp4_atoms(data, start, end):
        if name != path[0]:
            continue
        if len(path) == 1:
            return body, stop
        # `meta` carries a 4-byte version/flags before its children; nothing
        # else in this path does, and skipping it wrongly loses every tag.
        if name == b"meta":
            body += 4
        return _mp4_find(data, path[1:], body, stop)
    return None


def _mp4_text(data, start, end):
    """The `data` child of a metadata atom, as text."""
    for name, body, stop in _mp4_atoms(data, start, end):
        if name == b"data" and stop - body > 8:
            return data[body + 8:stop].decode("utf-8", "replace").strip()
    return ""


def _mp4_int(data, start, end):
    for name, body, stop in _mp4_atoms(data, start, end):
        if name == b"data":
            raw = data[body + 8:stop]
            if len(raw) >= 4:
                return struct.unpack(">H", raw[2:4])[0]
    return 0


MP4_KEYS = {
    b"\xa9nam": "title",
    b"\xa9ART": "author",
    b"aART": "albumartist",
    b"\xa9alb": "album",
    b"\xa9wrt": "composer",
    b"trkn": "track",
}


def _mp4_top_level(f, size, want):
    """(payload_start, end) of the first top-level atom named `want`.

    The same walk as _mp4_atoms, the same bounds and the same give-ups, but
    reading only each atom's header. A book is hundreds of megabytes of mdat
    with the tags in a moov of a few kilobytes - often after the audio - and
    this runs for every book on every status, frequently over USB.
    """
    i = 0
    while i + 8 <= size:
        f.seek(i)
        head = f.read(16 if i + 16 <= size else 8)
        if len(head) < 8:
            return None
        n, name = struct.unpack(">I", head[:4])[0], head[4:8]
        if n == 1:                         # 64-bit extended size
            if len(head) < 16:
                return None
            n, body = struct.unpack(">Q", head[8:16])[0], i + 16
        elif n == 0:                       # runs to the end of the file
            n, body = size - i, i + 8
        else:
            body = i + 8
        if n < 8 or i + n > size:
            return None
        if name == want:
            return body, i + n
        i += n
    return None


def _read_mp4(path):
    out = dict(EMPTY)
    with open(path, "rb") as f:
        moov = _mp4_top_level(f, os.fstat(f.fileno()).st_size, b"moov")
        if not moov:
            return out
        f.seek(moov[0])
        data = f.read(moov[1] - moov[0])
    found = _mp4_find(data, (b"udta", b"meta", b"ilst"))
    if not found:
        return out
    start, end = found
    raw = {}
    for name, body, stop in _mp4_atoms(data, start, end):
        key = MP4_KEYS.get(name)
        if not key:
            continue
        raw[key] = _mp4_int(data, body, stop) if key == "track" else _mp4_text(data, body, stop)
    out["title"] = raw.get("title", "")
    # An audiobook's "artist" is the narrator about as often as the author, so
    # prefer album artist, which conventionally carries the author.
    out["author"] = raw.get("albumartist") or raw.get("author") or raw.get("composer") or ""
    out["album"] = raw.get("album", "")
    out["track"] = raw.get("track", 0) or 0
    return out


# ---------------------------------------------------------------------- MP3
def _syncsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


ID3_KEYS = {b"TIT2": "title", b"TPE1": "author", b"TALB": "album",
            b"TPE2": "albumartist", b"TRCK": "track"}


def _id3_text(payload):
    if not payload:
        return ""
    enc, body = payload[0], payload[1:]
    try:
        if enc == 0:
            s = body.decode("latin-1")
        elif enc == 1:
            s = body.decode("utf-16", "replace")
        elif enc == 2:
            s = body.decode("utf-16-be", "replace")
        else:
            s = body.decode("utf-8", "replace")
    except Exception:
        s = body.decode("latin-1", "replace")
    return s.replace("\x00", " ").strip()


def _id3_frames(path):
    """(major version, [(frame id, flags, payload)]) of the ID3v2 tag at the
    start of a file, (None, []) when there is none. Only the tag is read: its
    header says how long it is, and the audio after it is never touched."""
    with open(path, "rb") as f:
        data = f.read(10)
        if len(data) < 10 or data[:3] != b"ID3":
            return None, []
        data += f.read(_syncsafe(data[6:10]))
    major = data[3]
    size = _syncsafe(data[6:10])
    end = min(10 + size, len(data))
    i = 10
    frames = []
    while i + 10 <= end:
        fid = data[i:i + 4]
        if not fid.strip(b"\x00"):
            break
        # v2.4 uses syncsafe frame sizes; v2.3 uses plain big-endian.
        fsize = _syncsafe(data[i + 4:i + 8]) if major >= 4 else struct.unpack(">I", data[i + 4:i + 8])[0]
        flags = data[i + 8:i + 10]
        i += 10
        if fsize <= 0 or i + fsize > end:
            break
        frames.append((fid, flags, data[i:i + fsize]))
        i += fsize
    return major, frames


def _read_id3(path):
    out = dict(EMPTY)
    raw = {}
    for fid, _flags, payload in _id3_frames(path)[1]:
        key = ID3_KEYS.get(fid)
        if key:
            raw[key] = _id3_text(payload)
    out["title"] = raw.get("title", "")
    out["author"] = raw.get("albumartist") or raw.get("author") or ""
    out["album"] = raw.get("album", "")
    m = re.match(r"\s*(\d+)", raw.get("track", "") or "")
    out["track"] = int(m.group(1)) if m else 0
    return out


# ------------------------------------------------------ what an embed wrote
# Audiobookshelf's Embed Metadata has ffmpeg write a book's details into its
# files, under ffmpeg's names for them. These are the atoms and frames ffmpeg
# puts those names in, for the ones a copy checks (embed.unwritten). An MP3
# gets ID3v2.3 from it; grouping has no frame of its own there, so ffmpeg
# writes a TXXX frame named "grouping" - TIT1 and GRP1, which other taggers
# use, are read too, so a file whose grouping is in any of them counts.
EMBED_MP4 = {b"\xa9nam": "title", b"\xa9ART": "artist", b"aART": "album_artist",
             b"\xa9alb": "album", b"\xa9wrt": "composer", b"\xa9gen": "genre",
             b"\xa9grp": "grouping"}
EMBED_ID3 = {b"TIT2": "title", b"TPE1": "artist", b"TPE2": "album_artist",
             b"TALB": "album", b"TCOM": "composer", b"TCON": "genre",
             b"TIT1": "grouping", b"GRP1": "grouping"}


def _id3_txxx(payload):
    """(name, value) of a TXXX frame. The name ends at a terminator as wide
    as the frame's encoding: two zero bytes, on a character boundary, for
    UTF-16."""
    if not payload:
        return "", ""
    enc, body = payload[0], payload[1:]
    if enc in (1, 2):
        cut = next((i for i in range(0, len(body) - 1, 2) if body[i:i + 2] == b"\x00\x00"), None)
        width = 2
    else:
        cut, width = body.find(b"\x00"), 1
        cut = None if cut < 0 else cut
    if cut is None:
        return _id3_text(payload), ""
    name = _id3_text(bytes([enc]) + body[:cut])
    return name, _id3_text(bytes([enc]) + body[cut + width:])


def embedded(path):
    """The text tags an embed checks, {ffmpeg's name: [values]}, read from the
    file's own header with the built-in readers (never mutagen, whose answer
    could differ with its version). None when this file cannot be read that
    way: not an MP4 or an MP3 by its content, or a tag stored in a form this
    does not decode - then nothing can be said about what was embedded."""
    path = Path(path)
    out = {}
    with open(path, "rb") as f:
        head = f.read(12)
    if head[4:8] == b"ftyp":
        with open(path, "rb") as f:
            moov = _mp4_top_level(f, os.fstat(f.fileno()).st_size, b"moov")
            if not moov:
                return None
            f.seek(moov[0])
            data = f.read(moov[1] - moov[0])
        found = _mp4_find(data, (b"udta", b"meta", b"ilst"))
        if not found:
            return out                     # an MP4 with no tags at all
        for name, body, stop in _mp4_atoms(data, *found):
            key = EMBED_MP4.get(name)
            if key:
                out.setdefault(key, []).append(_mp4_text(data, body, stop))
        return out
    if head[:3] == b"ID3":
        major, frames = _id3_frames(path)
        # v2.2 has three-letter frames; a tag-wide unsynchronisation or an
        # extended header changes the bytes. ffmpeg writes none of these.
        if major not in (3, 4) or head[5] & 0xC0:
            return None
        for fid, flags, payload in frames:
            key = "grouping" if fid == b"TXXX" else EMBED_ID3.get(fid)
            if not key:
                continue
            # A compressed, encrypted or unsynchronised frame is not text as it
            # stands (v2.3 flags these in its second flag byte's top bits,
            # v2.4 in its low ones).
            if flags[1] & (0xE0 if major == 3 else 0x4F):
                return None
            if fid == b"TXXX":
                name, value = _id3_txxx(payload)
                if name.lower() != "grouping":
                    continue
            else:
                value = _id3_text(payload)
            out.setdefault(key, []).append(value)
        return out
    if len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return out                         # MPEG audio with no tag in front
    return None


# --------------------------------------------------------------------- API
def _read_mutagen(path):
    f = mutagen.File(str(path), easy=True)
    if f is None:
        return None
    def first(*keys):
        for k in keys:
            v = f.tags.get(k) if f.tags else None
            if v:
                return str(v[0]).strip()
        return ""
    out = dict(EMPTY)
    out["title"] = first("title")
    out["author"] = first("albumartist", "artist", "composer")
    out["album"] = first("album")
    track = first("tracknumber")
    m = re.match(r"\s*(\d+)", track or "")
    out["track"] = int(m.group(1)) if m else 0
    try:
        out["duration"] = float(getattr(f.info, "length", 0) or 0)
    except Exception:
        out["duration"] = 0.0
    return out


def read(path):
    """Best-effort tags for one file. Never raises - a bad file is just blank."""
    path = Path(path)
    if mutagen is not None:
        try:
            got = _read_mutagen(path)
            if got and (got["title"] or got["author"]):
                return got
        except Exception:
            pass  # fall through to the built-in parsers
    try:
        suffix = path.suffix.lower()
        if suffix in (".m4a", ".m4b", ".mp4", ".m4p"):
            return _read_mp4(path)
        if suffix == ".mp3":
            return _read_id3(path)
    except Exception:
        pass
    return dict(EMPTY)


def read_book(files):
    """Tags describing a book made of one or more files.

    Takes the first file's title/author, and prefers the album as the book
    title when the per-file title is just a chapter name.
    """
    files = list(files)
    if not files:
        return dict(EMPTY)
    first = read(files[0])
    out = dict(first)
    if len(files) > 1 and first.get("album"):
        # Multi-file books tag each part with its chapter; the album is the book.
        out["title"] = first["album"]
    elif not out.get("title"):
        out["title"] = first.get("album") or Path(files[0]).stem
    return out


def available():
    """Which tag reader is in play - surfaced by `absh status` and the host."""
    return "mutagen" if mutagen is not None else "builtin"
