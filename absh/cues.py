"""Cue sheets beside a book, so Rockbox can skip from chapter to chapter.

Rockbox reads a cue sheet with the same name beside a file - book.m4a and
book.cue - when Settings > Playback Settings > Cuesheet Support is on. Next
and Previous then jump between chapters, and the playing screen's menu gets
"Browse Cuesheet", a list of them to pick from.

Builds from 2026-10-27 on also read the chapters inside a file (MP4 chapter
tracks, Nero and ID3v2 chapters) and show them as a cue sheet of their own,
and those win over a .cue beside the file (apps/cuesheet.c,
look_for_cuesheet_file). So a sheet from here is what Rockbox uses only for
a file with no chapters inside it - most MP3s, the parts of a book in
several files, a file Audiobookshelf has chapters for that the file lacks -
and on older builds, Rockbox 4.0 among them, which read no chapters inside
a file at all.

The chapters are Audiobookshelf's own (media.chapters on the expanded item),
in seconds from the start of the whole book. A book of several files has its
chapters laid end to end across them, in the order Audiobookshelf plays the
files; each file gets a cue sheet of the chapters inside it, timed from the
start of that file.

The format is the one a standalone script (make-cues.py) proved on a Clip
Zip: UTF-8 with a byte order mark (so Rockbox does not read it as
Latin-1), CRLF line ends, and a REM line that says this tool made it. That
line is how a sheet is known to be ours: one without it is never written
over or removed.

Pure: no files are touched here. extension/src/folder.js has the same
functions, held to these by the cue vectors in tests/fixtures/parity.
"""
import math
import re
from pathlib import Path

MARK = "REM made by audiobookshelf-helper"
EXT = ".cue"
# Rockbox reads at most 99 tracks from a cue sheet. Until 2026-11-28
# (5a4f73e8) it lost the 99th one's start time, so a book with more chapters
# gets 98 of them, spread evenly from the first to the last; one fewer is
# harmless on a build that has the fix.
MAX_TRACKS = 98
# Chapter times and file lengths are measured separately and never add up
# exactly. A chapter that reaches less than this far into a file is not in it.
SLACK = 0.5

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Half of a UTF-16 pair on its own (JSON can carry one) cannot be written as
# UTF-8; JavaScript's TextEncoder writes U+FFFD for it, and so does this.
_SURROGATE = re.compile("[\ud800-\udfff]")


def text(s):
    """A cue string. Rockbox ends one at the next double quote, so there are
    none; and it shows 80 characters at most. Whitespace is only ever a
    plain space, the one rule JavaScript and Python split alike. A lone
    surrogate becomes U+FFFD, as TextEncoder would write it."""
    s = _SURROGATE.sub("\ufffd", _CONTROL.sub(" ", str(s).replace('"', "'")))
    return re.sub(" +", " ", s).strip(" ")[:80]


def index(seconds):
    """MM:SS:FF, with 75 frames a second; Rockbox takes minutes past 99.
    Rounded half up, as JavaScript's Math.round does."""
    frames = math.floor(seconds * 75 + 0.5)
    return f"{frames // 4500:02d}:{frames // 75 % 60:02d}:{frames % 75:02d}"


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def picks(n):
    """Which of n chapters get a track: all of them up to MAX_TRACKS, else
    MAX_TRACKS spread evenly, the first and last always among them. Rounded
    half up in whole numbers, so JavaScript picks the same ones."""
    if n <= MAX_TRACKS:
        return list(range(n))
    span = MAX_TRACKS - 1
    return sorted({(2 * i * (n - 1) + span) // (2 * span) for i in range(MAX_TRACKS)})


def sheet(title, file_name, chapters):
    """The cue sheet for one file: chapters are (start, title) pairs, in
    order, timed from the start of that file."""
    lines = [MARK, f'TITLE "{title}"', f'FILE "{file_name}" WAVE']
    for n, (start, name) in enumerate((chapters[i] for i in picks(len(chapters))), 1):
        lines += [f"  TRACK {n:02d} AUDIO", f'    TITLE "{name}"', f"    INDEX 01 {index(start)}"]
    return "\ufeff" + "\r\n".join(lines) + "\r\n"


def chapters_of(full):
    """The book's chapters as (start, end, title), by start. A chapter with
    no usable start is dropped; one with no title gets its number. One with
    no end ends where the next starts, the last where the book does (or
    never, when the book's length is not known) - an endless chapter would
    reach into every later file of the book."""
    media = (full or {}).get("media") or {}
    got = []
    for i, c in enumerate(media.get("chapters") or []):
        if not isinstance(c, dict) or not _number(c.get("start")) or c["start"] < 0:
            continue
        end = float(c["end"]) if _number(c.get("end")) else None
        name = text(c.get("title")) if isinstance(c.get("title"), str) else ""
        got.append((float(c["start"]), end, name or f"Chapter {i + 1}"))
    got.sort(key=lambda c: c[0])
    total = media.get("duration")
    last = float(total) if _number(total) else math.inf
    return [(s, e if e is not None else got[k + 1][0] if k + 1 < len(got) else last, t)
            for k, (s, e, t) in enumerate(got)]


def _copied_as(af, pairs):
    """The name on the player of the file an audio entry describes, or None.
    By its path in the book's folder, or its file name; either may sit under
    a folder in the download's zip, so a path that ends with it counts when
    only one does."""
    m = af.get("metadata") if isinstance(af.get("metadata"), dict) else {}
    for key in (m.get("relPath"), m.get("filename")):
        if not isinstance(key, str) or not key:
            continue
        hit = [name for rel, name in pairs if rel == key]
        if not hit:
            hit = [name for rel, name in pairs if rel.endswith("/" + key)]
        if len(hit) == 1:
            return hit[0]
    return None


def sheets(full, pairs):
    """{cue file name: its text} for a book on the player.

    `pairs` are (relPath on the server, name on the player) for each audio
    file copied. A book in one file takes all its chapters. A book in
    several needs every file Audiobookshelf plays to be on the player, with
    a length: the chapters are placed by adding those lengths up, so a gap
    would put every later chapter in the wrong file. Anything missing, and
    the book gets no cue sheets at all rather than wrong ones.

    A file with fewer than two chapters gets none: one track is no use.
    """
    chaps = chapters_of(full)
    media = (full or {}).get("media") or {}
    meta = media.get("metadata") or {}
    afs = [af for af in media.get("audioFiles") or []
           if isinstance(af, dict) and not af.get("exclude")]
    if len(chaps) < 2 or not afs or not pairs:
        return {}

    if len(afs) == 1 and len(pairs) == 1:
        spans = [(pairs[0][1], 0.0, math.inf)]
    else:
        # Audiobookshelf plays the files, and times the chapters, by index.
        order = sorted(afs, key=lambda af: af["index"] if _number(af.get("index")) else math.inf)
        spans = []
        at = 0.0
        for af in order:
            name = _copied_as(af, pairs)
            length = af.get("duration")
            if name is None or not _number(length) or length <= 0:
                return {}
            spans.append((name, at, at + length))
            at += length
        if chaps[-1][0] >= at - SLACK:
            return {}                   # the chapters run past the files

    out = {}
    clash = set()
    for name, start, end in spans:
        if '"' in name or _CONTROL.search(name):
            continue
        if len(spans) == 1:
            inside = [(s, t) for s, _e, t in chaps]
        else:
            # A chapter carried over from the file before starts this one at 0.
            inside = [(max(0.0, s - start), t) for s, e, t in chaps
                      if s < end - SLACK and e > start + SLACK]
        if len(inside) < 2:
            continue
        cue = Path(name).stem + EXT
        if cue in out:
            clash.add(cue)              # book.mp3 and book.m4a: neither
        out[cue] = sheet(text(meta.get("title") or "") or text(Path(name).stem), name, inside)
    for cue in clash:
        del out[cue]
    return out


def cue_name(audio_name):
    """The name of the cue sheet beside an audio file."""
    return Path(audio_name).stem + EXT


def is_ours(data, audio_name=None):
    """Whether these bytes are a cue sheet this tool wrote - and, given an
    audio file's name, wrote for that file."""
    got = data.decode("utf-8-sig", errors="replace")
    return MARK in got and (audio_name is None or f'FILE "{audio_name}" WAVE' in got)
