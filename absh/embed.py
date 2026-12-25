"""The tags Audiobookshelf's own "Embed Metadata" would write.

Mirrors getFFMetadataObject in server/utils/ffmpegHelpers.js, which ffmpeg
then writes with -map_metadata 1 -map_metadata 0: these keys win, anything
else already in the file stays. Each file also gets its track number, as
ffmpeg is given -metadata track=<index>.

Audiobookshelf itself does the writing, through its Embed Metadata tool;
this is what lets a copy know whether what was embedded is still current
without asking the server to embed again.
"""
import hashlib
import json
import unicodedata
from pathlib import Path

from . import tags as tags_mod
from .naming import AUDIO_EXT


def _names(v, key="name"):
    if isinstance(v, list):
        return [x.get(key) if isinstance(x, dict) else str(x) for x in v if x]
    return []


def ffmetadata(full):
    """The ffmetadata keys for a full library item (GET /api/items/:id?expanded=1)."""
    media = full.get("media") or {}
    meta = media.get("metadata") or {}
    authors = ", ".join(n for n in _names(meta.get("authors")) if n) or meta.get("authorName") or ""
    narrators = ", ".join(n for n in _names(meta.get("narrators"), None) if n) \
        if isinstance(meta.get("narrators"), list) else (meta.get("narratorName") or "")
    series = []
    for s in meta.get("series") or []:
        if isinstance(s, dict) and s.get("name"):
            seq = s.get("sequence") or (s.get("bookSeries") or {}).get("sequence")
            series.append(s["name"] + (f" #{seq}" if seq else ""))
    title = meta.get("title") or ""
    subtitle = meta.get("subtitle") or ""
    out = {
        "title": title,
        "artist": authors,
        "album_artist": authors,
        "album": title + (f": {subtitle}" if subtitle else ""),
        "genre": "; ".join(g for g in (meta.get("genres") or []) if g),
        "date": str(meta.get("publishedYear") or ""),
        "comment": meta.get("description") or "",
        "description": meta.get("description") or "",
        "composer": narrators,
        "copyright": meta.get("publisher") or "",
        "grouping": "; ".join(series),
    }
    # ffmpeg drops empty values, and so does Audiobookshelf before it.
    return {k: v for k, v in out.items() if v}


def digest(full):
    """A fingerprint of what Embed Metadata would write for this book: its
    details and its files' track numbers. The same details, the same value."""
    want = [ffmetadata(full), [(f["relPath"], f["index"]) for f in audio_files(full)]]
    raw = json.dumps(want, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:16]


# What a copy reads back after an embed, to see that it happened. Audiobookshelf
# drops a failed embed from its task list in the same moment it marks it
# failed, so asking the server cannot tell a failed embed from a finished one;
# the files can. Only what ffmpeg writes the same way into both containers
# Audiobookshelf gives it (MP4 for .m4b/.m4a/.mp4, ID3v2 for .mp3) and the
# built-in reader reads back exactly: not the description or comment, which
# are long and can hold anything, nor the year, whose frame differs between
# ID3 versions. Each key's value is joined from a list - authors, narrators,
# genres, series - and is compared as the set of its parts, in case the
# server lists them in another order than the one it embedded.
CHECKED = {"title": None, "album": None, "artist": ",", "album_artist": ",",
           "composer": ",", "genre": ";", "grouping": ";"}
TAGGED_EXT = {".m4b", ".m4a", ".mp4", ".mp3"}


def _norm(s):
    return " ".join(unicodedata.normalize("NFC", str(s)).split()).casefold()


def _parts(s, sep):
    if sep is None:
        return [_norm(s)]
    return sorted(p for p in (_norm(x) for x in str(s).split(sep)) if p)


# What ffprobe reports of an ID3v2 tag (.mp3) is not always what is in it.
# Its reader, read_ttag in ffmpeg's libavformat/id3v2.c (6.1 through 8.0),
# takes a genre (TCON) that starts with a number from 0 to 191 - "20th
# Century", "3 Minute Reads", "(9) Metal" - for an old ID3v1 genre code and
# reports the name for that code instead: "Alternative", "Dance", "Metal".
# So a genre Audiobookshelf wrote correctly can come back different from
# the server, and the probe would take a good embed for a failed one. The
# probe leaves the genre of an .mp3 out; the read-back after the copy reads
# TCON as it is written and still checks it. No other checked key is
# changed that way: read_ttag rewrites only TCON (and splits TXXX into its
# name and value), and the frames it merges - the date from TYER, TDAT and
# TIME - and the track and disc numbers are not checked here.
NOT_PROBED = {".mp3": {"genre"}}


def _differ(full, got, skip=()):
    """The checked keys of what Embed Metadata writes for `full` that `got`,
    {key: [values]}, does not hold, but for those in `skip`."""
    want = {k: v for k, v in ffmetadata(full).items() if k in CHECKED and k not in skip}
    return [k for k, v in want.items()
            if not any(_parts(g, CHECKED[k]) == _parts(v, CHECKED[k]) for g in got.get(k, []))]


def unwritten(full, paths):
    """The files among `paths` (copies of the book's audio) whose tags are not
    what Embed Metadata writes for `full`, each with the keys that differ:
    [(path, [key, ...])]. A file this cannot read - another format, which
    Audiobookshelf tags in ways not checked here, or a tag stored in a form
    the reader does not decode - is left out: no answer is not a wrong one."""
    out = []
    for path in paths:
        if Path(path).suffix.lower() not in TAGGED_EXT:
            continue
        try:
            got = tags_mod.embedded(path)
        except (OSError, ValueError, IndexError):
            got = None
        if got is None:
            continue
        bad = _differ(full, got)
        if bad:
            out.append((path, bad))
    return out


def missing(full, tags, name):
    """The keys of what Embed Metadata writes for `full` that the file `name`
    on the server does not hold, by `tags` as ffprobe reports them there:
    one string a key, the keys lower-cased. The keys ffprobe does not report
    as written for a file of that format (NOT_PROBED) are not compared."""
    skip = NOT_PROBED.get(Path(name).suffix.lower(), ())
    return _differ(full, {k: [v] for k, v in tags.items()}, skip)


def embedded_files(full):
    """The audio files an embed of `full` writes into, as (ino, filename):
    each audio entry the book includes, by its own inode - the one
    Audiobookshelf finds the file to embed by, and to probe by - and only
    those of a format whose tags are checked."""
    out = []
    for af in (full.get("media") or {}).get("audioFiles") or []:
        name = (af.get("metadata") or {}).get("filename") or ""
        if af.get("exclude") or af.get("ino") is None or Path(name).suffix.lower() not in TAGGED_EXT:
            continue
        out.append((str(af["ino"]), name))
    return out


def _library_file_for(afs, lfs):
    """The library file each audio entry is downloaded as, or None.

    Audiobookshelf serves a download by looking its inode up among the
    item's library files. An audio entry's own record can be out of date -
    its inode, its name, even its path - after the file was replaced or
    renamed on disk; asking by that inode is a 404, and a rescan does not
    mend it, since the library files are already right. So each audio entry
    is matched to a library file: by path first (a disk can give a replaced
    file's inode to another file of the book), then by inode (a file renamed
    on disk keeps it), then by relative path (which tells CD1/01.mp3 from
    CD2/01.mp3), then by file name. What is left is paired in order among
    the library files that are audio, but only when as many are left on
    each side."""
    meta = lambda x: x.get("metadata") or {}
    is_audio = lambda lf: lf.get("fileType") == "audio" if lf.get("fileType") \
        else Path(meta(lf).get("filename") or "").suffix.lower() in AUDIO_EXT
    keys = [(lambda x: meta(x).get("path") or None),
            (lambda x: str(x.get("ino")) if x.get("ino") is not None else None)] + \
        [(lambda x, k=k: meta(x).get(k) or None) for k in ("relPath", "filename")]
    got = [None] * len(afs)
    free = [lf for lf in lfs if lf.get("ino") is not None]
    for key in keys:
        for i, af in enumerate(afs):
            if got[i] is None and key(af) is not None:
                hit = next((lf for lf in free if key(lf) == key(af)), None)
                if hit is not None:
                    got[i] = hit
                    free.remove(hit)
    left = [i for i, g in enumerate(got) if g is None]
    free = [lf for lf in free if is_audio(lf)]
    if left and len(left) == len(free):
        by_name = lambda x: meta(x).get("relPath") or meta(x).get("filename") or ""
        for i, lf in zip(sorted(left, key=lambda i: by_name(afs[i])), sorted(free, key=by_name)):
            got[i] = lf
    return got


def audio_files(full):
    """The book's audio files, in the order the download zip lists them,
    with what identifies each on the server."""
    media = full.get("media") or {}
    afs = [af for af in media.get("audioFiles") or []
           if not af.get("exclude") and af.get("ino") is not None
           and (af.get("metadata") or {}).get("filename")]
    lfs = _library_file_for(afs, full.get("libraryFiles") or [])
    out = []
    for af, lf in zip(afs, lfs):
        # Name, size and time from the library file where there is one: that
        # is the file the download serves, and the audio entry's can be stale.
        m = (lf or {}).get("metadata") or {}
        m = {**af["metadata"], **{k: v for k, v in m.items() if v}}
        out.append({
            "ino": str((lf or af)["ino"]),
            "listed": lf is not None,       # among the files the server serves
            "index": af.get("index"),
            "filename": m["filename"],
            "relPath": m.get("relPath") or m["filename"],
            "size": int(m.get("size") or 0),
            "mtimeMs": int(float(m.get("mtimeMs") or 0)),
        })
    out.sort(key=lambda f: f["relPath"])
    return out
