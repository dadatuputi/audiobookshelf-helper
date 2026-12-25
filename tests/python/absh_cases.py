"""Cases that pin what absh does: naming, the files a pull, push and remove
leave on a player, scan and classification of device trees, and the built-in
MP4/ID3 tag readers.

They began as the parity vectors that held Chrome's folder mode to the
helper. That mode is gone, and what is left is their real value: each case is
run through absh itself - sync.pull on a real temporary directory, device.scan
on real files - never by restating a rule here, and
tests/python/test_absh_cases.py asserts the outcomes that matter and that a
pull comes out the same on a disk that folds Unicode forms or case.

What each case gives is also committed, under tests/python/fixtures/absh_cases/,
and test_absh_cases.py compares a fresh run with those files byte for byte.
They are the expected outputs: a change to a rule in absh/ (a tag decoded with
the wrong byte order, a book keyed differently) fails there, and the diff of
the regenerated files is the review of what it changed.

    python3 tests/python/absh_cases.py --write    # after a deliberate change
    python3 tests/python/absh_cases.py --check    # what the test does
"""
import argparse
import base64
import json
import shutil
import struct
import sys
import tempfile
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent / "fixtures" / "absh_cases"
sys.path.insert(0, str(ROOT))

from absh import device as device_mod   # noqa: E402
from absh import index as index_mod     # noqa: E402
from absh import naming, sync, tags     # noqa: E402
from absh.abs_api import AbsError, normalize_item  # noqa: E402

B64 = lambda b: base64.b64encode(b).decode()   # noqa: E731


# ------------------------------------------------------------ file makers
def atom(name, payload):
    return struct.pack(">I", len(payload) + 8) + name + payload


def data_atom(text, raw=None):
    body = raw if raw is not None else text.encode("utf-8")
    return atom(b"data", struct.pack(">II", 1, 0) + body)


def mp4(fields, *, mdat_before=0, big_moov=False, extra=b""):
    """A real atom tree. `fields` maps atom names to text or raw bytes."""
    ilst = b"".join(atom(k, data_atom(None, v if isinstance(v, bytes) else v.encode()))
                    for k, v in fields.items())
    meta = atom(b"meta", b"\x00\x00\x00\x00" + atom(b"ilst", ilst))
    moov_body = atom(b"udta", meta)
    if big_moov:
        # A 64-bit size: size field 1, then the real size in 8 more bytes.
        moov = struct.pack(">I", 1) + b"moov" + struct.pack(">Q", len(moov_body) + 16) + moov_body
    else:
        moov = atom(b"moov", moov_body)
    head = atom(b"ftyp", b"M4A \x00\x00\x00\x00")
    if mdat_before:
        head += atom(b"mdat", b"\x07" * mdat_before)
    return head + moov + extra


def id3(frames, major=3, pad=0):
    body = b""
    for fid, payload in frames:
        size = (struct.pack(">I", len(payload)) if major < 4 else
                bytes((len(payload) >> s) & 0x7F for s in (21, 14, 7, 0)))
        body += fid + size + b"\x00\x00" + payload
    body += b"\x00" * pad
    header = b"ID3" + bytes([major, 0, 0]) + bytes(
        (len(body) >> s) & 0x7F for s in (21, 14, 7, 0))
    return header + body + b"\xff\xfb\x90\x00" * 4


def latin1(text):
    return b"\x00" + text.encode("latin-1")


def audio(n, seed=1):
    return bytes((seed * 31 + i * 7) % 251 for i in range(n))


# ------------------------------------------------------------ tree helpers
def portable(tree):
    """Refuse a tree whose sibling names sort differently ignoring case.

    pathlib sorts case-insensitively on Windows and case-sensitively
    elsewhere, so such a tree scans in a different order on a Windows runner
    and a case could not hold on every OS. The difference for mixed-case
    names is real, and deliberately not what these cases are about."""
    kids = {}
    for rel in tree:
        parts = rel.split("/")
        for i in range(len(parts)):
            kids.setdefault("/".join(parts[:i]), set()).add(parts[i])
    for parent, names in kids.items():
        if sorted(names) != sorted(names, key=str.lower):
            raise SystemExit(f"names under {parent or '.'!r} sort differently ignoring "
                             f"case: {sorted(names)}")
    return tree


def build_tree(base, tree):
    """tree: {"relative/path": base64 | None}. None makes a directory."""
    portable(tree)
    for rel, b64 in sorted(tree.items()):
        p = base / rel
        if b64 is None:
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(b64))


def read_tree(base):
    """Every file and directory under base, except the sidecar index, which
    is reported on its own and carries a timestamp."""
    files, dirs = {}, []
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base).as_posix()
        if rel == ".absh" or rel.startswith(".absh/"):
            continue
        if p.is_dir():
            dirs.append(rel)
        else:
            files[rel] = p.stat().st_size
    return {"files": files, "dirs": dirs}


def read_index(base):
    entries = index_mod.load(str(base)).get("entries", {})
    return {k: {f: v for f, v in rec.items() if f != "syncedAt"} if isinstance(rec, dict) else rec
            for k, rec in sorted(entries.items())}


def NFD(s):
    """`s` decomposed, as macOS lists names on a FAT or exFAT card."""
    return unicodedata.normalize("NFD", s)


def index_tree(entries):
    """A sidecar index as base64, for trees that start with one."""
    raw = json.dumps({"version": 1, "entries": entries}).encode()
    return {".absh/index.json": B64(raw)}


class FakeResponse:
    def __init__(self, body, headers):
        self._body = body
        self.headers = headers

    def read(self, n=-1):
        if n is None or n < 0:
            out, self._body = self._body, b""
            return out
        out, self._body = self._body[:n], self._body[n:]
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeClient:
    """Serves the case's books as Audiobookshelf does:
    each item in full with its files, and the whole-book download with the
    same body bytes and the same two headers. A book the vector does not
    serve in full is refused, as a server that cannot say would refuse it,
    and the whole-book download is used instead."""

    def __init__(self, downloads=None, served=None):
        self.downloads = downloads or {}
        self.served = served or {}
        self.uploads = []

    def item(self, item_id):
        if item_id not in self.served:
            raise AbsError(f"Audiobookshelf /api/items/{item_id} responded 404", status=404)
        return self.served[item_id]["item"]

    def open_file(self, item_id, ino, timeout=None):
        body = self.served.get(item_id, {}).get("files", {}).get(ino)
        if body is None:
            raise AbsError(f"Audiobookshelf /api/items/{item_id}/file/{ino}/download responded 404",
                           status=404)
        return FakeResponse(base64.b64decode(body), {})

    def open_download(self, item_id, timeout=None):
        d = self.downloads[item_id]
        headers = {"Content-Type": d.get("contentType", "")}
        if d.get("disposition") is not None:
            headers["Content-Disposition"] = d["disposition"]
        return FakeResponse(base64.b64decode(d["body"]), headers)

    def upload(self, library_id, folder_id, title, author, files, series=None, timeout=None):
        self.uploads.append({
            "library": library_id, "folder": folder_id, "title": title,
            "author": author, "series": series,
            "files": [[name, Path(p).stat().st_size] for name, p in files]})
        return {"id": "li_new"}


def report_view(rep):
    return {k: rep[k] for k in ("copied", "skipped", "uploaded", "removed", "freed",
                                "errors", "failed", "notes", "books", "interrupted")}


# ------------------------------------------------------------ naming.json
CLEAN = [
    "Brian Jacques", "Pema Chödrön", 'a/b\\c:d*e?f"g<h>i|j', "", "   ", "///",
    "Tab\tand\nnewline", "  spaced   out  ", "Ærøskøbing", "ﬁligree ﬀ",
    "Ｆｕｌｌｗｉｄｔｈ", "日本語", "Crème brûlée – a novel", "x\x7fy",
    "über alles", "A B", "😀 emoji", "İstanbul", "naïve café", "Æsop",
    "L'Engle", "1/2 · 3", "\x1cfile\x1fsep", "trailing dot.", "..", "ﬀ́",
    # Other scripts are kept, accents on Latin letters still fold away.
    "Анна Каренина", "ノルウェイの森", "Ἰλιάς", "हिन्दी", "한국어", "Jo Nesbø", "Straße",
    "Crème - Война и мир", "Ünïcode 日本 – ελληνικά", "ｶﾀｶﾅ", "😀日本😀",
    # Names Windows keeps for devices, with or without an extension, and the
    # dots and spaces it drops from the end of a name.
    "CON", "prn", "Aux", "NUL.txt", "com1", "COM9.m4a", "LPT1 .mp3", "lpt0", "COM¹",
    "Console", "COM10", "LPTX", "Nul - Title", "Ends in dots...", "a . .", "...",
]

BOOKS = [
    ({"author": "Brian Jacques", "title": "Redwall"}, None),
    ({"author": "", "title": "Holes"}, "{author} - {title}"),
    ({"author": "Louis Sachar", "title": ""}, "{author} - {title}"),
    ({"author": "{title}", "title": "Echo"}, "{author} - {title}"),
    ({"author": "A", "title": "{author}"}, "{author} - {title}"),
    ({"author": "Brian Jacques", "title": "Redwall", "series": "Redwall 1"},
     "{series}/{title}"),
    ({"author": "Tolkien", "title": "The Hobbit", "series": None}, "{author}/{series}/{title}"),
    ({"author": "X", "title": "Y"}, ""),
    ({"title": "Only a title"}, "{title} ({author})"),
    ({"author": "  - - ", "title": " - "}, "{author} - {title}"),
    ({"author": "Pema Chödrön", "title": "When Things Fall Apart: Heart Advice"}, None),
    ({"author": "N", "title": "--Dashes--"}, "--{title}--"),
    ({"author": "Ann", "title": "Book", "series": "S"}, "{title}{title} [{series}]"),
    ({"author": "J.K. Rowling", "title": "Philosopher's Stone", "narrator": "Full Cast"},
     "{author} - {title} ({narrator})"),
    ({"author": "J.K. Rowling", "title": "Philosopher's Stone"}, "{title} ({narrator})"),
    ({"author": "Ann", "title": 'What? "No" <way> | maybe*'}, "{author} - {title}"),
    ({"author": "日本", "title": "本"}, None),
    ({"author": "A", "title": "B"}, "{unknown} {title}"),
    # Only spaces and hyphens are stripped from the ends - nothing else.
    ({"author": "_", "title": "_Under_."}, None),
    ({"author": "", "title": "-.-"}, "{author}--{title}--"),
    ({"author": "'", "title": "(Brackets)"}, "{author}{title}"),
    # Past naming.MAX_NAME: cut at a space, so a path stays under Rockbox's 260.
    ({"author": "Caroline Carlson", "series": "The Very Nearly Honorable League of Pirates #2",
      "title": "The Very Nearly Honorable League of Pirates The Terror of the Southlands Unabr"},
     "{author} - {title} - {series}"),
    ({"author": "George Selden, Garth Williams, Stacey Lee - editor, Stacey Lee - introduction",
      "title": "The Cricket in Times Square"}, None),
    ({"author": "A", "title": "x" * 200}, None),
    ({"author": "A", "title": "Words " * 20}, None),
    ({"author": "A", "title": "word " * 15 + "-, " + "y" * 30}, None),
    # Two editions told apart only by a closing tag: the cut keeps it.
    ({"author": "J.K. Rowling", "title": "Harry Potter and the Chamber of Secrets, Book 2",
      "series": "Harry Potter (Full Cast)"}, "{author} - {title} - {series}"),
    ({"author": "J.K. Rowling", "title": "Harry Potter and the Chamber of Secrets, Book 2",
      "series": "Harry Potter #2, Wizarding World #2"}, "{author} - {title} - {series}"),
    # Several authors keep only the first, and only when the name is too long.
    ({"author": "Ann, Bob", "title": "Short"}, None),
    ({"author": "Ann, Bob", "title": "x" * 100}, None),
    ({"author": "Ann, Bob", "title": "T" * 76}, "{title} {author}"),
    # Other scripts: kept, and cut by UTF-8 bytes, as Rockbox counts.
    ({"author": "Лев Толстой", "title": "Анна Каренина"}, None),
    ({"author": "村上春樹", "title": "ノルウェイの森 " * 20}, None),
    ({"author": "Pema Chödrön", "title": "Война и мир (Full Cast)", "series": "Серия"},
     "{author} - {title} - {series}"),
    # Reserved once the separator is stripped from the ends.
    ({"author": "", "title": "Nul"}, None),
    ({"author": "Aux", "title": ""}, None),
    ({"author": "A", "title": "Tale."}, "{author} - {title} -"),
]

SUBDIRS = ["AUDIOBOOKS", "", None, "../../etc", "../..", "/etc/passwd", "Music\\Books",
           "a//b/./c", "  Audio Books  ", "Untitled", "Untitled/x", "...", "日本",
           "Bücher/Hörbücher", "a:b/c*d", "\\\\server\\share", "Books./CON", "Книги",
           "Lydbøker", "Аудиокниги"]

PATHS = ["Book.m4b", "Book.M4B", ".hidden", "noext", "a.b.c", "dir/x.mp3",
         "Disc 1/01 - One.m4b", "./a.mp3", "a//b.mp3", ".m4b", "x.tar.gz", "..",
         "a/..", "dir/", "Café.Mp3", "a/b/c/d.flac"]

EXTS = [("Book.m4b", True), ("Book.m4b", False), ("Book.M4B", True), ("Book.m4a", True),
        ("Book.mp3", True), ("noext", True), (".m4b", True), ("dir/x.M4b", True),
        ("Book.M4A", False)]

KEYS = [("The Hobbit", "J.R.R. Tolkien"), ("Hobbit, The", "JRR Tolkien"),
        ("A Wrinkle in Time", "L'Engle"), ("Wrinkle in Time, A", "LEngle"),
        ("Redwall", "Brian Jacques"), ("redwall", "brian  jacques"), ("The", ""),
        ("A", "An"), ("", ""), ("The A Team", "B. A."), ("An Ant", "Anne, The"),
        ("Tolkien, J.R.R.", "x"), ("Crème Brûlée", "Ærø"), ("  The  End  ", None),
        ("War and Peace, the", "Tolstoy, Leo"), ("the  ", "the"), (None, None),
        ("Title — Subtitle", "Ün Ïcode"), ("A, an", "a"),
        # One author, two books: two keys. A title with nothing left has none.
        ("Анна Каренина", "Лев Толстой"), ("Война и мир", "Лев Толстой"),
        ("анна  каренина", "Лев Толстой"), ("ノルウェイの森", "村上春樹"),
        ("!!!", "Somebody"), ("Ἰλιάς, The", "Ὅμηρος")]

ITEMS = [
    {"id": "li_1", "relPath": "Brian Jacques/Redwall", "size": 100,
     "media": {"numTracks": 1, "metadata": {"title": "Redwall", "authorName": "Brian Jacques",
                                            "seriesName": "Redwall #1"}}},
    {"id": "li_2", "relPath": "x", "media": {"size": 55, "audioFiles": [{}, {}],
     "metadata": {"title": "", "authors": [{"name": "A"}, {"name": ""}, {"name": "B"}],
                  "series": [{"name": "S1"}, "S2", ""]}}},
    {"id": "li_3"},
    {"relPath": "No id here", "media": {"metadata": {}}},
    {"id": "li_4", "media": {"numTracks": 0, "metadata": {"title": "T", "authorName": "",
                                                           "authors": [{"name": "Late"}]}}},
    {"id": "li_5", "media": {"metadata": {"title": "PS", "narratorName": "Jim Dale"}}},
    {"id": "li_6", "media": {"metadata": {"title": "PS", "narrators": ["Hugh Laurie", "", "Cast"]}}},
    {"id": "li_7", "media": {"duration": 34925.62, "metadata": {
        "title": "Harry Potter and the Philosopher's Stone", "subtitle": "Full-Cast Edition",
        "publishedYear": 2025, "seriesName": "Harry Potter #1"}}},
    {"id": "li_8", "media": {"duration": "29880.4", "metadata": {"title": "T", "publishedYear": "1999"}}},
    {"id": "li_9", "media": {"duration": 2.5, "metadata": {"title": "Half"}}},
]

# naming.free_name: (name, item, taken) - two editions of one book share a name.
FREE = [
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {}),
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {"A - B": "1"}),
    ("A - B", {"id": "2"}, {"A - B": "1"}),
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {"A - B": None}),
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {"A - B": "2"}),
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {"a - b": "1"}),
    ("A - B", {"id": "3", "narrator": "Full Cast"}, {"A - B": "1", "A - B (Full Cast)": "2"}),
    ("A - B", {"id": "2", "narrator": "Full Cast"}, {"A - B": "1", "A - B (full cast)": "2"}),
    ("A - B", {"id": "3"}, {"A - B": "1", "A - B (2)": None}),
    ("Rowling - Stone (Jim Dale)", {"id": "2", "narrator": "Jim Dale"},
     {"Rowling - Stone (Jim Dale)": "1"}),
    ("A - B", {"id": "2", "narrator": "Fülł: Cäst?"}, {"A - B": "1"}),
    ("A - B", {"id": "2", "narrator": "日本語"}, {"A - B": "1"}),
    # A name already at naming.MAX_NAME is cut to make room for what tells it apart.
    ("Long " * 16, {"id": "2", "narrator": "Full Cast"}, {"Long " * 16: "1"}),
    ("L" * 80, {"id": "2", "narrator": "N" * 50}, {"L" * 80: "1"}),
    ("L" * 80, {"id": "3"}, {"L" * 80: "1"}),
]

# naming.fit: (text, limit)
FIT = [("short", 80), ("x" * 80, 80), ("x" * 81, 80), ("ab cd ef", 5), ("abcdef gh", 8),
       ("a bcdefgh", 8), ("one two. - three", 10), ("....", 2), ("Ends with a dash -", 17),
       ("", 80),
       # At a " - " near the end before a space; never a "(" left open.
       ("Author Name - Title - Series that is long", 30),
       ("Author - Title - Series that is long", 30),
       ("A long name with words (and an aside that runs on", 40),
       ("(An aside that opens the name and runs on and on", 30),
       # A short closing tag stays; a long one, or one with no room, does not.
       ("J.K. Rowling - Harry Potter and the Philosopher's Stone - Harry Potter (Full Cast)", 80),
       ("Name " * 20 + "(A tag far too long to keep)", 80),
       ("abc def ghi (Full Cast)", 12),
       ("one two three four (tag)", 20),
       ("one two three (tag)\n", 12),
       ("x" * 90 + " (Full Cast)", 80),
       # Bytes, not characters; never inside a character or before its mark.
       ("ノルウェイの森 " * 20, 80), ("aकि", 4), ("aकिb", 7), ("😀" * 30, 10),
       ("日本語 (Full Cast)", 20)]


def served(parts, extra=(), inos=None):
    """A book as the server lists it in full (GET /api/items/:id?expanded=1):
    `parts` its audio files, [(path in the book's folder, bytes)], each with
    an inode and a time; `extra` its other files. And what each audio file
    downloads as, by inode."""
    afs, lfs, files = [], [], {}
    for i, (rel, body) in enumerate(parts):
        ino = inos[i] if inos else str(101 + i)
        meta = {"filename": rel.rsplit("/", 1)[-1], "relPath": rel, "path": f"/books/b/{rel}",
                "size": len(body), "mtimeMs": 1700000000000 + i}
        afs.append({"ino": ino, "index": i + 1, "metadata": meta})
        lfs.append({"ino": ino, "fileType": "audio", "metadata": dict(meta)})
        files[ino] = B64(body)
    for i, (rel, body) in enumerate(extra):
        lfs.append({"ino": str(901 + i), "fileType": "image",
                    "metadata": {"filename": rel, "relPath": rel, "path": f"/books/b/{rel}",
                                 "size": len(body), "mtimeMs": 1700000000000}})
    return {"item": {"media": {"audioFiles": afs}, "libraryFiles": lfs}, "files": files}


def recorded(srv, names, size=None):
    """The record a copy file by file makes of `srv`'s files under `names`."""
    out = []
    for af, n in zip(srv["item"]["media"]["audioFiles"], names):
        m = af["metadata"]
        out.append({"name": n, "ino": af["ino"], "srcSize": m["size"], "srcMtime": m["mtimeMs"],
                    "tags": None, "size": m["size"] if size is None else size})
    return out


# Content-Disposition values, as RFC 6266 allows them. Audiobookshelf sends
# the first form: an ASCII fallback, then the real name percent-encoded.
DISPOSITIONS = [
    "attachment; filename=\"Caf?.m4b\"; filename*=UTF-8''Caf%C3%A9.m4b",
    "attachment; filename*=UTF-8''Caf%C3%A9.m4b; filename=\"Caf?.m4b\"",
    "attachment; filename*=UTF-8''Caf%C3%A9.mp3",
    "attachment; filename*=utf-8'en'%E2%98%95%20Tea.mp3",
    "attachment; filename*=ISO-8859-1''caf%E9.mp3",
    "attachment; filename*=UTF-8''%FF.mp3",
    "attachment; filename*=UTF-8''bad%ZZ.mp3",
    'attachment; filename="Redwall.m4b"',
    "attachment; filename=Redwall.m4b",
    'attachment; filename="a \\"b\\" c.mp3"',
    'attachment; filename="x;y.mp3"',
    'attachment; FILENAME="Up.mp3"',
    'attachment; filename = "spaced.mp3"',
    'attachment; filename=""',
    'inline; filename="inline.mp3"',
    "attachment",
    "",
    'filename="no type.mp3"',
]


def pull_cases():
    hobbit = {"id": "bk_h", "title": "The Hobbit", "author": "J.R.R. Tolkien", "series": ""}
    redwall = {"id": "bk_r", "title": "Redwall", "author": "Brian Jacques", "series": "Redwall"}
    odd = {"id": "bk_o", "title": 'Who? Me: "Yes" <No>', "author": "Pema Chödrön", "series": ""}
    long_book = {"id": "bk_long", "author": "Someone With A Very Long Name Indeed",
                 "title": "A Title That Goes On And On Well Past What Any Player Shows", "series": ""}
    one = audio(300)
    disc = [("The Hobbit/Disc 1/01 - Chapter One.m4b", audio(120, 2)),
            ("The Hobbit/Disc 1/02 - Chapter Two.M4B", audio(130, 3)),
            ("The Hobbit/Disc 2/10 - Chapter Ten.m4b", audio(140, 4)),
            ("The Hobbit/Disc 2/9 - Chapter Nine.m4b", audio(150, 5)),
            ("The Hobbit/cover.jpg", b"jpeg"),
            ("The Hobbit/", b"")]
    single = lambda body, name, ctype="audio/mp4": {   # noqa: E731
        "contentType": ctype, "disposition": f'attachment; filename="{name}"', "body": B64(body)}
    dale = {"id": "hp_dale", "title": "Philosopher's Stone", "author": "J.K. Rowling",
            "series": "Harry Potter", "narrator": "Jim Dale"}
    cast = {**dale, "id": "hp_cast", "narrator": "Full Cast"}
    nobody = {**dale, "id": "hp_other", "narrator": ""}
    stone = "AUDIOBOOKS/J.K. Rowling - Philosopher's Stone"
    war = {"id": "bk_wp", "title": "Война и мир", "author": "Лев Толстой", "series": ""}
    # The audio files' paths in the book's own folder, as the server lists them.
    parts = [(rel.split("/", 1)[1], body) for rel, body in disc[:4]]
    cover = ("cover.jpg", b"jpeg")
    war_one = served([("war.m4b", audio(300))])
    war_parts = [("Война 1.m4b", audio(120, 2)), ("Война 2.m4b", audio(130, 3))]
    war_names = ["001 - Война 1.m4a", "002 - Война 2.m4a"]
    return [
        # A books folder in another script was AUDIOBOOKS to earlier
        # versions: the books there are found, and new ones join them.
        {"name": "into the books folder an earlier version named", "items": [war],
         "opts": {"subdir": "Аудиокниги"},
         "tree": {"AUDIOBOOKS/old.m4a": B64(audio(9))},
         "downloads": {"bk_wp": single(audio(300), "war.m4b")}},
        # Copied before, its record composed and its name listed decomposed
        # (NFD), as macOS lists a FAT card: it is there, not copied again.
        {"name": "a copy listed decomposed (NFD) is the one there", "items": [war], "opts": {},
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(300)),
                  **index_tree({"Лев Толстой - Война и мир.m4a": {
                      "itemId": "bk_wp", "title": "Война и мир", "author": "Лев Толстой",
                      "kind": "file", "subdir": "AUDIOBOOKS",
                      "files": [{"name": "Лев Толстой - Война и мир.m4a", "size": 300}]}})},
         "downloads": {"bk_wp": single(audio(300), "war.m4b")}},
        # Another edition holds the name, listed decomposed: this one is
        # told apart from it, not put over it.
        {"name": "another edition listed decomposed (NFD) keeps its name",
         "items": [{**war, "narrator": "Reader"}], "opts": {},
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(9)),
                  **index_tree({"Лев Толстой - Война и мир.m4a": {
                      "itemId": "bk_other", "title": "Война и мир", "author": "Лев Толстой",
                      "kind": "file", "subdir": "AUDIOBOOKS",
                      "files": [{"name": "Лев Толстой - Война и мир.m4a", "size": 9}]}})},
         "downloads": {"bk_wp": single(audio(300), "war.m4b")}},
        # The same three, copied file by file.
        {"name": "file by file, a copy listed decomposed (NFD) is the one there",
         "items": [war], "opts": {},
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(300)),
                  **index_tree({"Лев Толстой - Война и мир.m4a": {
                      "itemId": "bk_wp", "title": "Война и мир", "author": "Лев Толстой",
                      "kind": "file", "subdir": "AUDIOBOOKS",
                      "files": recorded(war_one, ["Лев Толстой - Война и мир.m4a"])}})},
         "served": {"bk_wp": war_one}},
        {"name": "file by file, a folder listed decomposed (NFD) is the one there",
         "items": [war], "opts": {},
         "tree": {**{NFD(f"AUDIOBOOKS/Лев Толстой - Война и мир/{n}"): B64(b)
                     for n, (_, b) in zip(war_names, war_parts)},
                  **index_tree({"Лев Толстой - Война и мир": {
                      "itemId": "bk_wp", "title": "Война и мир", "author": "Лев Толстой",
                      "kind": "dir", "subdir": "AUDIOBOOKS",
                      "files": recorded(served(war_parts), war_names)}})},
         "served": {"bk_wp": served(war_parts)}},
        # A FAT or exFAT card, or a Mac's disk, opens a name by any case of
        # it: a part recorded as "Old A" and listed as "old a" is that part,
        # not copied again. The tree holds only the listed spelling, so the
        # outcome is the same on a disk that tells case apart.
        {"name": "file by file, parts listed in another case are the ones there",
         "items": [hobbit], "opts": {},
         "tree": {**{f"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/{n}": B64(b)
                     for n, (_, b) in zip(["old a.m4a", "old b.m4a"], parts[:2])},
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "title": "The Hobbit", "author": "J.R.R. Tolkien",
                      "kind": "dir", "subdir": "AUDIOBOOKS",
                      "files": recorded(served(parts[:2]), ["Old A.m4a", "Old B.m4a"])}})},
         "served": {"bk_h": served(parts[:2])}},
        # The same with the names this tool gives the parts now.
        {"name": "file by file, parts named as now listed in another case are the ones there",
         "items": [hobbit], "opts": {},
         "tree": {**{f"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/{n}": B64(b)
                     for n, (_, b) in zip(["001 - 01 - chapter one.m4a", "002 - 02 - chapter two.m4a"],
                                          parts[:2])},
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "title": "The Hobbit", "author": "J.R.R. Tolkien",
                      "kind": "dir", "subdir": "AUDIOBOOKS",
                      "files": recorded(served(parts[:2]), ["001 - 01 - Chapter One.m4a",
                                                            "002 - 02 - Chapter Two.m4a"])}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "file by file, another edition listed decomposed (NFD) keeps its name",
         "items": [{**war, "narrator": "Reader"}], "opts": {},
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(9)),
                  **index_tree({"Лев Толстой - Война и мир.m4a": {
                      "itemId": "bk_other", "title": "Война и мир", "author": "Лев Толстой",
                      "kind": "file", "subdir": "AUDIOBOOKS",
                      "files": [{"name": "Лев Толстой - Война и мир.m4a", "size": 9}]}})},
         "served": {"bk_wp": war_one}},
        {"name": "two editions of one book: neither replaces the other",
         "items": [dale, cast], "opts": {},
         "downloads": {"hp_dale": single(audio(300), "Stone.m4b"),
                       "hp_cast": single(audio(400, 7), "Stone.m4b")}},
        {"name": "two editions, the second a folder of parts", "items": [dale, cast], "opts": {},
         "downloads": {"hp_dale": single(audio(300), "Stone.m4b")},
         "served": {"hp_cast": served(parts[:2])}},
        {"name": "two editions with no narrator to tell them apart",
         "items": [dale, nobody, {**nobody, "id": "hp_third"}], "opts": {},
         "downloads": {"hp_dale": single(audio(300), "Stone.m4b"),
                       "hp_other": single(audio(310), "Stone.m4b"),
                       "hp_third": single(audio(320), "Stone.m4b")}},
        {"name": "the other edition was copied before", "items": [cast], "opts": {},
         "tree": {stone + ".m4a": B64(audio(300)),
                  **index_tree({"J.K. Rowling - Philosopher's Stone.m4a": {
                      "itemId": "hp_dale", "kind": "file", "title": "Philosopher's Stone",
                      "author": "J.K. Rowling"}})},
         "downloads": {"hp_cast": single(audio(400, 7), "Stone.m4b")}},
        {"name": "a record of a book since deleted holds nothing", "items": [cast], "opts": {},
         "tree": index_tree({"J.K. Rowling - Philosopher's Stone.m4a": {
             "itemId": "hp_dale", "kind": "file", "title": "Philosopher's Stone",
             "author": "J.K. Rowling"}}),
         "downloads": {"hp_cast": single(audio(400, 7), "Stone.m4b")}},
        {"name": "single m4b renamed", "items": [redwall], "opts": {},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "single m4b kept", "items": [redwall], "opts": {"renameM4b": False},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "utf-8 disposition, mp3", "items": [odd], "opts": {},
         "downloads": {"bk_o": {"contentType": "audio/mpeg",
                                "disposition": "attachment; filename*=UTF-8''Caf%C3%A9.mp3",
                                "body": B64(one)}}},
        # One file that is not audio by its name is not a book; nor is one
        # with no name. Neither is put on the player.
        {"name": "no disposition at all", "items": [redwall], "opts": {},
         "downloads": {"bk_r": {"contentType": "audio/mp4", "disposition": None,
                                "body": B64(one)}}},
        {"name": "a single file that is not audio", "items": [redwall], "opts": {},
         "downloads": {"bk_r": single(b"<html>sign in</html>", "login.html")}},
        {"name": "template and subdir", "items": [redwall],
         "opts": {"folderTemplate": "{series}/{title} by {author}", "subdir": "../Music//Books"},
         "downloads": {"bk_r": single(one, "Redwall.M4B")}},
        {"name": "a book in parts across discs, with a cover", "items": [hobbit], "opts": {},
         "served": {"bk_h": served(parts, [cover])}},
        {"name": "a book in parts, not renamed", "items": [hobbit], "opts": {"renameM4b": False},
         "served": {"bk_h": served(parts)}},
        {"name": "file names with accents and marks", "items": [odd], "opts": {},
         "served": {"bk_o": served([("Café š.mp3", audio(90)), ("Crème/brûlée ☕.m4b", audio(80)),
                                    ("a/b/Dup?.mp3", audio(70))])}},
        # The server lists no audio files for the book: the whole-book
        # download, which is one file that is not audio.
        {"name": "the server lists no audio files", "items": [hobbit], "opts": {},
         "served": {"bk_h": served([], [cover])},
         "downloads": {"bk_h": single(b"%PDF-1.4", "The Hobbit.pdf", "application/pdf")}},
        {"name": "the server lists no audio files, and the download is one", "items": [hobbit],
         "opts": {}, "served": {"bk_h": served([], [cover])},
         "downloads": {"bk_h": single(one, "The Hobbit.m4b")}},
        {"name": "pulled twice: the index skips the second", "items": [redwall, redwall],
         "opts": {}, "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "same name and size already there", "items": [redwall], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(300, 9))},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "same name, different size, replaced", "items": [redwall], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(b"short")},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "long names are cut to fit", "items": [long_book], "opts": {},
         "served": {"bk_long": served([("Part " * 30 + "1.m4b", audio(40)),
                                       ("Part " * 30 + "2.m4b", audio(41))])}},
        {"name": "copied again in fewer parts: the old ones go, others' files stay",
         "items": [hobbit], "opts": {"force": True},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - Chapter One.m4a": B64(b"old 1"),
                  "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/002 - 02 - Chapter Two.m4a": B64(b"old 2"),
                  "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/003 - Chapter Three.m4a": B64(b"old 3"),
                  "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/cover.jpg": B64(b"jpeg"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "title": "The Hobbit",
                      "author": "J.R.R. Tolkien", "files": [
                          {"name": "001 - 01 - Chapter One.m4a", "size": 5},
                          {"name": "002 - 02 - Chapter Two.m4a", "size": 5},
                          {"name": "003 - Chapter Three.m4a", "size": 5},
                          {"name": "../J.R.R. Tolkien - Elsewhere.m4a", "size": 5}]}}),
                  "AUDIOBOOKS/J.R.R. Tolkien - Elsewhere.m4a": B64(b"not this")},
         "served": {"bk_h": served(parts[:2])}},
        # The player is FAT or exFAT, where a name differing only in case
        # opens the file written now: a recorded name like that is not a
        # leftover to delete. The tree holds no file under the recorded
        # name, so the outcome is the same whether the disk running this
        # tells case apart or not (Linux does; Windows and macOS runners do
        # not). With one there, the written file would keep the old name on
        # those and sit beside it here. On a case-blind disk, deleting the
        # recorded name would delete the new copy, so the case still bites
        # there; test_absh_cases runs it on a case-blind disk, and
        # test_transfer covers the case-blind rule on Linux with a hard link.
        {"name": "copied again: a recorded name differing only in case is kept",
         "items": [hobbit], "opts": {"force": True},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/003 - Chapter Three.m4a": B64(b"old 3"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "title": "The Hobbit",
                      "author": "J.R.R. Tolkien", "files": [
                          {"name": "001 - 01 - CHAPTER ONE.m4a", "size": 5},
                          {"name": "002 - 02 - Chapter Two.m4a", "size": 5},
                          {"name": "003 - Chapter Three.m4a", "size": 5}]}})},
         "served": {"bk_h": served(parts[:2])}},
        # Changed on the server since it was copied ("Update on player"):
        # fetched again even without force, and only what differs written.
        {"name": "changed on the server: copied again over it",
         "items": [{**redwall, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(300, 9)),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "title": "Redwall", "author": "Brian Jacques",
                      "itemUpdatedAt": 100,
                      "files": [{"name": "Brian Jacques - Redwall.m4a", "size": len(audio(300, 9))}]}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "changed on the server, the same bytes: only the record moves",
         "items": [{**redwall, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(one),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "title": "Redwall", "author": "Brian Jacques",
                      "itemUpdatedAt": 100, "files": [{"name": "Brian Jacques - Redwall.m4a",
                                                       "size": len(one)}]}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        # Two books folders on one player, a book of one name in each: the
        # copy to the second gets its own record, keyed with its folder, and
        # the first folder's record, keyed by name alone as before keys held
        # the folder, is moved under its folder, not written over.
        {"name": "into a second books folder: the first folder's record is kept",
         "items": [{**redwall, "updatedAt": 100}], "opts": {"subdir": "Kids"},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(300, 9)),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "itemUpdatedAt": 100,
                      "subdir": "AUDIOBOOKS"}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "not changed since it was copied: skipped",
         "items": [{**redwall, "updatedAt": 100}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(300, 9)),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "itemUpdatedAt": 100}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "changed on the server, one file in its own folder renamed on the player",
         "items": [{**redwall, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall/Redwall, short.m4a": B64(audio(300, 9)),
                  "AUDIOBOOKS/Brian Jacques - Redwall/Redwall.jpg": B64(b"jpeg"),
                  **index_tree({"Brian Jacques - Redwall": {
                      "itemId": "bk_r", "kind": "dir", "title": "Redwall", "author": "Brian Jacques",
                      "itemUpdatedAt": 100, "files": [{"name": "Redwall, short.m4a", "size": 5}]}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "changed on the server, one file in its own folder, with its cover",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/Hobbit.m4a": B64(b"old"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "itemUpdatedAt": 100,
                      "files": [{"name": "Hobbit.m4a", "size": 3}]}})},
         "served": {"bk_h": served(parts[:1], [cover])}},
        {"name": "changed on the server, one file there, with its cover",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Hobbit.m4a": B64(b"old"),
                  **index_tree({"Hobbit.m4a": {"itemId": "bk_h", "kind": "file", "itemUpdatedAt": 100}})},
         "served": {"bk_h": served(parts[:1], [cover])}},
        {"name": "changed on the server, one file there, in parts now: says so",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Hobbit.m4a": B64(b"old"),
                  **index_tree({"Hobbit.m4a": {"itemId": "bk_h", "kind": "file", "itemUpdatedAt": 100}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "changed on the server, parts renamed on the player keep their names",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Hobbit/One.m4a": B64(b"old 1"),
                  "AUDIOBOOKS/Hobbit/Two.m4a": B64(audio(130, 3)),
                  **index_tree({"Hobbit": {"itemId": "bk_h", "kind": "dir", "itemUpdatedAt": 100,
                                           "files": [{"name": "One.m4a"}, {"name": "Two.m4a"}]}})},
         "served": {"bk_h": served(parts[:2])}},
        # The index is the player's own file: a key that leads out of the
        # books folder is no place of the book's, to write over or delete in.
        {"name": "an index key leading out of the books folder is not the book",
         "items": [{**redwall, "updatedAt": 200}], "opts": {},
         "tree": {"Redwall.m4a": B64(b"not a book"),
                  **index_tree({"../Redwall.m4a": {"itemId": "bk_r", "kind": "file",
                                                   "itemUpdatedAt": 100}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        # Copied file by file over the API, the record names each file's
        # inode. Paired by place, chapter one would be written under chapter
        # two's name; by inode, each goes back to its own.
        {"name": "changed on the server, parts recorded by inode keep their own names",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Hobbit/001 - 02 - Chapter Two.m4a": B64(b"old 2"),
                  "AUDIOBOOKS/Hobbit/002 - 01 - Chapter One.m4a": B64(b"old 1"),
                  **index_tree({"Hobbit": {"itemId": "bk_h", "kind": "dir", "itemUpdatedAt": 100,
                                           "files": [{"name": "001 - 02 - Chapter Two.m4a", "ino": "2"},
                                                     {"name": "002 - 01 - Chapter One.m4a", "ino": "1"}]}})},
         "served": {"bk_h": served(parts[:2], inos=["1", "2"])}},
        {"name": "changed on the server, a record whose files are not a list",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Hobbit/001 - 01 - Chapter One.m4a": B64(b"old 1"),
                  **index_tree({"Hobbit": {"itemId": "bk_h", "kind": "dir", "itemUpdatedAt": 100,
                                           "files": "001 - 01 - Chapter One.m4a"}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "no books folder set copies to the default one, and records it",
         "items": [hobbit], "opts": {"subdir": None},
         "downloads": {"bk_h": single(one, "Hobbit.m4b")}},
        # The index is keyed by name alone. A record of another books folder
        # is of the book there: this folder's same-named file is not it, nor
        # does it hold the name for that item.
        {"name": "another folder's record of this book is not this copy",
         "items": [{**redwall, "updatedAt": 100}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(b"copied by hand"),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "itemUpdatedAt": 100,
                      "subdir": "Old Books"}})},
         "downloads": {"bk_r": single(one, "Redwall.m4b")}},
        {"name": "another folder's record does not take the name here",
         "items": [hobbit], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit.m4a": B64(b"copied by hand"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit.m4a": {
                      "itemId": "bk_other", "kind": "file", "subdir": "Old Books"}})},
         "downloads": {"bk_h": single(one, "Hobbit.m4b")}},
        {"name": "into a folder that has some parts", "items": [hobbit], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - Chapter One.m4a":
                  B64(b"partial")},
         "served": {"bk_h": served(parts[:2])}},
        # File by file: each file's inode, size and time on the server are
        # recorded, and a file whose three have not changed is not fetched.
        {"name": "one file, file by file", "items": [redwall], "opts": {},
         "served": {"bk_r": served([("Redwall.m4b", one)])}},
        {"name": "not changed on the server: nothing fetched",
         "items": [{**hobbit, "updatedAt": 100}], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - Chapter One.m4a": B64(parts[0][1]),
                  "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/002 - 02 - Chapter Two.m4a": B64(parts[1][1]),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "title": "The Hobbit", "author": "J.R.R. Tolkien",
                      "series": "", "itemUpdatedAt": 100,
                      "files": recorded(served(parts[:2]), ["001 - 01 - Chapter One.m4a",
                                                            "002 - 02 - Chapter Two.m4a"])}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "one file changed on the server: only it is fetched",
         "items": [{**hobbit, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - Chapter One.m4a": B64(parts[0][1]),
                  "AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/002 - 02 - Chapter Two.m4a": B64(b"older"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "title": "The Hobbit", "author": "J.R.R. Tolkien",
                      "itemUpdatedAt": 100,
                      "files": recorded(served(parts[:2]), ["001 - 01 - Chapter One.m4a",
                                                            "002 - 02 - Chapter Two.m4a"])[:1]
                      + [{"name": "002 - 02 - Chapter Two.m4a", "ino": "102", "srcSize": 5,
                          "srcMtime": 1, "tags": None, "size": 5}]}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "a file cut short on the player is fetched again",
         "items": [{**hobbit, "updatedAt": 100}], "opts": {},
         "tree": {"AUDIOBOOKS/J.R.R. Tolkien - The Hobbit/001 - 01 - Chapter One.m4a": B64(b"cut"),
                  **index_tree({"J.R.R. Tolkien - The Hobbit": {
                      "itemId": "bk_h", "kind": "dir", "title": "The Hobbit", "author": "J.R.R. Tolkien",
                      "itemUpdatedAt": 100,
                      "files": recorded(served(parts[:1] + parts[1:2]), ["001 - 01 - Chapter One.m4a",
                                                                         "002 - 02 - Chapter Two.m4a"])}})},
         "served": {"bk_h": served(parts[:2])}},
        {"name": "forced: every file fetched again",
         "items": [{**redwall, "updatedAt": 100}], "opts": {"force": True},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(one),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "bk_r", "kind": "file", "title": "Redwall", "author": "Brian Jacques",
                      "series": "Redwall", "itemUpdatedAt": 100,
                      "files": recorded(served([("Redwall.m4b", one)]),
                                        ["Brian Jacques - Redwall.m4a"])}})},
         "served": {"bk_r": served([("Redwall.m4b", one)])}},
        {"name": "a file the server lists but cannot find", "items": [hobbit], "opts": {},
         "served": {"bk_h": {**served(parts[:2]),
                             "files": {"101": served(parts[:2])["files"]["101"]}}}},
        # The name in the download's Content-Disposition: filename* wins.
        {"name": "the whole-book download names itself both ways",
         "items": [{**redwall, "updatedAt": 200}], "opts": {},
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall/cover.jpg": B64(b"jpeg"),
                  **index_tree({"Brian Jacques - Redwall": {
                      "itemId": "bk_r", "kind": "dir", "itemUpdatedAt": 100, "files": []}})},
         "downloads": {"bk_r": {"contentType": "audio/mp4", "body": B64(one),
                                "disposition": DISPOSITIONS[0]}}},
    ]


def run_pull(case):
    base = Path(tempfile.mkdtemp())
    try:
        build_tree(base, case.get("tree") or {})
        opts = {"devicePath": str(base), "subdir": "AUDIOBOOKS", "renameM4b": True,
                "folderTemplate": "{author} - {title}", **case["opts"]}
        events = []
        rep = sync.pull(FakeClient(case.get("downloads"), case.get("served")), case["items"], opts,
                        events.append)
        return {"report": report_view(rep), "tree": read_tree(base),
                "index": read_index(base), "events": events}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def push_cases():
    sil = mp4({b"\xa9nam": "The Silmarillion", b"aART": "J.R.R. Tolkien"})
    return [
        {"name": "tagged m4a, rename undone", "push": ["scruffy_rip.m4a"],
         "tree": {"AUDIOBOOKS/scruffy_rip.m4a": B64(sil)}},
        {"name": "uppercase extension", "push": ["LOUD.M4A"],
         "tree": {"AUDIOBOOKS/LOUD.M4A": B64(sil)}},
        {"name": "untagged mp3, titled from its name", "push": [],
         "tree": {"AUDIOBOOKS/Some Book.mp3": B64(b"no tags")}},
        {"name": "folder of parts, album is the title", "push": ["Big Book"],
         "tree": {"AUDIOBOOKS/Big Book/02.m4a": B64(mp4({b"\xa9nam": "Part 2",
                                                          b"\xa9alb": "Big", b"aART": "Au"})),
                  "AUDIOBOOKS/Big Book/01.m4a": B64(mp4({b"\xa9nam": "Part 1",
                                                          b"\xa9alb": "Big", b"aART": "Au"})),
                  "AUDIOBOOKS/Big Book/cover.jpg": B64(b"x"),
                  "AUDIOBOOKS/Big Book/._01.m4a": B64(b"AppleDouble"),
                  "AUDIOBOOKS/Big Book/.absh-part-1/01.m4a": B64(b"half"),
                  "AUDIOBOOKS/Big Book/sub/03.mp3": B64(b"tagless")}},
        {"name": "a book this tool put there keeps its index record", "push": ["Holes.m4a"],
         "tree": {"AUDIOBOOKS/Holes.m4a": B64(audio(50)),
                  **index_tree({"Holes.m4a": {"itemId": "li_x", "title": "Holes",
                                              "author": "Louis Sachar", "series": "Camp"}})}},
    ]


def run_push(case):
    base = Path(tempfile.mkdtemp())
    try:
        build_tree(base, case["tree"])
        opts = {"devicePath": str(base), "subdir": "AUDIOBOOKS", "renameM4b": True,
                "restoreM4b": True, "folderTemplate": "{author} - {title}",
                "libraryId": "lib1", "folderId": "fol1"}
        entries = device_mod.scan(str(base), "AUDIOBOOKS")
        want = set(case["push"])
        chosen = [e for e in entries if not want or e["name"] in want]
        client = FakeClient()
        events = []
        rep = sync.push(client, chosen, opts, events.append)
        return {"report": report_view(rep), "uploads": client.uploads, "events": events}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def remove_cases():
    tree = {"AUDIOBOOKS/A - One.m4a": B64(audio(10)),
            "AUDIOBOOKS/B - Two/001.m4a": B64(audio(20)),
            "AUDIOBOOKS/B - Two/sub/002.m4a": B64(audio(30)),
            "AUDIOBOOKS/B - Two/.hidden": B64(audio(5)),
            "AUDIOBOOKS/keep.mp3": B64(audio(7)),
            "outside.mp3": B64(audio(3)),
            **index_tree({"A - One.m4a": {"itemId": "i1"}, "B - Two": {"itemId": "i2"},
                          "keep.mp3": {"itemId": "i3"}})}
    return [
        {"name": "a file and a folder", "names": ["A - One.m4a", "B - Two"], "tree": tree},
        {"name": "nothing that is not a single entry",
         "names": ["..", ".", "", "a/b", "/outside.mp3", "../outside.mp3", "B - Two/001.m4a",
                   "missing.m4a", "keep.mp3"], "tree": tree},
        {"name": "no books folder at all", "names": ["anything"],
         "tree": {"other/x.mp3": B64(b"x")}},
        # Only this folder's record goes: a book of the same name in another
        # folder is still there. The other folder's record keyed by name
        # alone is moved under its folder as the index is written.
        {"name": "another folder's record of the same name is kept",
         "names": ["A - One.m4a"],
         "tree": {"AUDIOBOOKS/A - One.m4a": B64(audio(10)),
                  "Kids/A - One.m4a": B64(audio(10)),
                  "Old/A - One.m4a": B64(audio(10)),
                  **index_tree({"AUDIOBOOKS/A - One.m4a": {"itemId": "i1", "subdir": "AUDIOBOOKS"},
                                "Kids/A - One.m4a": {"itemId": "i2", "subdir": "Kids"},
                                "A - One.m4a": {"itemId": "i3", "subdir": "Old"}})}},
        # Named as the player lists it, decomposed; its record is composed.
        {"name": "a name listed decomposed (NFD)",
         "names": [NFD("Лев Толстой - Война и мир.m4a")],
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(10)),
                  **index_tree({"Лев Толстой - Война и мир.m4a": {"itemId": "i1"}})}},
    ]


def run_remove(case):
    base = Path(tempfile.mkdtemp())
    try:
        build_tree(base, case["tree"])
        opts = {"devicePath": str(base), "subdir": "AUDIOBOOKS"}
        events = []
        rep = sync.remove(case["names"], opts, events.append)
        return {"report": report_view(rep), "tree": read_tree(base),
                "index": read_index(base), "events": events}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def naming_vectors():
    p = lambda s: naming.Path(s)   # noqa: E731
    return {
        "clean": [{"in": s, "out": naming.clean(s)} for s in CLEAN],
        "targetName": [{"book": b, "template": t, "out": naming.target_name(b, t)}
                       for b, t in BOOKS],
        "safeSubdir": [{"in": s, "out": list(naming.safe_subdir(s).parts)} for s in SUBDIRS],
        "legacySubdir": [{"in": s, "out": list(naming.legacy_subdir(s).parts)} for s in SUBDIRS],
        "path": [{"in": s, "name": p(s).name, "stem": p(s).stem, "suffix": p(s).suffix}
                 for s in PATHS],
        "outExt": [{"in": s, "rename": r, "out": naming.out_ext(s, r)} for s, r in EXTS],
        "sourceExt": [{"in": s, "out": naming.source_ext(s)}
                      for s in ("X.m4a", "X.M4A", "X.mp3", "X.m4b", "noext", "a/b.M4a")],
        "normKey": [{"title": t, "author": a, "out": key and list(key)}
                    for t, a, key in ((t, a, naming.norm_key(t, a)) for t, a in KEYS)],
        "normalizeItem": [{"in": it, "out": normalize_item(it)} for it in ITEMS],
        "freeName": [{"name": n, "item": i, "taken": t, "out": naming.free_name(n, i, t)}
                     for n, i, t in FREE],
        "fit": [{"in": s, "n": n, "out": naming.fit(s, n)} for s, n in FIT],
        "downloadName": [{"in": s, "out": sync._download_name(s)} for s in DISPOSITIONS],
        "pull": [{**c, "expect": run_pull(c)} for c in pull_cases()],
        "push": [{**c, "expect": run_push(c)} for c in push_cases()],
        "remove": [{**c, "expect": run_remove(c)} for c in remove_cases()],
    }


# ------------------------------------------------------------ device.json
SERVER = [
    {"id": "li_r", "title": "Redwall", "author": "Brian Jacques", "series": "Redwall",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_h", "title": "Holes", "author": "Louis Sachar", "series": "",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_t", "title": "The Hobbit", "author": "J.R.R. Tolkien", "series": "",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_m", "title": "Mossflower", "author": "Brian Jacques", "series": "Redwall",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_w", "title": "A Wrinkle in Time", "author": "Madeleine L'Engle", "series": "",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_d1", "title": "Duplicate", "author": "Twin", "series": "",
     "relPath": "", "numTracks": 1, "size": 1},
    {"id": "li_d2", "title": "Duplicate", "author": "Twin", "series": "",
     "relPath": "", "numTracks": 1, "size": 1},
]


def device_cases():
    m = lambda **kw: B64(mp4({k: v for k, v in kw.items()}))   # noqa: E731
    mixed = {
        # Put there by this tool: the index says exactly what it is.
        "AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(64)),
        # Side-loaded with a scruffy name; its tags say Holes.
        "AUDIOBOOKS/Holes_rip.m4a": B64(mp4({b"\xa9nam": "Holes", b"aART": "Louis Sachar"})),
        # Unknown to the server.
        "AUDIOBOOKS/Scruffy_rip.m4a": B64(mp4({b"\xa9nam": "The Silmarillion",
                                               b"\xa9ART": "J.R.R. Tolkien"})),
        # Right name, no tags.
        "AUDIOBOOKS/Brian Jacques - Mossflower.mp3": B64(b"no tags at all"),
        # Tags that only match loosely: articles and initials.
        "AUDIOBOOKS/Wrinkle.mp3": B64(id3([(b"TIT2", latin1("Wrinkle in Time, A")),
                                           (b"TPE2", latin1("Madeleine LEngle"))])),
        # A folder of parts: the album is the book.
        "AUDIOBOOKS/Hobbit parts/Disc 1/01.m4a": B64(mp4({b"\xa9nam": "Chapter 1",
                                                          b"\xa9alb": "Hobbit, The",
                                                          b"aART": "JRR Tolkien"})),
        "AUDIOBOOKS/Hobbit parts/Disc 1.m4a": B64(mp4({b"\xa9nam": "Sorts after the folder"})),
        "AUDIOBOOKS/Hobbit parts/Disc 10/01.m4a": B64(audio(11)),
        "AUDIOBOOKS/Hobbit parts/Disc 2/01.m4a": B64(audio(12)),
        "AUDIOBOOKS/Hobbit parts/._01.m4a": B64(audio(4)),
        # Hidden inside a book: not one of its tracks, at any depth.
        "AUDIOBOOKS/Hobbit parts/.absh-part-x/00.m4a": B64(audio(3)),
        "AUDIOBOOKS/Hobbit parts/Disc 2/._01.m4a": B64(audio(2)),
        "AUDIOBOOKS/Hobbit parts/Cover.JPG": B64(audio(9)),
        # Clutter the shelf ignores.
        "AUDIOBOOKS/Player.db": B64(b"db"),
        "AUDIOBOOKS/Cover.jpg": B64(b"jpg"),
        "AUDIOBOOKS/.Trashes/x.mp3": B64(b"t"),
        "AUDIOBOOKS/.Hidden.mp3": B64(b"h"),
        "AUDIOBOOKS/Empty folder": None,
        "AUDIOBOOKS/Only a cover/cover.jpg": B64(b"c"),
        # A folder whose name has a dot, recorded in the index without a title.
        "AUDIOBOOKS/Vol.2 of Something": None,
        "AUDIOBOOKS/Vol.2 of Something/a.OPUS": B64(audio(20)),
        "AUDIOBOOKS/Twin - Duplicate.flac": B64(audio(13)),
        "AUDIOBOOKS/Untagged.WAV": B64(audio(14)),
        "elsewhere.mp3": B64(audio(15)),
        **index_tree({
            "Brian Jacques - Redwall.m4a": {"itemId": "li_r", "title": "Redwall",
                                            "author": "Brian Jacques", "series": "Redwall"},
            "Vol.2 of Something": {"itemId": "li_gone", "title": ""},
            "Deleted in Finder.m4a": {"itemId": "li_h", "title": "Holes"},
            "Empty record.m4a": {},
        }),
    }
    return [
        {"name": "the full mix", "subdir": "AUDIOBOOKS", "template": "{author} - {title}",
         "readTags": True, "tree": mixed},
        {"name": "the full mix without reading tags", "subdir": "AUDIOBOOKS",
         "template": "{author} - {title}", "readTags": False, "tree": mixed},
        {"name": "a different template", "subdir": "AUDIOBOOKS", "template": "{title}",
         "readTags": True,
         "tree": {"AUDIOBOOKS/Holes.m4b": B64(audio(5)),
                  "AUDIOBOOKS/Redwall": None, "AUDIOBOOKS/Redwall/1.mp3": B64(audio(6))}},
        {"name": "a nested books folder", "subdir": "Music\\Books/./", "template": None,
         "readTags": True,
         "tree": {"Music/Books/Louis Sachar - Holes.m4a": B64(audio(7)),
                  "Music/Other.m4a": B64(audio(8))}},
        {"name": "no books folder", "subdir": "AUDIOBOOKS", "template": None, "readTags": True,
         "tree": {"MUSIC/x.mp3": B64(audio(3))}},
        {"name": "an unreadable index", "subdir": "AUDIOBOOKS", "template": None,
         "readTags": True,
         "tree": {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": B64(audio(3)),
                  ".absh/index.json": B64(b"\xef\xbb\xbf{\"entries\": {}}")}},
        # The index is the whole player's. Only the folder looked at loses
        # the records of what it no longer has; a record from before records
        # held their folder belongs to it, and is marked so once found.
        {"name": "records of another books folder are kept", "subdir": "Audiobooks",
         "template": None, "readTags": False,
         "tree": {"Audiobooks/Here.m4a": B64(audio(3)),
                  "Audiobooks/Marked.m4a": B64(audio(4)),
                  "Old Books/Elsewhere.m4a": B64(audio(5)),
                  **index_tree({
                      "Here.m4a": {"itemId": "li_r", "title": "Here"},
                      "Marked.m4a": {"itemId": "li_m", "title": "Marked",
                                     "subdir": "AUDIOBOOKS"},
                      "Gone.m4a": {"itemId": "li_h", "title": "Gone"},
                      "Gone too.m4a": {"itemId": "li_t", "subdir": "audiobooks"},
                      "Elsewhere.m4a": {"itemId": "li_w", "subdir": "Old Books"},
                      "Elsewhere nested.m4a": {"itemId": "li_w", "subdir": "Music/Books"},
                      "Empty here.m4a": {},
                  })}},
        # No books folder set is the default one, as a copy with none set
        # goes there: only its records are judged, and it claims the old ones.
        {"name": "no books folder set is the default one", "subdir": None,
         "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Here.m4a": B64(audio(3)),
                  **index_tree({
                      "Here.m4a": {"itemId": "li_r", "title": "Here"},
                      "Gone.m4a": {"itemId": "li_h", "title": "Gone"},
                      "Elsewhere.m4a": {"itemId": "li_w", "subdir": "Old Books"},
                  })}},
        # Keyed by its folder and name, each books folder has its own record
        # of a name both hold. The folder in a key is matched as FAT matches
        # it ("audiobooks" is AUDIOBOOKS); a key whose folder leads out
        # ("../x") is no record.
        {"name": "two books folders each keep their record of one name",
         "subdir": "AUDIOBOOKS", "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Same.m4a": B64(audio(3)),
                  "Kids/Same.m4a": B64(audio(5)),
                  **index_tree({
                      "AUDIOBOOKS/Same.m4a": {"itemId": "li_a", "title": "Here",
                                              "subdir": "AUDIOBOOKS"},
                      "Kids/Same.m4a": {"itemId": "li_b", "title": "There", "subdir": "Kids"},
                      "Kids/Gone.m4a": {"itemId": "li_c", "subdir": "Kids"},
                      "audiobooks/Gone.m4a": {"itemId": "li_d", "subdir": "AUDIOBOOKS"},
                      "../Same.m4a": {"itemId": "li_e"},
                  })}},
        {"name": "the second books folder looked at reads its own record",
         "subdir": "Kids", "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Same.m4a": B64(audio(3)),
                  "Kids/Same.m4a": B64(audio(5)),
                  **index_tree({
                      "AUDIOBOOKS/Same.m4a": {"itemId": "li_a", "title": "Here",
                                              "subdir": "AUDIOBOOKS"},
                      "Kids/Same.m4a": {"itemId": "li_b", "title": "There", "subdir": "Kids"},
                  })}},
        # A record keyed by name alone, as all were before keys held the
        # folder, gives way to one keyed with it; written, it goes.
        {"name": "a record keyed with its folder wins over one keyed by name alone",
         "subdir": "AUDIOBOOKS", "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Same.m4a": B64(audio(3)),
                  **index_tree({
                      "Same.m4a": {"itemId": "li_old", "title": "Old shape",
                                   "subdir": "AUDIOBOOKS"},
                      "AUDIOBOOKS/Same.m4a": {"itemId": "li_new", "title": "New shape",
                                              "subdir": "AUDIOBOOKS"},
                      "AUDIOBOOKS/Gone.m4a": {"itemId": "li_g", "subdir": "AUDIOBOOKS"},
                  })}},
        # A record keyed by name alone says its folder inside: one under a
        # name this folder holds may be of a same-named book in another.
        {"name": "a same-named book in another folder is not that record's",
         "subdir": "AUDIOBOOKS", "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Elsewhere.m4a": B64(audio(3)),
                  "Old Books/Elsewhere.m4a": B64(audio(5)),
                  **index_tree({"Elsewhere.m4a": {"itemId": "li_w", "title": "Old one",
                                                  "subdir": "Old Books"}})}},
        # The index is the player's own file, so anything may be in it. A
        # record that is not one is no record; files that are not a list say
        # nothing about tags.
        {"name": "records that are not records", "subdir": "AUDIOBOOKS", "template": None,
         "readTags": False,
         "tree": {"AUDIOBOOKS/A string.m4a": B64(audio(3)),
                  "AUDIOBOOKS/A list.m4a": B64(audio(4)),
                  "AUDIOBOOKS/A null.m4a": B64(audio(5)),
                  "AUDIOBOOKS/Files a number.m4a": B64(audio(6)),
                  "AUDIOBOOKS/Files an object.m4a": B64(audio(7)),
                  "AUDIOBOOKS/Files a string.m4a": B64(audio(8)),
                  "AUDIOBOOKS/Files a list.m4a": B64(audio(9)),
                  **index_tree({
                      "A string.m4a": "li_s",
                      "A list.m4a": ["li_l"],
                      "A null.m4a": None,
                      "Files a number.m4a": {"itemId": "li_n", "title": "N", "files": 5},
                      "Files an object.m4a": {"itemId": "li_o", "title": "O",
                                              "files": {"name": "x", "tags": "t"}},
                      "Files a string.m4a": {"itemId": "li_t", "title": "T", "files": "abc"},
                      "Files a list.m4a": {"itemId": "li_f", "title": "F",
                                           "files": [7, {"name": "x", "tags": "t"}]},
                      "Gone string.m4a": "li_g",
                  })}},
        # The books folder as an earlier version named it, "Lydbøker" made
        # as "Lydbker": still the one used, with its records, while the one
        # named now is not there.
        {"name": "the books folder an earlier version named", "subdir": "Lydbøker",
         "template": None, "readTags": False,
         "tree": {"Lydbker/Brian Jacques - Redwall.m4a": B64(audio(64)),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "li_r", "title": "Redwall", "author": "Brian Jacques",
                      "kind": "file", "subdir": "Lydbker"}})}},
        # Both there: the one named now is used.
        {"name": "the books folder named now, beside an earlier one", "subdir": "Lydbøker",
         "template": None, "readTags": False,
         "tree": {"Lydbker/Brian Jacques - Redwall.m4a": B64(audio(64)),
                  "Lydbøker/Brian Jacques - Mossflower.m4a": B64(audio(65)),
                  **index_tree({"Brian Jacques - Redwall.m4a": {
                      "itemId": "li_r", "title": "Redwall", "author": "Brian Jacques",
                      "kind": "file", "subdir": "Lydbker"}})}},
        # macOS lists names decomposed (NFD) on a FAT or exFAT card, while
        # absh writes and indexes
        # them composed (NFC). Looked up as listed, every such book lost its
        # record on each look and was copied again; a side-loaded one missed
        # its server book by name. The names stay as listed, never renamed.
        {"name": "names listed decomposed (NFD), indexed composed", "subdir": "AUDIOBOOKS",
         "template": None, "readTags": False,
         "server": [{"id": "li_wp", "title": "Война и мир", "author": "Лев Толстой",
                     "series": "", "relPath": "", "numTracks": 1, "size": 1},
                    {"id": "li_ak", "title": "Анна Каренина", "author": "Лев Толстой",
                     "series": "", "relPath": "", "numTracks": 1, "size": 1},
                    {"id": "li_gv", "title": "ガリバー旅行記", "author": "スウィフト",
                     "series": "", "relPath": "", "numTracks": 2, "size": 1},
                    {"id": "li_hk", "title": "채식주의자", "author": "한강",
                     "series": "", "relPath": "", "numTracks": 1, "size": 1}],
         "tree": {NFD("AUDIOBOOKS/Лев Толстой - Война и мир.m4a"): B64(audio(5)),
                  NFD("AUDIOBOOKS/Лев Толстой - Анна Каренина.m4a"): B64(audio(6)),
                  NFD("AUDIOBOOKS/スウィフト - ガリバー旅行記/001 - 第一部.m4a"): B64(audio(7)),
                  NFD("AUDIOBOOKS/한강 - 채식주의자.m4a"): B64(audio(8)),
                  **index_tree({
                      "Лев Толстой - Война и мир.m4a": {"itemId": "li_wp", "title": "Война и мир",
                                                        "author": "Лев Толстой", "kind": "file",
                                                        "subdir": "AUDIOBOOKS"},
                      "スウィフト - ガリバー旅行記": {"itemId": "li_gv", "title": "ガリバー旅行記",
                                                 "author": "スウィフト", "kind": "dir",
                                                 "subdir": "AUDIOBOOKS"},
                      "한강 - 채식주의자.m4a": {"itemId": "li_hk", "title": "채식주의자",
                                            "author": "한강", "kind": "file",
                                            "subdir": "AUDIOBOOKS"},
                  })}},
        # Tags in another script match their own book and no other: they
        # once all folded to nothing, and nothing matched nothing.
        {"name": "two books by one author in another script", "subdir": "AUDIOBOOKS",
         "template": None, "readTags": True,
         "server": [{"id": "li_ak", "title": "Анна Каренина", "author": "Лев Толстой",
                     "series": "", "relPath": "", "numTracks": 1, "size": 1},
                    {"id": "li_nw", "title": "ノルウェイの森", "author": "村上春樹",
                     "series": "", "relPath": "", "numTracks": 1, "size": 1}],
         "tree": {"AUDIOBOOKS/rip1.m4a": B64(mp4({b"\xa9nam": "Война и мир",
                                                   b"aART": "Лев Толстой"})),
                  "AUDIOBOOKS/rip2.m4a": B64(mp4({b"\xa9nam": "анна каренина",
                                                   b"aART": "Лев Толстой"})),
                  "AUDIOBOOKS/rip3.m4a": B64(mp4({b"\xa9nam": "...",
                                                   b"aART": "村上春樹"}))}},
        # An id that is not text cannot be looked up, and a time that is not
        # a number cannot be compared; either one failed the whole status.
        {"name": "ids and times that are not ids and times", "subdir": "AUDIOBOOKS",
         "template": None, "readTags": False,
         "tree": {"AUDIOBOOKS/Id a list.m4a": B64(audio(3)),
                  "AUDIOBOOKS/Id a number.m4a": B64(audio(4)),
                  "AUDIOBOOKS/Id empty.m4a": B64(audio(5)),
                  "AUDIOBOOKS/Time text.m4a": B64(audio(6)),
                  "AUDIOBOOKS/Time true.m4a": B64(audio(7)),
                  "AUDIOBOOKS/Time a fraction.m4a": B64(audio(8)),
                  **index_tree({
                      "Id a list.m4a": {"itemId": ["li_r"], "title": "L"},
                      "Id a number.m4a": {"itemId": 7, "title": "N"},
                      "Id empty.m4a": {"itemId": "", "title": "E"},
                      "Time text.m4a": {"itemId": "li_r", "title": "T", "itemUpdatedAt": "x"},
                      "Time true.m4a": {"itemId": "li_h", "title": "B", "itemUpdatedAt": True},
                      "Time a fraction.m4a": {"itemId": "li_w", "title": "F",
                                              "itemUpdatedAt": 5.5},
                  })}},
        {"name": "an index that is not an object", "subdir": "AUDIOBOOKS", "template": None,
         "readTags": True,
         "tree": {"AUDIOBOOKS/x.mp3": B64(audio(3)),
                  ".absh/index.json": B64(b"[1, 2, 3]")}},
    ]


def run_device(case):
    base = Path(tempfile.mkdtemp())
    try:
        build_tree(base, case["tree"])
        template = case["template"]
        entries = device_mod.scan(str(base), case["subdir"], template,
                                  read_tags=case["readTags"])
        view = [{**{k: v for k, v in e.items() if k != "paths"},
                 "paths": [Path(p).relative_to(base).as_posix() for p in e["paths"]]}
                for e in entries]
        d = device_mod.diff(case.get("server", SERVER), entries, template)
        return {
            "scan": view,
            "both": [{"name": b["name"], "itemId": b["itemId"], "matchedBy": b["matchedBy"]}
                     for b in d["both"]],
            "serverOnly": [i["id"] for i in d["serverOnly"]],
            "deviceOnly": [e["name"] for e in d["deviceOnly"]],
            "index": read_index(base),
        }
    finally:
        shutil.rmtree(base, ignore_errors=True)


def device_vectors():
    return {"server": SERVER,
            "cases": [{**c, "expect": run_device(c)} for c in device_cases()]}


# ------------------------------------------------------------ tags.json
def tag_files():
    big_mdat = mp4({b"\xa9nam": "After a big mdat", b"aART": "Late Moov"}, mdat_before=5000)
    truncated = mp4({b"\xa9nam": "Cut", b"aART": "Short"})[:-6]
    short_data = atom(b"\xa9nam", atom(b"data", b"\x00\x00\x00\x01\x00\x00\x00\x00") +
                      data_atom("Second data wins"))
    ilst_raw = short_data + atom(b"aART", data_atom("Raw"))
    raw_meta = atom(b"meta", b"\x00\x00\x00\x00" + atom(b"ilst", ilst_raw))
    custom = atom(b"ftyp", b"M4A ") + atom(b"moov", atom(b"udta", raw_meta))
    size_zero = atom(b"ftyp", b"M4A ") + struct.pack(">I", 0) + b"moov" + atom(
        b"udta", atom(b"meta", b"\x00" * 4 + atom(b"ilst", atom(b"\xa9nam", data_atom("Zero")))))
    two_moovs = (atom(b"ftyp", b"M4A ") + atom(b"moov", atom(b"trak", b"")) +
                 mp4({b"\xa9nam": "Second moov"})[16:])
    twice = atom(b"\xa9nam", data_atom("First")) + atom(b"\xa9nam", data_atom("Second"))
    later_wins = atom(b"ftyp", b"M4A ") + atom(b"moov", atom(b"udta", atom(
        b"meta", b"\x00" * 4 + atom(b"ilst", twice))))
    return [
        ("basic.m4a", mp4({b"\xa9nam": "Redwall", b"aART": "Brian Jacques"})),
        ("artist only.m4b", mp4({b"\xa9nam": "T", b"\xa9ART": "Narrator"})),
        ("album artist wins.m4a", mp4({b"\xa9ART": "Narrator", b"aART": "Author",
                                       b"\xa9wrt": "Composer", b"\xa9alb": "Alb"})),
        ("composer only.mp4", mp4({b"\xa9nam": "C", b"\xa9wrt": "Composer"})),
        ("later atom wins.m4p", later_wins),
        ("64-bit moov.m4a", mp4({b"\xa9nam": "Big size", b"aART": "Q"}, big_moov=True)),
        ("moov at the end.m4a", big_mdat),
        ("truncated.m4a", truncated),
        ("short data atom.m4a", custom),
        ("size zero atom.m4a", size_zero),
        ("first moov has no tags.m4a", two_moovs),
        ("bad utf-8.m4a", mp4({b"\xa9nam": b"ok \xff\xfe bad \xed\xa0\x80 end \xe2\x82",
                               b"aART": b"\xc3\xa9t\xc3\xa9"})),
        ("whitespace.m4a", mp4({b"\xa9nam": " \x1c﻿Title \x85 ".encode(),
                                b"aART": "　Wide "})),
        ("UPPER.M4A", mp4({b"\xa9nam": "Upper"})),
        ("no moov.m4a", atom(b"ftyp", b"M4A ") + atom(b"mdat", b"x" * 40)),
        ("garbage.m4a", b"\x00\x00\x00\x02junk"),
        ("empty.m4a", b""),
        ("latin1.mp3", id3([(b"TIT2", latin1("Café ")), (b"TPE1", b"\x00\x80\x93\x9f\xe9\xff"),
                            (b"TALB", latin1("Album"))])),
        ("v24.mp3", id3([(b"TIT2", b"\x03" + "Ünïcode v2.4".encode()),
                         (b"TPE2", b"\x03\xef\xbb\xbfBOM kept")], major=4)),
        ("utf16 le bom.mp3", id3([(b"TIT2", b"\x01" + "﻿Little".encode("utf-16-le")),
                                  (b"TPE1", b"\x01" + b"\xfe\xff" + "Big".encode("utf-16-be"))])),
        ("utf16 no bom.mp3", id3([(b"TIT2", b"\x01" + "Native".encode("utf-16-le") + b"\x41")])),
        ("utf16be.mp3", id3([(b"TIT2", b"\x02" + "﻿BE keeps BOM".encode("utf-16-be")),
                             (b"TPE1", b"\x02" + b"\xd8\x00\x00A")])),
        ("nuls.mp3", id3([(b"TIT2", b"\x00One\x00Two\x00"), (b"TPE1", b"\x03\x00Lead")])),
        ("padding stops it.mp3", id3([(b"TIT2", latin1("Before"))], pad=30)),
        ("zero size frame.mp3", id3([(b"TIT2", latin1("Kept")), (b"TPE1", b"")])),
        ("oversized frame.mp3", id3([(b"TIT2", latin1("Kept too"))])[:-20]),
        ("album artist wins.mp3", id3([(b"TPE1", latin1("Narr")), (b"TPE2", latin1("Auth")),
                                       (b"TRCK", latin1("3/10"))])),
        ("unknown encoding.mp3", id3([(b"TIT2", b"\x07" + "Treated as UTF-8 ✓".encode())])),
        ("v22.mp3", id3([(b"TIT2", latin1("v2.2 parsed as v2.3"))], major=2)),
        ("UPPER.MP3", id3([(b"TIT2", latin1("Upper mp3"))])),
        ("not id3.mp3", b"\xff\xfb\x90\x00" * 10),
        ("short.mp3", b"ID3\x03"),
        ("tagged.flac", mp4({b"\xa9nam": "Never read"})),
        ("noext", mp4({b"\xa9nam": "Never read either"})),
    ]


def tag_vectors():
    base = Path(tempfile.mkdtemp())
    try:
        files = []
        for name, blob in tag_files():
            p = base / name
            p.write_bytes(blob)
            got = tags.read(p)
            files.append({"name": name, "b64": B64(blob),
                          "out": {k: got[k] for k in ("title", "author", "album")}})
        books = []
        for names in (["basic.m4a"], ["album artist wins.m4a", "basic.m4a"],
                      ["basic.m4a", "album artist wins.m4a"], ["garbage.m4a"],
                      ["no moov.m4a", "basic.m4a"], ["empty.m4a"], []):
            got = tags.read_book([base / n for n in names])
            books.append({"files": names,
                          "out": {k: got[k] for k in ("title", "author", "album")}})
        return {"files": files, "books": books}
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ------------------------------------------------------------ entry point
def generate():
    return {"naming": naming_vectors(), "device": device_vectors(), "tags": tag_vectors()}


def plain(obj):
    """As the cases would read back from JSON: tuples as lists, keys sorted."""
    return json.loads(json.dumps(obj, sort_keys=True))


def dumps(obj):
    """One text for one result on every OS: keys sorted, ASCII only, and
    "\n" line endings, since the bytes are written as they are rather than in
    text mode, which on Windows would write "\r\n"."""
    return (json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")


def expected():
    """The committed file name and bytes of each section, freshly generated."""
    return {f"{name}.json": dumps(data) for name, data in generate().items()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--write", action="store_true", help="regenerate the expected-output files")
    g.add_argument("--check", action="store_true", help="fail if they are out of date")
    a = ap.parse_args(argv)
    stale = []
    for name, blob in expected().items():
        path = OUT / name
        if a.write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
            print(f"  wrote {path.relative_to(ROOT).as_posix()}")
        elif not path.exists() or path.read_bytes() != blob:
            stale.append(path.relative_to(ROOT).as_posix())
    if stale:
        print("out of date - run: python3 tests/python/absh_cases.py --write\n  " +
              "\n  ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
