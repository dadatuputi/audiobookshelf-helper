"""The absh engine: naming, tags, the Audiobookshelf client, matching and sync.

These replace the JavaScript tests for the same logic, which moved into Python
when the script became the product.
"""
import argparse
import builtins
import contextlib
import importlib
import io
import json
import os
import struct
import sys
import shutil
import tempfile
import unicodedata
import unittest
import zipfile
from email import message_from_bytes
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from absh import atomic                        # noqa: E402
from absh import config as config_mod          # noqa: E402
from absh import device as device_mod          # noqa: E402
from absh import index as index_mod            # noqa: E402
from absh import devices as devices_mod        # noqa: E402
from absh import cli, naming, sync, tags       # noqa: E402
from absh.abs_api import (AbsError, Client, _encode_multipart,   # noqa: E402
                          normalize_item)
from absh.tui import build_rows, filter_rows, summarise, _key    # noqa: E402


# ------------------------------------------------------------- fixtures
def mp4(title, author, album=None):
    """A real MP4 atom tree with a metadata block - not a stub."""
    def atom(name, payload):
        return struct.pack(">I", len(payload) + 8) + name + payload

    def data(text):
        return atom(b"data", struct.pack(">I", 1) + struct.pack(">I", 0) + text.encode())

    ilst = atom(b"\xa9nam", data(title)) + atom(b"aART", data(author))
    if album:
        ilst += atom(b"\xa9alb", data(album))
    meta = atom(b"meta", struct.pack(">I", 0) + atom(b"ilst", ilst))
    return atom(b"ftyp", b"M4A ") + atom(b"moov", atom(b"udta", meta))


def id3(frames, major=3):
    body = b""
    for fid, text in frames:
        payload = b"\x00" + text.encode("latin-1")
        size = (struct.pack(">I", len(payload)) if major < 4 else
                struct.pack(">BBBB", *[(len(payload) >> s) & 0x7F for s in (21, 14, 7, 0)]))
        body += fid + size + b"\x00\x00" + payload
    header = b"ID3" + bytes([major, 0, 0]) + struct.pack(
        ">BBBB", *[(len(body) >> s) & 0x7F for s in (21, 14, 7, 0)])
    return header + body + b"\xff\xfb\x00" * 8


ITEMS = [
    {"id": "li_1", "title": "Redwall", "author": "Brian Jacques", "series": "",
     "relPath": "Brian Jacques/Redwall", "numTracks": 1, "size": 100},
    {"id": "li_2", "title": "Holes", "author": "Louis Sachar", "series": "",
     "relPath": "Louis Sachar/Holes", "numTracks": 1, "size": 200},
]


class FakeResponse:
    def __init__(self, body, headers=None, status=200):
        self._body = body
        self.headers = headers or {}
        self.status = status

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


# ------------------------------------------------------------- naming
class TestNaming(unittest.TestCase):
    def test_template_and_cleaning(self):
        self.assertEqual(naming.target_name({"author": "Brian Jacques", "title": "Redwall"}),
                         "Brian Jacques - Redwall")

    def test_missing_author_leaves_no_dangling_separator(self):
        self.assertEqual(naming.target_name({"author": "", "title": "Holes"}), "Holes")

    def test_reserved_characters_and_transliteration(self):
        self.assertEqual(naming.clean('a/b\\c:d*e?f"g<h>i|j'), "abcdefghij")
        self.assertEqual(naming.clean("Pema Chödrön"), "Pema Chodron")

    def test_never_empty(self):
        for junk in ("", "///", None):
            self.assertEqual(naming.clean(junk), "Untitled")

    def test_windows_device_names_and_trailing_dots_are_not_names(self):
        """Windows will not make a file called CON or NUL.txt, and drops the
        dots and spaces that end a name, so a book named so is lost on a
        FAT card that Windows wrote."""
        for name, want in (("CON", "CON_"), ("nul.txt", "nul_.txt"), ("Com1", "Com1_"),
                           ("LPT9 .m4a", "LPT9_ .m4a"), ("aux", "aux_"),
                           ("Console", "Console"), ("COM10", "COM10"),
                           ("Prn - Title", "Prn - Title"),
                           ("trailing dot.", "trailing dot"), ("a . .", "a"), ("...", "Untitled")):
            self.assertEqual(naming.clean(name), want, name)
        self.assertEqual(naming.target_name({"author": "", "title": "Nul"}), "Nul_")
        self.assertEqual(naming.target_name({"author": "Aux", "title": ""}), "Aux_")
        self.assertEqual(naming.target_name({"author": "A", "title": "Tale."}), "A - Tale")
        self.assertEqual(naming.safe_subdir("Books./CON"), Path("Books", "CON_"))

    def test_other_scripts_are_kept(self):
        """Folding to ASCII used to leave nothing of a Russian or Japanese
        title, and every such book was called Untitled."""
        self.assertEqual(naming.clean("Анна Каренина"), "Анна Каренина")
        self.assertEqual(naming.clean("ノルウェイの森"), "ノルウェイの森")
        self.assertEqual(naming.clean("Ἰλιάς"), "Ἰλιάς")
        self.assertEqual(naming.clean("हिन्दी"), "हिन्दी")
        self.assertEqual(naming.clean("Crème - Война и мир"), "Creme - Война и мир")
        self.assertEqual(naming.target_name({"author": "Лев Толстой", "title": "Анна Каренина"}),
                         "Лев Толстой - Анна Каренина")

    def test_a_cap_counts_utf8_bytes_as_rockbox_does(self):
        """Rockbox holds a path in a 260-byte UTF-8 buffer: 80 Japanese
        characters would be 240 bytes, and two of them no path at all."""
        name = naming.target_name({"author": "村上春樹", "title": "ノルウェイの森 " * 20})
        self.assertLessEqual(len(name.encode("utf-8")), naming.MAX_NAME)
        self.assertTrue(name.startswith("村上春樹 - ノルウェイの森"))
        # A cut never splits a letter from the mark that belongs to it.
        self.assertEqual(naming.fit("aकि", 4), "a")
        self.assertEqual(naming.fit("aकिb", 7), "aकि")

    def test_books_in_other_scripts_do_not_match_each_other_by_tags(self):
        self.assertIsNone(naming.norm_key("", ""))
        self.assertIsNone(naming.norm_key("!!!", "Somebody"))
        self.assertNotEqual(naming.norm_key("Анна Каренина", "Лев Толстой"),
                            naming.norm_key("Война и мир", "Лев Толстой"))
        self.assertEqual(naming.norm_key("Анна Каренина", "Лев Толстой"),
                         naming.norm_key("анна  каренина", "Лев  Толстой"))
        server = [{"id": "li_1", "title": "Анна Каренина", "author": "Лев Толстой"}]
        side_loaded = [{"name": "rip", "kind": "dir", "title": "ノルウェイの森",
                        "author": "村上春樹"},
                       {"name": "rip2", "kind": "dir", "title": "Война и мир",
                        "author": "Лев Толстой"},
                       {"name": "rip3", "kind": "dir", "title": "...", "author": "?"}]
        d = device_mod.diff(server, side_loaded)
        self.assertEqual(d["both"], [])
        self.assertEqual([e["name"] for e in d["deviceOnly"]], ["rip", "rip2", "rip3"])

    def test_rename_round_trip(self):
        """The whole premise: .m4b out, .m4a on the device, .m4b back."""
        self.assertEqual(naming.out_ext("Book.m4b", True), ".m4a")
        self.assertEqual(naming.out_ext("Book.m4b", False), ".m4b")
        self.assertEqual(naming.source_ext("Book.m4a"), ".m4b")
        self.assertEqual(naming.out_ext("Book.mp3", True), ".mp3")

    def test_a_long_name_is_cut_at_a_word(self):
        """Rockbox opens no path over 260 characters; one book's came to 268."""
        name = naming.target_name(
            {"author": "Caroline Carlson",
             "title": "The Very Nearly Honorable League of Pirates The Terror of the Southlands",
             "series": "The Very Nearly Honorable League of Pirates #2"},
            "{author} - {title} - {series}")
        self.assertLessEqual(len(name), naming.MAX_NAME)
        self.assertEqual(name, "Caroline Carlson - The Very Nearly Honorable League of Pirates The Terror of")

    def test_a_cut_keeps_what_tells_two_editions_apart(self):
        book = {"author": "J.K. Rowling", "title": "Harry Potter and the Chamber of Secrets, Book 2"}
        t = "{author} - {title} - {series}"
        full = naming.target_name(dict(book, series="Harry Potter (Full Cast)"), t)
        read = naming.target_name(dict(book, series="Harry Potter #2, Wizarding World #2"), t)
        self.assertEqual(full, "J.K. Rowling - Harry Potter and the Chamber of Secrets, Book 2 (Full Cast)")
        self.assertEqual(read, "J.K. Rowling - Harry Potter and the Chamber of Secrets, Book 2")

    def test_a_long_list_of_authors_does_not_push_out_the_title(self):
        name = naming.target_name(
            {"author": "George Selden, Garth Williams, Stacey Lee - editor, Stacey Lee - introduction",
             "title": "The Cricket in Times Square"})
        self.assertEqual(name, "George Selden - The Cricket in Times Square")

    def test_a_second_edition_keeps_its_narrator_when_the_name_is_cut(self):
        long = naming.target_name({"author": "A", "title": "Word " * 30})
        got = naming.free_name(long, {"id": "2", "narrator": "Jim Dale"}, {long: "1"})
        self.assertLessEqual(len(got), naming.MAX_NAME)
        self.assertTrue(got.endswith(" (Jim Dale)"))

    def test_subdir_cannot_escape(self):
        self.assertEqual(naming.safe_subdir("../../etc"), Path("etc"))
        self.assertEqual(naming.safe_subdir("../.."), Path("AUDIOBOOKS"))
        self.assertFalse(naming.safe_subdir("/etc/passwd").is_absolute())

    def test_fuzzy_key_survives_how_people_actually_write_names(self):
        same = [(("The Hobbit", "J.R.R. Tolkien"), ("Hobbit, The", "JRR Tolkien")),
                (("A Wrinkle in Time", "L'Engle"), ("Wrinkle in Time, A", "LEngle")),
                (("Redwall", "Brian Jacques"), ("redwall", "brian  jacques"))]
        for a, b in same:
            self.assertEqual(naming.norm_key(*a), naming.norm_key(*b), f"{a} vs {b}")

    def test_fuzzy_key_still_separates_different_books(self):
        self.assertNotEqual(naming.norm_key("Holes", "Sachar"),
                            naming.norm_key("Redwall", "Jacques"))


# --------------------------------------------------------------- tags
class TestTags(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mp4_atoms(self):
        p = self.tmp / "a.m4b"
        p.write_bytes(mp4("Chapter One", "Brian Jacques", "Redwall"))
        t = tags.read(p)
        self.assertEqual(t["title"], "Chapter One")
        self.assertEqual(t["album"], "Redwall")

    def test_album_artist_beats_artist(self):
        """An audiobook's artist is as often the narrator as the author."""
        def atom(n, p):
            return struct.pack(">I", len(p) + 8) + n + p

        def data(t):
            return atom(b"data", struct.pack(">I", 1) + struct.pack(">I", 0) + t.encode())
        ilst = (atom(b"\xa9ART", data("Narrator Person"))
                + atom(b"aART", data("Real Author")))
        blob = atom(b"ftyp", b"M4A ") + atom(b"moov", atom(b"udta", atom(
            b"meta", struct.pack(">I", 0) + atom(b"ilst", ilst))))
        p = self.tmp / "b.m4b"
        p.write_bytes(blob)
        self.assertEqual(tags.read(p)["author"], "Real Author")

    def test_id3_both_versions(self):
        """v2.3 and v2.4 encode frame sizes differently."""
        for major in (3, 4):
            p = self.tmp / f"c{major}.mp3"
            p.write_bytes(id3([(b"TIT2", "Holes"), (b"TPE2", "Louis Sachar"),
                               (b"TALB", "Holes"), (b"TRCK", "2/12")], major))
            t = tags.read(p)
            self.assertEqual(t["title"], "Holes", f"v2.{major}")
            self.assertEqual(t["author"], "Louis Sachar", f"v2.{major}")
            self.assertEqual(t["track"], 2, f"v2.{major}")

    def test_garbage_is_blank_not_an_exception(self):
        (self.tmp / "junk.mp3").write_bytes(b"not an mp3")
        self.assertEqual(tags.read(self.tmp / "junk.mp3")["title"], "")
        self.assertEqual(tags.read(self.tmp / "missing.m4b")["title"], "")

    def test_multi_file_book_uses_the_album_as_the_title(self):
        a = self.tmp / "1.m4a"
        a.write_bytes(mp4("Chapter One", "Author", "The Whole Book"))
        self.assertEqual(tags.read_book([a, a])["title"], "The Whole Book")

    def counted_reads(self, reader, path):
        """Run a built-in reader with every byte it reads from disk counted."""
        read = [0]
        real_open = builtins.open

        class Counting:
            def __init__(self, f):
                self._f = f

            def read(self, n=-1):
                got = self._f.read(n)
                read[0] += len(got)
                return got

            def __getattr__(self, name):
                return getattr(self._f, name)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self._f.close()

        def counting_open(*a, **k):
            return Counting(real_open(*a, **k))
        with mock.patch.object(tags, "open", counting_open, create=True), \
                mock.patch.object(Path, "read_bytes",
                                  side_effect=AssertionError("read the whole file")):
            got = reader(path)
        return got, read[0]

    def sparse(self, name, head, gap, tail=b""):
        p = self.tmp / name
        with open(p, "wb") as f:
            f.write(head)
            f.seek(len(head) + gap)
            f.write(tail)
        return p

    def test_mp4_reads_headers_and_moov_not_the_audio(self):
        """A status walks every book on a player, often over USB. The audio
        sits in mdat, before or after moov; only moov holds the tags."""
        def atom(n, p):
            return struct.pack(">I", len(p) + 8) + n + p
        tagged = mp4("Chapter One", "Brian Jacques", "Redwall")
        moov = tagged[tagged.index(b"moov") - 4:]
        gap = 200 * 1024 * 1024
        # moov after a 200 MB mdat, the way most encoders write it.
        p = self.sparse("late.m4b", atom(b"ftyp", b"M4A ")
                        + struct.pack(">I", gap + 8) + b"mdat", gap, moov)
        t, n = self.counted_reads(tags._read_mp4, p)
        self.assertEqual((t["title"], t["album"]), ("Chapter One", "Redwall"))
        self.assertLess(n, 4096, f"read {n} bytes")
        # A 64-bit mdat size, which any book over 4 GB has.
        p = self.sparse("wide.m4b", atom(b"ftyp", b"M4A ") + struct.pack(">I", 1)
                        + b"mdat" + struct.pack(">Q", gap + 16), gap, moov)
        t, n = self.counted_reads(tags._read_mp4, p)
        self.assertEqual(t["title"], "Chapter One")
        self.assertLess(n, 4096, f"read {n} bytes")

    def test_mp4_odd_top_level_sizes(self):
        """The walk's edge cases, read with the built-in reader directly so an
        exception is not hidden by whatever tags.read falls back to."""
        def atom(n, p):
            return struct.pack(">I", len(p) + 8) + n + p
        ftyp = atom(b"ftyp", b"M4A ")
        tagged = mp4("Chapter One", "Brian Jacques", "Redwall")
        moov = tagged[tagged.index(b"moov") - 4:]
        body = moov[8:]

        def read(name, blob):
            p = self.tmp / name
            p.write_bytes(blob)
            return tags._read_mp4(p)

        # Size 0 means "runs to the end of the file", which a last atom may say.
        t = read("zero.m4b", ftyp + struct.pack(">I", 0) + b"moov" + body)
        self.assertEqual((t["title"], t["album"]), ("Chapter One", "Redwall"))
        # ...and an empty one at the very end has no tags, not an error.
        self.assertEqual(read("zero-empty.m4b", ftyp + struct.pack(">I", 0) + b"moov"),
                         tags.EMPTY)
        # A moov that claims more than the file holds - a copy cut short.
        self.assertEqual(read("cut.m4b", ftyp + moov[:len(moov) // 2]), tags.EMPTY)
        self.assertEqual(read("cut-head.m4b", ftyp + moov[:6]), tags.EMPTY)
        # A 64-bit header with fewer than its 16 bytes left before EOF.
        self.assertEqual(read("short64.m4b", ftyp + struct.pack(">I", 1) + b"moov"
                              + b"\x00\x00\x00\x00"), tags.EMPTY)
        self.assertEqual(read("short64-mdat.m4b", ftyp + struct.pack(">I", 1)
                              + b"mdat" + b"\x00\x00"), tags.EMPTY)
        # Trailing bytes too few for any header after a good moov are ignored.
        t = read("tail.m4b", ftyp + moov + b"\x00\x00\x00")
        self.assertEqual(t["title"], "Chapter One")

    def test_id3_reads_the_tag_not_the_audio(self):
        tag = id3([(b"TIT2", "Holes"), (b"TPE2", "Louis Sachar"), (b"TRCK", "2")])
        p = self.sparse("big.mp3", tag, 200 * 1024 * 1024, b"\xff\xfb\x90\x00")
        t, n = self.counted_reads(tags._read_id3, p)
        self.assertEqual((t["title"], t["author"], t["track"]), ("Holes", "Louis Sachar", 2))
        self.assertLessEqual(n, len(tag))
        # A tag that claims to run past the end of the file reads only what is there.
        p = self.tmp / "short.mp3"
        p.write_bytes(b"ID3\x03\x00\x00\x7f\x7f\x7f\x7f" + b"TIT2")
        t, n = self.counted_reads(tags._read_id3, p)
        self.assertEqual(t["title"], "")
        self.assertLessEqual(n, 14)

    def test_the_built_in_readers_are_used_wherever_mutagen_is_installed(self):
        """With mutagen used when it happened to be installed, a book was
        matched one way on one machine, another way on the next, and a
        third way in Chrome's folder mode. The built-in readers are what
        all of them have."""
        p = self.tmp / "book.m4b"
        p.write_bytes(mp4("Holes", "Louis Sachar"))
        fake = mock.MagicMock()
        fake.File.return_value.tags = {"title": ["Something else"], "artist": ["Nobody"]}
        with mock.patch.dict(sys.modules, {"mutagen": fake}):
            fresh = importlib.reload(tags)
            got = fresh.read(p)
            reader = fresh.available()
        importlib.reload(tags)
        self.assertEqual((got["title"], got["author"]), ("Holes", "Louis Sachar"))
        self.assertEqual(reader, "builtin")
        fake.File.assert_not_called()


# ------------------------------------------------------------- abs_api
class TestClient(unittest.TestCase):
    def test_refuses_a_non_http_server(self):
        for bad in ("file:///etc", "ftp://x", ""):
            with self.assertRaises(AbsError):
                Client(bad, "k")

    def test_a_download_sends_the_key_in_a_header_and_never_in_the_url(self):
        """What store/PRIVACY.md promises. A key in a URL is written to the
        server's access log and to any proxy between, so it must not be one."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        seen = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen["path"] = self.path
                seen["auth"] = self.headers.get("Authorization")
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            key = "s3cret key"
            c = Client(f"http://127.0.0.1:{srv.server_address[1]}", key)
            with c.open_download("li_1") as r:
                self.assertEqual(r.read(), b"ok")
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(seen["auth"], f"Bearer {key}")
        self.assertNotIn("token", seen["path"])
        self.assertNotIn("s3cret", seen["path"])
        self.assertFalse(hasattr(Client, "download_url"),
                         "a helper that builds a key-bearing URL is back")

    def test_every_host_the_helper_contacts_is_in_the_privacy_policy(self):
        """store/PRIVACY.md lists what the helper talks to besides your
        server. A new outbound address in the helper's code fails here until
        the policy says so. pip's index is not in the code (it is pip's
        default), so it is named here, as runtime.py's builds use it."""
        import re
        policy = (ROOT / "store" / "PRIVACY.md").read_text(encoding="utf-8")
        # In the code only as text to show someone, never contacted.
        shown = {"media.local", "www.google.com"}
        hosts = {"pypi.org", "files.pythonhosted.org"}
        for f in list((ROOT / "absh").glob("*.py")) + list((ROOT / "native").glob("*.py")):
            hosts |= set(re.findall(r"https?://([A-Za-z0-9.-]+)", f.read_text(encoding="utf-8")))
        for host in sorted(hosts - shown):
            self.assertIn(f"`{host}`", policy, f"{host} is contacted but not in store/PRIVACY.md")

    def test_an_id_is_one_path_segment_whatever_it_holds(self):
        """An id reaches the helper from a library page. With "/" left as it
        was, "../../me?x" climbed out of the request's path, carrying the
        key. Escaped as encodeURIComponent escapes, it cannot."""
        c = Client("http://abs.example", "k")
        paths = []
        bad = "../../me?x#y"

        def seen(path, *a, **k):
            paths.append(path)
            return contextlib.nullcontext(FakeResponse(b"{}"))
        with mock.patch.object(Client, "_json", side_effect=lambda p, *a, **k: paths.append(p) or {}), \
                mock.patch.object(Client, "_request", side_effect=seen):
            c.library_folders(bad)
            c.items(bad)
            for kind in Client.GROUPS:
                c.group_ids(kind, bad, bad)
            c.open_download(bad)
            c.item(bad)
            c.open_file(bad, bad)
            c.embed_metadata(bad)
        self.assertEqual(len(paths), 10)
        for path in paths:
            self.assertNotIn("../", path)
            self.assertNotIn("?x", path)
            self.assertNotIn("#", path)
            self.assertIn("..%2F..%2Fme%3Fx%23y", path)

    def _redirecting_servers(self):
        """Two servers on different ports - different origins. The first
        redirects /away to the second and /here to itself; both record the
        Authorization header each request arrived with."""
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        seen = []

        def handler(target):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    seen.append((self.server.server_address[1], self.path,
                                 self.headers.get("Authorization")))
                    if self.path.startswith("/away"):
                        self.send_response(302)
                        self.send_header("Location", f"http://127.0.0.1:{target[0]}/landed")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self.path.startswith("/here"):
                        self.send_response(302)
                        self.send_header("Location", "/landed")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
            return H

        other_port = [0]
        other = HTTPServer(("127.0.0.1", 0), handler(other_port))
        first = HTTPServer(("127.0.0.1", 0), handler([other.server_address[1]]))
        for srv in (first, other):
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02},
                             daemon=True).start()

        def stop():
            for srv in (first, other):
                srv.shutdown()
                srv.server_close()
        self.addCleanup(stop)
        return first.server_address[1], other.server_address[1], seen

    def test_the_key_does_not_follow_a_redirect_to_another_server(self):
        """urllib copies every header to the request it makes for a redirect,
        so a server - or anything that can answer for it - could send the key
        anywhere with one Location header."""
        first, other, seen = self._redirecting_servers()
        Client(f"http://127.0.0.1:{first}", "s3cret")._json("/away")
        self.assertEqual(seen[0], (first, "/away", "Bearer s3cret"))
        self.assertEqual(seen[1], (other, "/landed", None), seen)

    def test_the_key_follows_a_redirect_on_the_same_server(self):
        first, _other, seen = self._redirecting_servers()
        Client(f"http://127.0.0.1:{first}", "s3cret")._json("/here")
        self.assertEqual(seen[1], (first, "/landed", "Bearer s3cret"), seen)

    def test_which_redirects_keep_the_key(self):
        from absh.abs_api import _keeps_key
        keep = [("http://abs.lan/a", "http://abs.lan/b"),
                ("https://abs.lan/a", "https://ABS.lan:443/b"),
                ("http://abs.lan:13378/a", "http://abs.lan:13378/b"),
                # Upgrade on the same host: the key has already crossed the
                # wire to this host in the clear; https hides it from then on.
                ("http://abs.lan/a", "https://abs.lan/b"),
                ("http://abs.lan:13378/a", "https://abs.lan/b")]
        drop = [("http://abs.lan/a", "http://evil.example/b"),
                ("https://abs.lan/a", "http://abs.lan/b"),          # downgrade
                ("http://abs.lan/a", "http://abs.lan:8080/b"),
                ("https://abs.lan/a", "https://abs.lan:8443/b"),
                ("http://abs.lan/a", "https://abs.lan.evil.example/b"),
                ("http://abs.lan/a", "ftp://abs.lan/b")]
        for old, new in keep:
            self.assertTrue(_keeps_key(old, new), (old, new))
        for old, new in drop:
            self.assertFalse(_keeps_key(old, new), (old, new))

    def test_which_urls_send_the_key_in_clear(self):
        # Plain http to another machine: allowed, but the key is readable on
        # the network, and doctor says so. The extension draws the same line
        # (extension/src/lib.js keyInClear).
        from absh.abs_api import key_in_clear
        for url in ("http://media.local:13378", "http://192.168.1.20/abs",
                    "HTTP://Abs.Example.com"):
            self.assertTrue(key_in_clear(url), url)
        for url in ("https://abs.example.com", "http://localhost:13378",
                    "http://abs.localhost", "http://127.0.0.1/abs", "http://127.8.9.10",
                    "http://[::1]:13378", "", "media.local", "ftp://media.local"):
            self.assertFalse(key_in_clear(url), url)

    def test_doctor_warns_about_plain_http_without_failing_for_it(self):
        cfg = {"absUrl": "http://media.local:13378", "apiKey": "k"}
        with mock.patch.object(cli.Client, "ping", return_value={"user": "me"}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_doctor(argparse.Namespace(config=None), cfg)
        self.assertIn("unencrypted", out.getvalue())
        cfg["absUrl"] = "https://media.local"
        with mock.patch.object(cli.Client, "ping", return_value={"user": "me"}), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            cli.cmd_doctor(argparse.Namespace(config=None), cfg)
        self.assertNotIn("unencrypted", out.getvalue())

    def test_multipart_is_valid_and_binary_survives(self):
        body, ctype = _encode_multipart(
            {"library": "lib1", "title": "T", "series": None},
            [("file0", "Book.m4b", b"\x00\x01\xff audio")])
        body = body.read()
        msg = message_from_bytes(b"Content-Type: " + ctype.encode()
                                 + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
        self.assertTrue(msg.is_multipart())
        parts = {p.get_param("name", header="content-disposition"): p
                 for p in msg.get_payload()}
        self.assertEqual(sorted(parts), ["file0", "library", "title"])
        self.assertNotIn("series", parts, "None fields must be omitted")
        self.assertEqual(parts["file0"].get_payload(decode=True), b"\x00\x01\xff audio")
        self.assertEqual(parts["file0"].get_param("filename",
                                                  header="content-disposition"), "Book.m4b")

    def test_multipart_escapes_quotes_and_line_breaks_in_a_filename(self):
        # Unescaped, a quote ends the filename early and a CR/LF starts a new
        # header line inside the part - the request is malformed, or worse,
        # says something else. Browsers percent-encode exactly these three
        # (HTML spec, multipart/form-data encoding algorithm).
        name = 'He said "hi"\r\nContent-Type: text/html.mp3'
        body, ctype = _encode_multipart({"ti\"tle": "T"}, [("file0", name, b"audio")])
        raw = body.read()
        self.assertIn(b'filename="He said %22hi%22%0D%0AContent-Type: text/html.mp3"', raw)
        self.assertIn(b'name="ti%22tle"', raw)
        msg = message_from_bytes(b"Content-Type: " + ctype.encode()
                                 + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
        parts = msg.get_payload()
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[1].get_content_type(), "audio/mpeg")
        self.assertEqual(parts[1].get_payload(decode=True), b"audio")

    def test_multipart_streams_a_file_rather_than_holding_it(self):
        """A book is hundreds of MB; reading it whole (and joining a copy)
        put twice that in memory on whatever machine the helper runs on."""
        import tracemalloc
        big = Path(tempfile.mkdtemp()) / "Book.m4b"
        self.addCleanup(shutil.rmtree, big.parent, ignore_errors=True)
        size = 32 * 1024 * 1024
        with open(big, "wb") as f:                     # sparse where it can be
            f.write(b"head")
            f.seek(size - 4)
            f.write(b"tail")
        tracemalloc.start()
        try:
            body, _ = _encode_multipart({"title": "T"}, [("file0", "Book.m4b", big)])
            sent = 0
            last = b""
            while True:
                block = body.read(64 * 1024)
                if not block:
                    break
                sent += len(block)
                last = (last + block)[-64:]
            body.close()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(sent, body.length)
        self.assertGreater(sent, size)
        self.assertIn(b"tail", last)
        self.assertLess(peak, 4 * 1024 * 1024, f"peak {peak} bytes while streaming")

    def test_upload_sends_the_file_with_an_exact_content_length(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        seen = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                seen["length"] = self.headers.get("Content-Length")
                seen["chunked"] = self.headers.get("Transfer-Encoding")
                seen["ctype"] = self.headers.get("Content-Type")
                seen["body"] = self.rfile.read(int(seen["length"]))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        src = Path(tempfile.mkdtemp()) / "a.mp3"
        self.addCleanup(shutil.rmtree, src.parent, ignore_errors=True)
        src.write_bytes(os.urandom(300_000))
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            c = Client(f"http://127.0.0.1:{srv.server_address[1]}", "k")
            c.upload("lib1", "fol1", "T", "A", [('Bad "name".mp3', src)])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertIsNone(seen["chunked"])
        self.assertEqual(int(seen["length"]), len(seen["body"]))
        msg = message_from_bytes(b"Content-Type: " + seen["ctype"].encode()
                                 + b"\r\nMIME-Version: 1.0\r\n\r\n" + seen["body"])
        parts = {p.get_param("name", header="content-disposition"): p
                 for p in msg.get_payload()}
        self.assertEqual(parts["file0"].get_payload(decode=True), src.read_bytes())
        self.assertEqual(parts["file0"].get_param("filename", header="content-disposition"),
                         "Bad %22name%22.mp3")
        self.assertEqual(parts["title"].get_payload(), "T")

    def test_http_errors_are_explained(self):
        import urllib.error

        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, io.BytesIO(b"nope"))
        c = Client("http://x", "k", opener=boom)
        with self.assertRaises(AbsError) as cm:
            c.libraries()
        self.assertIn("check the API key", str(cm.exception))


class TestGroups(unittest.TestCase):
    """What a series, author, collection or playlist page lists - asked as
    the page itself asks, so one click copies exactly what is on screen."""

    def client(self, body):
        self.urls = []
        def opener(req, timeout=None):
            self.urls.append(req.full_url)
            return FakeResponse(json.dumps(body).encode())
        return Client("http://abs/audiobookshelf", "k", opener=opener)

    def test_a_series_filters_the_library_by_its_base64_id(self):
        c = self.client({"results": [{"id": "li_2"}, {"id": "li_1"}]})
        self.assertEqual(c.group_ids("series", "ser_x+/=", "lib1"), ["li_2", "li_1"])
        # $encode: encodeURIComponent(base64(id)) - "+", "/" and "=" escaped.
        self.assertEqual(self.urls, ["http://abs/audiobookshelf/api/libraries/lib1/items"
                                     "?limit=0&minified=1&filter=series.c2VyX3grLz0%3D"])

    def test_an_author_lists_their_books_in_any_library(self):
        c = self.client({"libraryItems": [{"id": "li_9"}]})
        self.assertEqual(c.group_ids("authors", "aut_1", "lib1"), ["li_9"])
        self.assertTrue(self.urls[0].endswith("/api/authors/aut_1?include=items"))

    def test_a_collection_lists_its_books(self):
        c = self.client({"books": [{"id": "li_3"}, {"id": "li_4"}]})
        self.assertEqual(c.group_ids("collection", "col_1"), ["li_3", "li_4"])
        self.assertTrue(self.urls[0].endswith("/api/collections/col_1"))

    def test_a_playlist_leaves_out_podcast_episodes(self):
        c = self.client({"items": [{"libraryItemId": "li_5"},
                                   {"libraryItemId": "pod_1", "episodeId": "ep_1"}]})
        self.assertEqual(c.group_ids("playlist", "pl_1"), ["li_5"])

    def test_anything_else_is_refused(self):
        with self.assertRaises(AbsError):
            self.client({}).group_ids("narrators", "x", "lib1")


class TestContract(unittest.TestCase):
    """The Audiobookshelf response shapes this tool depends on.

    Pinned here so an upstream change fails a build instead of silently
    emptying the book list. The same fields are listed in
    tests/fixtures/abs/contract.json for the upstream watcher to quote.
    """

    def fixture(self, name):
        return json.loads((ROOT / "tests" / "fixtures" / "abs" / name).read_text())

    def test_libraries_filtered_to_books(self):
        data = self.fixture("libraries.json")
        c = Client("http://x", "k",
                   opener=lambda req, timeout=None: FakeResponse(json.dumps(data).encode()))
        self.assertEqual(c.libraries(),
                         [{"id": "lib_c1u6t4p45c35rf0nzd", "name": "Audiobooks",
                           "mediaType": "book"}])

    def test_minified_items(self):
        results = self.fixture("items-minified.json")["results"]
        b = normalize_item(results[0])
        self.assertEqual(b["id"], "li_8gch9ve09orgn4fdz8")
        self.assertEqual(b["title"], "Redwall")
        self.assertEqual(b["author"], "Brian Jacques")
        self.assertEqual(b["relPath"], "Brian Jacques/Redwall")
        self.assertEqual(b["numTracks"], 1)
        self.assertEqual(normalize_item(results[1])["numTracks"], 12)

    def test_what_tells_versions_apart(self):
        """Narrator, length, year: the popup's second line and its details."""
        b = normalize_item(self.fixture("items-minified.json")["results"][0])
        self.assertEqual(b["narrator"], "Full Cast")
        self.assertEqual(b["duration"], 28801, "rounded half up, as the JS does")
        self.assertEqual(b["publishedYear"], "1986")
        self.assertEqual(b["subtitle"], "", "null is no subtitle")
        full = normalize_item(self.fixture("items-full.json")["results"][0])
        self.assertEqual(full["narrator"], "Full Cast", "from narrators[]")

    def test_full_form_authors_and_series_arrays(self):
        it = self.fixture("items-full.json")["results"][0]
        b = normalize_item(it)
        self.assertEqual(b["author"], "Brian Jacques, Someone Else")
        self.assertEqual(b["series"], "Redwall")
        self.assertEqual(b["numTracks"], 1, "counted from audioFiles")

    def test_survives_an_empty_item(self):
        b = normalize_item({"id": "x"})
        self.assertEqual(b["title"], "(untitled)")
        self.assertEqual(b["author"], "")

    def test_contract_file_still_lists_every_endpoint(self):
        paths = [e["path"] for e in self.fixture("contract.json")["endpoints"]]
        self.assertIn("/api/libraries", paths)
        self.assertIn("/api/libraries/{id}/items?limit=0", paths)
        self.assertIn("/api/items/{id}/download", paths)

    def test_the_contract_never_puts_the_key_in_a_url(self):
        """It once said downloads used ?token=, which the code never did."""
        for e in self.fixture("contract.json")["endpoints"]:
            self.assertNotIn("token=", e["path"])


# ------------------------------------------------ device, index, matching
class FakeClient:
    """Serves books over the same interface the real client exposes.

    Everything moves through the server now, so the tests drive the download
    path rather than a shortcut that no longer exists.
    """

    def __init__(self, bodies=None):
        self.bodies = bodies or {}
        self.downloads = []
        self.uploads = []

    def open_download(self, item_id, timeout=None):
        self.downloads.append(item_id)
        body, name, ctype = self.bodies[item_id]
        return FakeResponse(body, {"Content-Type": ctype,
                                   "Content-Disposition": f'attachment; filename="{name}"'})

    def upload(self, library_id, folder_id, title, author, files, series=None, timeout=None):
        self.uploads.append({"library": library_id, "folder": folder_id, "title": title,
                             "author": author, "names": [n for n, _ in files]})
        return {"id": "li_new"}


class DeviceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.client = FakeClient({
            it["id"]: (mp4(it["title"], it["author"]), f"{it['title']}.m4b", "audio/mp4")
            for it in ITEMS
        })
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS",
                     "renameM4b": True, "folderTemplate": "{author} - {title}"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def place(self, name, title, author):
        p = self.dev / "AUDIOBOOKS" / name
        p.write_bytes(mp4(title, author))
        return p


class TestPullAndMatch(DeviceBase):
    def test_pull_renames_and_records(self):
        rep = sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(rep["errors"], [])
        self.assertTrue((self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a").exists())
        self.assertIn("AUDIOBOOKS/Brian Jacques - Redwall.m4a",
                      index_mod.load(str(self.dev))["entries"])

    def test_second_pull_skips_without_downloading_again(self):
        """The expensive mistake: everything comes over the wire now, so a
        re-run must not fetch a whole book to discover it is already there."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(self.client.downloads, ["li_1"])
        rep = sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertEqual(rep["skipped"], 1)
        self.assertEqual(self.client.downloads, ["li_1"], "downloaded it a second time")

    def test_force_re_downloads(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        sync.pull(self.client, [ITEMS[0]], dict(self.opts, force=True))
        self.assertEqual(self.client.downloads, ["li_1", "li_1"])

    def test_force_puts_a_same_size_damaged_copy_right_writing_only_what_differs(self):
        """A server that only offers whole-book downloads: a forced copy used
        to see the same size and leave the wrong bytes in place."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        f = self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a"
        good = f.read_bytes()
        bad = bytearray(good)
        bad[-1] ^= 0xFF
        f.write_bytes(bytes(bad))
        self.assertEqual(sync.pull(self.client, [ITEMS[0]], self.opts)["skipped"], 1)
        rep = sync.pull(self.client, [ITEMS[0]], dict(self.opts, force=True))
        self.assertEqual(f.read_bytes(), good)
        # Only the last sector, the one that holds the damaged byte.
        self.assertEqual(rep["written"], len(good) - (len(good) - 1) // sync.SECTOR * sync.SECTOR)
        again = sync.pull(self.client, [ITEMS[0]], dict(self.opts, force=True))
        self.assertEqual((again["written"], again["skipped"]), (0, 1))

    def test_status_matches_by_id(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        self.assertEqual([b["matchedBy"] for b in st["both"]], ["id"])
        self.assertEqual([i["title"] for i in st["serverOnly"]], ["Holes"])
        self.assertEqual(st["deviceOnly"], [])

    def test_side_loaded_book_the_server_has_is_matched_by_tags(self):
        """The important one: a hand-copied file with a scruffy name must not
        be offered for upload when the server already has it."""
        self.place("some_random_rip.m4a", "Holes", "Louis Sachar")
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        self.assertEqual([b["matchedBy"] for b in st["both"]], ["tags"])
        self.assertEqual(st["deviceOnly"], [])

    def test_side_loaded_book_the_server_lacks_is_offered_for_upload(self):
        self.place("mystery.m4a", "The Silmarillion", "J.R.R. Tolkien")
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        self.assertEqual([e["title"] for e in st["deviceOnly"]], ["The Silmarillion"])
        self.assertEqual(st["deviceOnly"][0]["author"], "J.R.R. Tolkien")

    def test_folder_name_matching_when_tags_are_absent(self):
        p = self.dev / "AUDIOBOOKS" / "Louis Sachar - Holes.m4a"
        p.write_bytes(b"no tags here at all")
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        self.assertEqual([b["matchedBy"] for b in st["both"]], ["name"])

    def test_index_is_pruned_when_files_vanish(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        (self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a").unlink()
        device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual(index_mod.load(str(self.dev))["entries"], {})

    def test_looking_at_another_books_folder_keeps_this_ones_records(self):
        """The index is the whole player's. Changing the books folder in
        settings and looking at the new one used to drop the record of every
        book in the old one, as though each had been deleted."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        (self.dev / "Other").mkdir()
        device_mod.scan(str(self.dev), "Other")
        self.assertEqual(list(index_mod.load(str(self.dev))["entries"]),
                         ["AUDIOBOOKS/Brian Jacques - Redwall.m4a"])
        # Deleted from its own folder, it goes when that folder is looked at.
        (self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a").unlink()
        device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual(index_mod.load(str(self.dev))["entries"], {})

    def test_the_books_folder_is_matched_as_the_player_matches_it(self):
        """FAT and exFAT take "audiobooks" for "AUDIOBOOKS"; so does the index.
        Driven through prune, as a Linux test machine's own disk would not
        find the folder under the other case."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(index_mod.prune(str(self.dev), set(), subdir="Other"), [])
        self.assertEqual(index_mod.prune(str(self.dev), set(), subdir="audiobooks"),
                         ["AUDIOBOOKS/Brian Jacques - Redwall.m4a"])

    def test_a_record_from_before_folders_were_recorded_is_claimed_by_the_first_look(self):
        """Records written before this lack a folder. Every look used to drop
        whatever its folder did not have, so what is left was in the folder
        last looked at - the one set now. The first look claims the ones it
        finds and drops the rest, as it always did, and keys them with that
        folder; from then on another folder leaves them be."""
        (self.dev / "AUDIOBOOKS" / "Here.m4a").write_bytes(b"x")
        index_mod.save(str(self.dev), {"entries": {
            "Here.m4a": {"itemId": "li_1", "title": "Here"},
            "Gone.m4a": {"itemId": "li_2", "title": "Gone"}}})
        device_mod.scan(str(self.dev), "AUDIOBOOKS")
        entries = index_mod.load(str(self.dev))["entries"]
        self.assertEqual(entries, {"AUDIOBOOKS/Here.m4a": {"itemId": "li_1", "title": "Here",
                                                           "subdir": "AUDIOBOOKS"}})
        (self.dev / "Other").mkdir()
        device_mod.scan(str(self.dev), "Other")
        self.assertEqual(list(index_mod.load(str(self.dev))["entries"]), ["AUDIOBOOKS/Here.m4a"])

    def test_a_copy_records_its_books_folder(self):
        sync.pull(self.client, [ITEMS[0]], dict(self.opts, subdir="Music\\Books/"))
        rec = index_mod.load(str(self.dev))["entries"]["Music/Books/Brian Jacques - Redwall.m4a"]
        self.assertEqual(rec["subdir"], "Music/Books")

    def test_no_books_folder_set_is_the_default_one(self):
        """With no books folder given, a copy goes to AUDIOBOOKS, so its
        record says so, and a look judges only that folder's records."""
        index_mod.record(str(self.dev), "A.m4a", {"id": "li_a"}, [], "file")
        self.assertEqual(index_mod.load(str(self.dev))["entries"]["AUDIOBOOKS/A.m4a"]["subdir"],
                         "AUDIOBOOKS")
        index_mod.record(str(self.dev), "B.m4a", {"id": "li_b"}, [], "file", subdir="Old Books")
        self.assertEqual(index_mod.prune(str(self.dev), set()), ["AUDIOBOOKS/A.m4a"])
        self.assertEqual(list(index_mod.load(str(self.dev))["entries"]), ["Old Books/B.m4a"])

    def test_another_folders_record_is_not_this_folders_book(self):
        """A record keyed by name alone, as all were before keys held the
        folder, says its folder inside. A book of the same name in the folder
        looked at now is not the one another folder's record is of: not its
        title, not already copied, and not that item's name."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        data = index_mod.load(str(self.dev))
        rec = data["entries"].pop("AUDIOBOOKS/Brian Jacques - Redwall.m4a")
        data["entries"]["Brian Jacques - Redwall.m4a"] = dict(rec, subdir="Old Books")
        index_mod.save(str(self.dev), data)
        entry = device_mod.scan(str(self.dev), "AUDIOBOOKS", read_tags=False)[0]
        self.assertEqual((entry["source"], entry["itemId"]), ("name", None))
        self.assertIsNone(sync.already_on_device(self.opts, ITEMS[0]))
        self.assertEqual(sync.taken_names(str(self.dev), self.dev / "AUDIOBOOKS", "AUDIOBOOKS"),
                         {"Brian Jacques - Redwall": None})
        # A record from before folders were recorded still counts, and so
        # does one of this folder under another case, as FAT takes it.
        for folder in (None, "audiobooks"):
            rec = data["entries"]["Brian Jacques - Redwall.m4a"]
            rec.pop("subdir", None)
            if folder:
                rec["subdir"] = folder
            index_mod.save(str(self.dev), data)
            self.assertEqual(sync.already_on_device(self.opts, ITEMS[0]),
                             "Brian Jacques - Redwall.m4a")

    def test_a_record_with_an_odd_id_or_time_does_not_fail_the_status(self):
        """The index is the player's own file. An id that is a list could not
        be looked up and a time that is text could not be compared, and
        either one failed the whole status, every book with it."""
        books = self.dev / "AUDIOBOOKS"
        for n in ("A.m4a", "B.m4a", "C.m4a", "D.m4a"):
            (books / n).write_bytes(b"x")
        index_mod.save(str(self.dev), {"entries": {
            "A.m4a": {"itemId": ["li_1"], "title": "A", "itemUpdatedAt": True},
            "B.m4a": {"itemId": "li_1", "title": "B", "itemUpdatedAt": "x"},
            "C.m4a": {"itemId": "", "title": "C", "itemUpdatedAt": [5]},
            "D.m4a": {"itemId": 7, "title": "D", "itemUpdatedAt": 5.5}}})
        entries = device_mod.scan(str(self.dev), "AUDIOBOOKS", read_tags=False)
        self.assertEqual([(e["itemId"], e["itemUpdatedAt"]) for e in entries],
                         [(None, 0), ("li_1", 0), (None, 0), (None, 5.5)])
        st = device_mod.status(str(self.dev), "AUDIOBOOKS",
                               [dict(ITEMS[0], updatedAt=9)], read_tags=False)
        self.assertEqual([(b["name"], b["stale"]) for b in st["both"]], [("B.m4a", False)])

    def test_non_audio_clutter_is_ignored(self):
        (self.dev / "AUDIOBOOKS" / "player.db").write_bytes(b"x")
        (self.dev / "AUDIOBOOKS" / "cover.jpg").write_bytes(b"x")
        self.assertEqual(device_mod.scan(str(self.dev), "AUDIOBOOKS"), [])

    def test_multi_file_book_titled_from_the_folder(self):
        d = self.dev / "AUDIOBOOKS" / "Big Book"
        d.mkdir()
        for i in (1, 2):
            (d / f"{i:03d}.m4a").write_bytes(mp4(f"Part {i}", "Some Author"))
        entry = device_mod.scan(str(self.dev), "AUDIOBOOKS")[0]
        self.assertEqual(entry["title"], "Big Book")
        self.assertEqual(entry["files"], 2)

    def test_hidden_files_inside_a_book_folder_are_not_its_tracks(self):
        """macOS leaves an AppleDouble "._01.m4a" beside each file it copies
        to a FAT card, and a stopped copy can leave its part folder. Both end
        in an audio suffix; counted as tracks they were uploaded on push and,
        sorting first, read for the book's tags."""
        d = self.dev / "AUDIOBOOKS" / "Big Book"
        (d / ".absh-part-x").mkdir(parents=True)
        (d / "01.m4a").write_bytes(mp4("Part 1", "Some Author"))
        (d / "._01.m4a").write_bytes(b"\x00\x05\x16\x07AppleDouble")
        (d / ".absh-part-x" / "02.m4a").write_bytes(b"half a file")
        entry = device_mod.scan(str(self.dev), "AUDIOBOOKS")[0]
        self.assertEqual([Path(p).name for p in entry["paths"]], ["01.m4a"])
        self.assertEqual((entry["files"], entry["author"]), (1, "Some Author"))
        self.assertEqual(entry["bytes"], (d / "01.m4a").stat().st_size)


class TestIndexWrites(DeviceBase):
    """On Windows a virus scanner looking at the index it just saw change
    holds it open, and the swap that saves it fails for a moment. Given up
    at once, the record was lost without a word and the book was copied
    again in full next time."""

    def test_a_held_index_is_retried(self):
        real = os.replace
        calls = []

        def replace(src, dst, *a, **kw):
            calls.append(dst)
            if len(calls) < 3:
                raise PermissionError(13, "The process cannot access the file")
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "replace", replace), \
                mock.patch.object(atomic.time, "sleep"):
            self.assertTrue(index_mod.save(str(self.dev), {"entries": {"A.m4a": {}}}))
        self.assertEqual(len(calls), 3)
        self.assertEqual(list(index_mod.load(str(self.dev))["entries"]), ["A.m4a"])
        self.assertEqual([p.name for p in (self.dev / ".absh").iterdir()], ["index.json"])

    def test_an_index_that_cannot_be_saved_is_a_note_on_the_book(self):
        real = os.replace

        def replace(src, dst, *a, **kw):
            if Path(dst).name == "index.json":
                raise PermissionError(13, "The process cannot access the file")
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "replace", replace), mock.patch.object(atomic.time, "sleep"):
            rep = sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(len(rep["notes"]), 1)
        self.assertIn("index", rep["notes"][0])
        self.assertIn("li_1", rep["noted"])
        self.assertFalse((self.dev / ".absh" / "index.json").exists())


@unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt",
                     "making a link needs an administrator on Windows")
class TestLinksOnThePlayer(DeviceBase):
    """A link in the books folder is not a book. Followed, one to a file
    elsewhere - ~/.config/absh/config.json, say - was listed as a track,
    read for tags and uploaded by push."""

    def setUp(self):
        super().setUp()
        self.books = self.dev / "AUDIOBOOKS"
        self.secret = self.tmp / "secret.mp3"
        self.secret.write_bytes(b"not the player's")
        (self.tmp / "elsewhere").mkdir()
        (self.tmp / "elsewhere" / "01.mp3").write_bytes(b"not the player's either")

    def test_links_are_not_tracks_or_books(self):
        book = self.books / "Book"
        book.mkdir()
        (book / "01.mp3").write_bytes(b"audio")
        (book / "02.mp3").symlink_to(self.secret)
        (book / "Disc 2").symlink_to(self.tmp / "elsewhere", target_is_directory=True)
        (self.books / "Linked.mp3").symlink_to(self.secret)
        (self.books / "Linked folder").symlink_to(self.tmp / "elsewhere",
                                                  target_is_directory=True)
        entries = device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual([e["name"] for e in entries], ["Book"])
        self.assertEqual([Path(p).name for p in entries[0]["paths"]], ["01.mp3"])
        self.assertEqual((entries[0]["files"], entries[0]["bytes"]), (1, 5))

    def test_push_does_not_upload_a_link(self):
        book = self.books / "Book"
        book.mkdir()
        (book / "01.mp3").symlink_to(self.secret)
        entry = {"name": "Book", "kind": "dir", "title": "Book",
                 "paths": [str(book / "01.mp3")]}
        rep = sync.push(self.client, [entry], dict(self.opts, libraryId="l", folderId="f"))
        self.assertEqual(self.client.uploads, [])
        self.assertEqual(len(rep["errors"]), 1)

    def test_a_fifo_is_not_a_track(self):
        book = self.books / "Book"
        book.mkdir()
        (book / "01.mp3").write_bytes(b"audio")
        os.mkfifo(book / "02.mp3")
        os.mkfifo(self.books / "Pipe.mp3")
        entries = device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual([e["name"] for e in entries], ["Book"])
        self.assertEqual(entries[0]["files"], 1)


def _link(link, target):
    """Make `link` lead to `target`, or skip: Windows lets an account make a
    symlink only with Developer Mode on or as an administrator, and os.symlink
    raises there otherwise. Where it can be made, the test must hold."""
    if not hasattr(os, "symlink"):
        raise unittest.SkipTest("this Python has no os.symlink")
    try:
        os.symlink(target, link, target_is_directory=Path(target).is_dir())
    except (OSError, NotImplementedError) as e:
        raise unittest.SkipTest(f"this account may not make symlinks here ({e})")


def _dir_link(link, target, kind):
    """Make folder `link` lead to folder `target` as a Windows junction or a
    POSIX symlink, or skip where that kind cannot be made here. A junction
    needs no privilege, so any Windows account can leave one on a player."""
    if kind == "junction":
        if os.name != "nt":
            raise unittest.SkipTest("junctions exist only on Windows")
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        if os.name == "nt" or not hasattr(os, "symlink"):
            raise unittest.SkipTest("a folder symlink needs an administrator on Windows")
        os.symlink(target, link, target_is_directory=True)


class TestLinkedFolderInsideABook(DeviceBase):
    """A linked folder inside a book is not walked into. os.walk's
    followlinks=False does not stop at a Windows junction, so a book's size
    counted whatever the junction led to, and remove reported those bytes as
    freed though rmtree left them where they were."""

    def setUp(self):
        super().setUp()
        self.book = self.dev / "AUDIOBOOKS" / "Book"
        self.book.mkdir()
        (self.book / "01.mp3").write_bytes(b"audio")
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()
        (self.elsewhere / "02.mp3").write_bytes(b"x" * 100)

    def check(self, kind):
        _dir_link(self.book / "Disc 2", self.elsewhere, kind)
        entries = device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual([e["name"] for e in entries], ["Book"])
        self.assertEqual((entries[0]["files"], entries[0]["bytes"]), (1, 5))
        self.assertEqual([Path(p).name for p in entries[0]["paths"]], ["01.mp3"])
        rep = sync.remove(["Book"], self.opts)
        self.assertEqual((rep["removed"], rep["freed"]), (["Book"], 5))
        self.assertTrue((self.elsewhere / "02.mp3").exists())

    def test_a_junction_is_not_walked_into(self):
        self.check("junction")

    def test_a_folder_symlink_is_not_walked_into(self):
        self.check("symlink")


class TestIsLink(unittest.TestCase):
    """is_link is read from the reparse tag, not the reparse-point attribute:
    OneDrive placeholders and deduplicated files carry the attribute too, and
    are plain files that must be listed and counted."""

    def stat_of(self, tag, mode=0o100644):
        st = mock.Mock(st_mode=mode, st_file_attributes=0x400, st_reparse_tag=tag)
        with mock.patch.object(device_mod.os, "lstat", return_value=st):
            return device_mod.is_link("x")

    def test_a_symlink_or_junction_is_a_link(self):
        self.assertTrue(self.stat_of(0xA000000C))   # IO_REPARSE_TAG_SYMLINK
        self.assertTrue(self.stat_of(0xA0000003, mode=0o040755))   # MOUNT_POINT

    def test_a_cloud_placeholder_or_deduplicated_file_is_not(self):
        self.assertFalse(self.stat_of(0x9000001A))  # IO_REPARSE_TAG_CLOUD_6
        self.assertFalse(self.stat_of(0x80000013))  # IO_REPARSE_TAG_DEDUP

    def test_a_posix_stat_has_no_tag(self):
        st = os.stat_result((0o120777,) + (0,) * 9)
        with mock.patch.object(device_mod.os, "lstat", return_value=st):
            self.assertTrue(device_mod.is_link("x"))


class FileByFileClient(FakeClient):
    """Serves a book's files one at a time, as pull does with the full item."""

    def item(self, item_id):
        it = next(i for i in ITEMS if i["id"] == item_id)
        return {"id": item_id, "media": {"metadata": {"title": it["title"]}, "audioFiles": [
            {"index": 1, "ino": "1", "metadata": {"filename": "a.mp3", "relPath": "a.mp3",
                                                  "size": 9, "mtimeMs": 1}}]}}

    def open_file(self, item_id, ino, timeout=None):
        return FakeResponse(b"AUDIODATA")


class TestLinksOutOfThePlayer(DeviceBase):
    """A link on the player is never followed off it, wherever it stands:
    the books folder, a book's folder, a book's file, or .absh. A stick
    formatted ext4, HFS+ or APFS can hold one. Followed, an AUDIOBOOKS that
    led to ~ had remove delete ~/Music, and a book's name that led to a file
    elsewhere had pull write the server's bytes over it."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        (self.home / "Music").mkdir(parents=True)
        self.song = self.home / "Music" / "song.mp3"
        self.song.write_bytes(b"x" * 10)
        self.outside = self.tmp / "outside.txt"
        self.outside.write_bytes(b"SECRET-CONFIG-FILE-CONTENTS")
        self.opts = dict(self.opts, writeTags="never")

    def link_books_folder(self):
        shutil.rmtree(self.dev / "AUDIOBOOKS")
        _link(self.dev / "AUDIOBOOKS", self.home)

    def test_a_linked_books_folder_is_neither_listed_nor_removed_from(self):
        self.link_books_folder()
        with self.assertRaises(device_mod.LinkOnPlayer) as cm:
            device_mod.scan(str(self.dev), "AUDIOBOOKS")
        self.assertIn('"AUDIOBOOKS"', str(cm.exception))
        self.assertNotIn(str(self.tmp), str(cm.exception))
        with self.assertRaises(device_mod.LinkOnPlayer):
            sync.remove(["Music"], self.opts)
        self.assertTrue(self.song.exists())

    def test_a_linked_books_folder_is_not_copied_into(self):
        self.link_books_folder()
        for client in (self.client, FileByFileClient()):
            with self.assertRaises(device_mod.LinkOnPlayer):
                sync.pull(client, [ITEMS[0]], self.opts)
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), ["Music"])

    def test_the_player_list_does_not_count_a_linked_books_folder(self):
        self.link_books_folder()
        info = devices_mod.describe(self.dev)
        self.assertEqual((info["hasSubdir"], info["books"]), (False, 0))

    def test_a_books_folder_below_a_linked_folder_is_refused(self):
        _link(self.dev / "Player", self.home)
        with self.assertRaises(device_mod.LinkOnPlayer) as cm:
            sync.remove(["song.mp3"], dict(self.opts, subdir="Player/Music"))
        self.assertIn('"Player"', str(cm.exception))
        self.assertTrue(self.song.exists())

    def test_an_earlier_books_folder_that_is_a_link_is_not_taken(self):
        _link(self.dev / "Lydbker", self.home)
        self.assertEqual(device_mod.books_subdir(str(self.dev), "Lydbøker"), "Lydbøker")

    def test_a_linked_book_file_is_not_written_through(self):
        _link(self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.mp3", self.outside)
        rep = sync.pull(FileByFileClient(), [ITEMS[0]], self.opts)
        self.assertEqual(self.outside.read_bytes(), b"SECRET-CONFIG-FILE-CONTENTS")
        self.assertEqual((rep["copied"], rep["updated"]), (0, 0))
        self.assertIn("is a link", rep["errors"][0])

    def test_a_linked_book_file_is_not_written_through_when_forced(self):
        # The whole-book download, forced: only the sectors that differ are
        # written, in place, and that opened the link's target.
        _link(self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a", self.outside)
        rep = sync.pull(self.client, [ITEMS[0]], dict(self.opts, force=True))
        self.assertEqual(self.outside.read_bytes(), b"SECRET-CONFIG-FILE-CONTENTS")
        self.assertIn("is a link", rep["errors"][0])

    def test_a_linked_book_folder_is_not_copied_into(self):
        two = {"id": "li_1", "media": {"metadata": {"title": "Redwall"}, "audioFiles": [
            {"index": i, "ino": str(i), "metadata": {"filename": f"{i}.mp3", "relPath": f"{i}.mp3",
                                                     "size": 9, "mtimeMs": 1}}
            for i in (1, 2)]}}

        class TwoFiles(FileByFileClient):
            def item(self, item_id):
                return two
        _link(self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall", self.home / "Music")
        rep = sync.pull(TwoFiles(), [ITEMS[0]], self.opts)
        self.assertIn("is a link", rep["errors"][0])
        self.assertEqual(sorted(p.name for p in (self.home / "Music").iterdir()), ["song.mp3"])
        # Nor removed: the link alone would go, but it is refused all the same.
        rep = sync.remove(["Brian Jacques - Redwall"], self.opts)
        self.assertEqual(rep["removed"], [])
        self.assertTrue(self.song.exists())

    def test_a_linked_index_folder_is_neither_read_nor_written(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "index.json").write_text(json.dumps(
            {"entries": {"Brian Jacques - Redwall.m4a": {"itemId": "li_1"}}}))
        _link(self.dev / ".absh", elsewhere)
        self.assertEqual(index_mod.load(str(self.dev))["entries"], {})
        self.assertFalse(index_mod.record(str(self.dev), "X", {"id": "li_9"}, [], "file"))
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["index.json"])
        self.assertNotIn("X", (elsewhere / "index.json").read_text())


class TestUnplugged(DeviceBase):
    """A player unplugged mid-copy: nothing half-written under a real name,
    the rest of the run reported rather than failed, and a cut-off book
    carried on from where it stopped."""

    def zipped(self, *names):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n in names:
                z.writestr(n, b"audio " + n.encode())
        return buf.getvalue()

    def test_a_copy_cut_off_leaves_nothing_under_the_books_name(self):
        real = shutil.copyfileobj
        dev = str(self.dev)
        def half_then_fail(src, out, *a):
            if not str(getattr(out, "name", "")).startswith(dev):
                return real(src, out, *a)              # the download to a temp file
            out.write(src.read(3))                     # the player, cut off
            raise OSError(5, "Input/output error")
        with mock.patch.object(sync.shutil, "copyfileobj", side_effect=half_then_fail):
            rep = sync.pull(self.client, [ITEMS[0]], self.opts)
        books = self.dev / "AUDIOBOOKS"
        self.assertEqual([p.name for p in books.iterdir()], [],
                         "a half-written file under any name")
        self.assertEqual(len(rep["errors"]), 1)
        self.assertEqual(rep["interrupted"], [])
        self.assertIs(shutil.copyfileobj, real)

    def test_the_player_going_away_stops_the_run_and_says_what_is_left(self):
        dev = self.dev
        class Unplugs(FakeClient):
            def open_download(self, item_id, timeout=None):
                if item_id == "li_2":
                    shutil.rmtree(dev)            # pulled out while this one downloads
                return super().open_download(item_id, timeout)
        client = Unplugs(self.client.bodies)
        third = {**ITEMS[0], "id": "li_3", "title": "Mossflower"}
        client.bodies["li_3"] = client.bodies["li_1"]
        rep = sync.pull(client, [ITEMS[0], ITEMS[1], third], self.opts)
        self.assertEqual(rep["books"], 1)
        self.assertEqual(rep["interrupted"], ["li_2", "li_3"])
        self.assertEqual(rep["errors"], [], "the books not copied did not fail")
        self.assertFalse(dev.exists(), "the player's folders were made again on this disk")
        self.assertNotIn("li_3", client.downloads, "downloaded with nowhere to put it")

    def test_a_fixed_mount_point_left_behind_counts_as_gone(self):
        """With a mount point in fstab, unplugging leaves its empty folder:
        still a folder, but on the computer's own disk. The rest of the run
        and the index must not land there."""
        dev = self.dev
        real = sync.mount_of
        state = {"unplugged": False}

        def mount_of(p):
            # The folder left behind is on another filesystem than the player.
            return real(p) + 1 if state["unplugged"] else real(p)

        class Unplugs(FakeClient):
            def open_download(self, item_id, timeout=None):
                if item_id == "li_2":
                    state["unplugged"] = True
                return super().open_download(item_id, timeout)
        client = Unplugs(self.client.bodies)
        with mock.patch.object(sync, "mount_of", side_effect=mount_of):
            rep = sync.pull(client, [ITEMS[0], ITEMS[1]], self.opts)
        self.assertEqual(rep["books"], 1)
        self.assertEqual(rep["interrupted"], ["li_2"])
        self.assertEqual(rep["errors"], [])
        self.assertEqual(sorted(p.name for p in (dev / "AUDIOBOOKS").iterdir()),
                         ["Brian Jacques - Redwall.m4a"], "written after the unplug")
        self.assertEqual(list(index_mod.load(str(dev))["entries"]),
                         ["AUDIOBOOKS/Brian Jacques - Redwall.m4a"])

    def test_the_real_mount_of_is_the_folders_filesystem(self):
        self.assertEqual(sync.mount_of(str(self.dev)), os.stat(str(self.dev)).st_dev)
        self.assertIsNone(sync.mount_of(str(self.dev / "nope")))

    def test_remove_stops_when_the_mount_changes(self):
        for n in ("a.m4a", "b.m4a"):
            (self.dev / "AUDIOBOOKS" / n).write_bytes(b"x")
        real = sync.mount_of
        books = self.dev / "AUDIOBOOKS"

        def mount_of(p):
            gone = not (books / "a.m4a").exists()           # after the first removal
            return real(p) + 1 if gone else real(p)
        with mock.patch.object(sync, "mount_of", side_effect=mount_of):
            rep = sync.remove(["a.m4a", "b.m4a"], self.opts)
        self.assertEqual(rep["removed"], ["a.m4a"])
        self.assertTrue((books / "b.m4a").exists())
        self.assertEqual(len(rep["errors"]), 1)
        self.assertIn("went away", rep["errors"][0])

    def test_a_cut_off_multi_file_book_carries_on_where_it_stopped(self):
        out = self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall"
        out.mkdir()
        (out / "001 - a.m4a").write_bytes(b"audio a.m4b")       # finished before the unplug
        (out / ".absh-part-002 - b.m4a").write_bytes(b"aud")    # cut off
        client = FakeClient({"li_1": (self.zipped("a.m4b", "b.m4b", "c.m4b"),
                                      "book.zip", "application/zip")})
        rep = sync.pull(client, [ITEMS[0]], self.opts)
        self.assertEqual(sorted(p.name for p in out.iterdir()),
                         ["001 - a.m4a", "002 - b.m4a", "003 - c.m4a"],
                         "same folder, no (2), no leftover")
        self.assertEqual((rep["skipped"], rep["copied"]), (1, 2))
        self.assertEqual((out / "002 - b.m4a").read_bytes(), b"audio b.m4b")
        self.assertTrue(sync.already_on_device(self.opts, ITEMS[0]))

    def test_the_cli_says_so_and_fails(self):
        rep = sync.Report()
        rep["interrupted"] = ["li_2"]
        with mock.patch("builtins.print") as p:
            self.assertEqual(cli.show_report(rep, "pull"), 1)
        self.assertIn("player went away", " ".join(str(c) for c in p.call_args_list))


class TestMultiFileDownload(DeviceBase):
    """Audiobookshelf returns a zip when a book is more than one file."""

    def zipped(self, *names):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n in names:
                z.writestr(n, b"audio")
            z.writestr("cover.jpg", b"not audio")
        return buf.getvalue()

    def test_zip_is_expanded_numbered_and_renamed(self):
        client = FakeClient({"li_1": (self.zipped("one.m4b", "two.m4b"),
                                      "book.zip", "application/zip")})
        rep = sync.pull(client, [ITEMS[0]], self.opts)
        out = self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall"
        self.assertEqual(rep["copied"], 2)
        self.assertEqual(sorted(p.suffix for p in out.iterdir()), [".m4a", ".m4a"])
        self.assertTrue(all(p.name[:3].isdigit() for p in out.iterdir()),
                        "parts must sort in order on the player")

    def test_long_names_leave_room_under_rockboxs_path_limit(self):
        item = dict(ITEMS[0], title="A Title That Goes On " * 8)
        long_part = "Chapter of a book with a name that keeps going " * 4
        client = FakeClient({"li_1": (self.zipped(long_part + "1.m4b", long_part + "2.m4b"),
                                      "book.zip", "application/zip")})
        sync.pull(client, [item], self.opts)
        parts = list((self.dev / "AUDIOBOOKS").glob("*/*.m4a"))
        self.assertEqual(len(parts), 2)
        for p in parts:
            # As Rockbox sees it: /<microSD1>/AUDIOBOOKS/<book>/<part>
            self.assertLess(len("/<microSD1>/" + str(p.relative_to(self.dev))), 200)
            self.assertLessEqual(len(p.name), naming.MAX_NAME)

    def test_the_cover_is_not_treated_as_a_track(self):
        client = FakeClient({"li_1": (self.zipped("one.m4b"), "book.zip", "application/zip")})
        sync.pull(client, [ITEMS[0]], self.opts)
        out = self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall"
        self.assertEqual([p.suffix for p in out.iterdir()], [".m4a"])

    def test_a_zip_with_no_audio_is_an_error_not_an_empty_book(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("readme.txt", b"nothing here")
        client = FakeClient({"li_1": (buf.getvalue(), "b.zip", "application/zip")})
        rep = sync.pull(client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertIn("no audio files", rep["errors"][0])

    def test_the_download_name_is_read_as_rfc_6266_says(self):
        """filename* (RFC 5987) is decoded and wins over the plain fallback,
        which Audiobookshelf fills with "?" for anything not ASCII."""
        name = sync._download_name
        self.assertEqual(name('attachment; filename="Redwall.m4b"'), "Redwall.m4b")
        self.assertEqual(name("attachment; filename=\"Caf? .m4b\"; "
                              "filename*=UTF-8''Caf%C3%A9%20.m4b"), "Caf\u00e9 .m4b")
        self.assertEqual(name("attachment; filename*=utf-8''b%2Ezip; filename=\"b.m4b\""),
                         "b.zip")
        self.assertEqual(name("attachment; filename*=iso-8859-1'en'%A3.mp3"), "\u00a3.mp3")
        self.assertEqual(name("attachment; filename=plain.mp3"), "plain.mp3")
        self.assertIsNone(name(""))
        self.assertIsNone(name("attachment"))

    def test_an_encoded_name_keeps_its_extension(self):
        client = FakeClient()
        client.open_download = lambda item_id, timeout=None: FakeResponse(
            mp4("Redwall", "Brian Jacques"),
            {"Content-Type": "audio/mp4",
             "Content-Disposition": "attachment; filename*=UTF-8''Redwall%2Em4b"})
        rep = sync.pull(client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["errors"], [])
        self.assertEqual([p.name for p in (self.dev / "AUDIOBOOKS").iterdir()],
                         ["Brian Jacques - Redwall.m4a"])

    def test_a_single_file_that_is_not_audio_fails_the_book(self):
        for disp in ('attachment; filename="notes.txt"', "attachment", ""):
            client = FakeClient()
            client.open_download = lambda item_id, timeout=None, d=disp: FakeResponse(
                b"<html>sign in</html>", {"Content-Type": "text/html", "Content-Disposition": d})
            rep = sync.pull(client, [ITEMS[0]], self.opts)
            self.assertEqual((rep["copied"], rep["books"]), (0, 0), disp)
            self.assertIn("not an audio file", rep["errors"][0])
            self.assertEqual(list((self.dev / "AUDIOBOOKS").iterdir()), [])
            self.assertEqual(index_mod.load(str(self.dev))["entries"], {})

    def test_a_download_failure_is_reported_not_raised(self):
        class Broken(FakeClient):
            def open_download(self, item_id, timeout=None):
                raise AbsError("server said 500")
        rep = sync.pull(Broken(), [ITEMS[0]], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertIn("500", rep["errors"][0])


class TestPush(DeviceBase):
    def test_upload_restores_the_m4b_extension(self):
        self.place("scruffy_name.m4a", "The Silmarillion", "J.R.R. Tolkien")
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        client = FakeClient()
        rep = sync.push(client, st["deviceOnly"],
                        dict(self.opts, libraryId="lib1", folderId="fol1"))
        self.assertEqual(rep["uploaded"], 1)
        sent = client.uploads[0]
        self.assertEqual(sent["title"], "The Silmarillion")   # from the tags
        self.assertEqual(sent["author"], "J.R.R. Tolkien")    # from the tags
        self.assertEqual(sent["names"], ["scruffy_name.m4b"])  # rename undone

    def test_upload_without_a_target_is_an_error_not_a_crash(self):
        self.place("x.m4a", "Some Book", "Someone")
        st = device_mod.status(str(self.dev), "AUDIOBOOKS", ITEMS)
        rep = sync.push(FakeClient(), st["deviceOnly"], self.opts)
        self.assertEqual(rep["uploaded"], 0)
        self.assertIn("no target library", rep["errors"][0])


class TestRemove(DeviceBase):
    def test_removes_and_forgets(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        rep = sync.remove(["Brian Jacques - Redwall.m4a"], self.opts)
        self.assertEqual(rep["removed"], ["Brian Jacques - Redwall.m4a"])
        self.assertEqual(index_mod.load(str(self.dev))["entries"], {})

    def test_nothing_outside_the_device_folder_is_touched(self):
        outside = self.dev / "keepme.txt"
        outside.write_text("not in the subdir")
        sync.pull(self.client, [ITEMS[0]], self.opts)
        sync.remove(["Brian Jacques - Redwall.m4a"], self.opts)
        self.assertTrue(outside.exists())

    def test_refuses_traversal_and_absolute_paths(self):
        outside = self.tmp / "precious.txt"
        outside.write_text("keep me")
        rep = sync.remove(["../../precious.txt", str(outside)], self.opts)
        self.assertEqual(rep["removed"], [])
        self.assertTrue(outside.exists())
        self.assertEqual(len(rep["errors"]), 2)

    @unittest.skipUnless(hasattr(__import__("os"), "symlink"), "needs symlinks")
    def test_refuses_symlinks(self):
        outside = self.tmp / "precious.txt"
        outside.write_text("keep me")
        try:
            (self.dev / "AUDIOBOOKS" / "sneaky").symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted here")
        rep = sync.remove(["sneaky"], self.opts)
        self.assertEqual(rep["removed"], [])
        self.assertTrue(outside.exists())
        self.assertIn("symlink", rep["errors"][0])

    def test_partial_success(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        rep = sync.remove(["Brian Jacques - Redwall.m4a", "ghost"], self.opts)
        self.assertEqual(len(rep["removed"]), 1)
        self.assertEqual(len(rep["errors"]), 1)

    def test_a_failure_is_kept_by_the_name_asked_for(self):
        """The extension knows a removal by the entry's name, and the error
        line leads with that name, not the book's title: so the failure is
        kept by name too, or the page would call it removed."""
        sync.pull(self.client, [ITEMS[0]], self.opts)
        rep = sync.remove(["Brian Jacques - Redwall.m4a", "ghost", "../x"], self.opts)
        self.assertEqual(rep["removed"], ["Brian Jacques - Redwall.m4a"])
        self.assertEqual(rep["failed"], {"ghost": "not on the device",
                                         "../x": "refusing a name that is not a single entry"})
        self.assertIsNone(rep.book)



class TestTwoBooksFoldersOnOnePlayer(DeviceBase):
    """The index is the whole player's, and a player can hold books in two
    folders (AUDIOBOOKS and Kids, say) with a book of one name in each.
    Keyed by name alone, the second copy wrote over the first's record, and
    a removal from one folder dropped the other's: that book then looked
    like one this tool never copied, and was offered for upload."""

    NAME = "Brian Jacques - Redwall.m4a"

    def setUp(self):
        super().setUp()
        (self.dev / "Kids").mkdir()
        self.kids = dict(self.opts, subdir="Kids")

    def entries(self):
        return index_mod.load(str(self.dev))["entries"]

    def test_each_folder_keeps_its_own_record_of_one_name(self):
        index_mod.record(str(self.dev), "A - T", {"id": "li1"}, [], "dir", subdir="AUDIOBOOKS")
        index_mod.record(str(self.dev), "A - T", {"id": "li2"}, [], "dir", subdir="Kids")
        self.assertEqual({k: (v["itemId"], v["subdir"]) for k, v in self.entries().items()},
                         {"AUDIOBOOKS/A - T": ("li1", "AUDIOBOOKS"), "Kids/A - T": ("li2", "Kids")})

    def test_a_copy_to_each_folder_is_each_folders_book(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        sync.pull(self.client, [ITEMS[0]], self.kids)
        self.assertEqual(sorted(self.entries()), [f"AUDIOBOOKS/{self.NAME}", f"Kids/{self.NAME}"])
        for folder in ("AUDIOBOOKS", "Kids"):
            [entry] = device_mod.scan(str(self.dev), folder, read_tags=False)
            self.assertEqual((entry["source"], entry["itemId"]), ("index", "li_1"))
        self.assertEqual(sync.pull(self.client, [ITEMS[0]], self.kids)["skipped"], 1)

    def test_a_removal_from_one_folder_leaves_the_others_record(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        sync.pull(self.client, [ITEMS[0]], self.kids)
        self.assertEqual(sync.remove([self.NAME], self.kids)["removed"], [self.NAME])
        self.assertEqual(list(self.entries()), [f"AUDIOBOOKS/{self.NAME}"])
        self.assertEqual(sync.already_on_device(self.opts, ITEMS[0]), self.NAME)

    def test_a_look_at_one_folder_prunes_only_its_own(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        sync.pull(self.client, [ITEMS[0]], self.kids)
        (self.dev / "Kids" / self.NAME).unlink()
        device_mod.scan(str(self.dev), "Kids")
        self.assertEqual(list(self.entries()), [f"AUDIOBOOKS/{self.NAME}"])

    def test_the_folder_in_a_key_is_matched_as_the_player_matches_it(self):
        """FAT and exFAT take "audiobooks" for "AUDIOBOOKS": a record keyed
        under one is the other's, and a copy writes over it rather than
        leaving two records of one book."""
        index_mod.save(str(self.dev), {"entries": {
            f"audiobooks/{self.NAME}": {"itemId": "li_1", "subdir": "audiobooks"}}})
        (self.dev / "AUDIOBOOKS" / self.NAME).write_bytes(b"x")
        self.assertEqual(sync.already_on_device(self.opts, ITEMS[0]), self.NAME)
        index_mod.record(str(self.dev), self.NAME, {"id": "li_1"}, [], "file", subdir="AUDIOBOOKS")
        self.assertEqual(list(self.entries()), [f"AUDIOBOOKS/{self.NAME}"])

    def test_a_name_listed_decomposed_finds_and_forgets_its_record(self):
        name = "Лев Толстой - Война и мир.m4a"
        nfd = unicodedata.normalize("NFD", name)
        index_mod.record(str(self.dev), nfd, {"id": "x"}, [], "file", subdir="Kids")
        index_mod.record(str(self.dev), name, {"id": "y"}, [], "file", subdir="AUDIOBOOKS")
        self.assertEqual(sorted(self.entries()), [f"AUDIOBOOKS/{name}", f"Kids/{name}"])
        self.assertEqual(index_mod.forget(str(self.dev), [nfd], "Kids"), [f"Kids/{name}"])
        self.assertEqual(list(self.entries()), [f"AUDIOBOOKS/{name}"])

    def test_a_key_whose_folder_leads_out_is_no_record(self):
        (self.dev / "AUDIOBOOKS" / self.NAME).write_bytes(b"x")
        index_mod.save(str(self.dev), {"entries": {
            f"../{self.NAME}": {"itemId": "li_1", "subdir": "AUDIOBOOKS"}}})
        self.assertIsNone(sync.already_on_device(self.opts, ITEMS[0]))
        [entry] = device_mod.scan(str(self.dev), "AUDIOBOOKS", read_tags=False)
        self.assertEqual(entry["source"], "name")

    def test_a_record_keyed_by_name_alone_is_read_by_its_own_folder(self):
        """Records written before keys held the folder are read by the folder
        they hold, and moved under their folder on the next write."""
        (self.dev / "AUDIOBOOKS" / self.NAME).write_bytes(b"x")
        (self.dev / "Kids" / self.NAME).write_bytes(b"x")
        index_mod.save(str(self.dev), {"entries": {
            self.NAME: {"itemId": "li_1", "title": "Old", "subdir": "AUDIOBOOKS"}}})
        [here] = device_mod.scan(str(self.dev), "AUDIOBOOKS", read_tags=False)
        [there] = device_mod.scan(str(self.dev), "Kids", read_tags=False)
        self.assertEqual((here["source"], there["source"]), ("index", "name"))
        self.assertEqual(sync.already_on_device(self.opts, ITEMS[0]), self.NAME)
        self.assertIsNone(sync.already_on_device(self.kids, ITEMS[0]))
        # Nothing was written yet: the old record is where it was.
        self.assertEqual(list(self.entries()), [self.NAME])
        index_mod.record(str(self.dev), "Other.m4a", {"id": "li_2"}, [], "file", subdir="Kids")
        self.assertEqual(sorted(self.entries()), [f"AUDIOBOOKS/{self.NAME}", "Kids/Other.m4a"])
        self.assertEqual(self.entries()[f"AUDIOBOOKS/{self.NAME}"]["title"], "Old")

    def test_a_record_keyed_by_name_alone_gives_way_to_one_keyed_with_its_folder(self):
        index_mod.save(str(self.dev), {"entries": {
            self.NAME: {"itemId": "li_old", "subdir": "AUDIOBOOKS"},
            f"AUDIOBOOKS/{self.NAME}": {"itemId": "li_1", "subdir": "AUDIOBOOKS"}}})
        (self.dev / "AUDIOBOOKS" / self.NAME).write_bytes(b"x")
        [entry] = device_mod.scan(str(self.dev), "AUDIOBOOKS", read_tags=False)
        self.assertEqual(entry["itemId"], "li_1")
        index_mod.record(str(self.dev), "Other.m4a", {"id": "li_2"}, [], "file")
        self.assertEqual(sorted(self.entries()), [f"AUDIOBOOKS/{self.NAME}", "AUDIOBOOKS/Other.m4a"])
        self.assertEqual(self.entries()[f"AUDIOBOOKS/{self.NAME}"]["itemId"], "li_1")

    def test_a_record_with_no_folder_is_claimed_then_moved_under_it(self):
        (self.dev / "Kids" / self.NAME).write_bytes(b"x")
        index_mod.save(str(self.dev), {"entries": {self.NAME: {"itemId": "li_1"}}})
        device_mod.scan(str(self.dev), "Kids")
        self.assertEqual(self.entries(), {f"Kids/{self.NAME}": {"itemId": "li_1", "subdir": "Kids"}})


class TestBooksFolderOfAnEarlierVersion(DeviceBase):
    """Names once dropped every letter outside ASCII, the books folder's
    too: "Lydbøker" was made as "Lydbker". Named now, the player would look
    empty and every book would be copied again into a new folder."""

    def setUp(self):
        super().setUp()
        (self.dev / "Lydbker").mkdir()
        self.opts = dict(self.opts, subdir="Lydbøker")

    def test_the_old_folder_is_used_while_the_new_one_is_not_there(self):
        self.assertEqual(device_mod.books_subdir(str(self.dev), "Lydbøker"), "Lydbker")
        # Nothing at all left was AUDIOBOOKS.
        self.assertEqual(device_mod.books_subdir(str(self.dev), "Аудиокниги"), "AUDIOBOOKS")
        (self.dev / "Lydbøker").mkdir()
        self.assertEqual(device_mod.books_subdir(str(self.dev), "Lydbøker"), "Lydbøker")

    def test_a_setting_named_alike_both_ways_is_left_be(self):
        self.assertEqual(device_mod.books_subdir(str(self.dev), "Books"), "Books")
        self.assertEqual(device_mod.books_subdir(str(self.dev), None), None)

    def test_pull_and_remove_use_it(self):
        sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertTrue((self.dev / "Lydbker" / "Brian Jacques - Redwall.m4a").exists())
        self.assertFalse((self.dev / "Lydbøker").exists())
        rep = sync.pull(self.client, [ITEMS[0]], self.opts)
        self.assertEqual(rep["skipped"], 1)
        rep = sync.remove(["Brian Jacques - Redwall.m4a"], self.opts)
        self.assertEqual(rep["removed"], ["Brian Jacques - Redwall.m4a"])
        self.assertEqual(index_mod.load(str(self.dev))["entries"], {})

    def test_the_player_list_counts_its_books(self):
        (self.dev / "Lydbker" / "a.m4a").write_bytes(b"x")
        info = devices_mod.describe(self.dev, "Lydbøker")
        self.assertTrue(info["hasSubdir"])
        self.assertEqual(info["books"], 1)


class TestNamesListedDecomposed(DeviceBase):
    """macOS lists names decomposed (NFD) on a FAT or exFAT card; this tool
    writes and indexes them composed."""

    NAME = "Лев Толстой - Война и мир"

    def test_taken_names_are_composed(self):
        nfd = unicodedata.normalize("NFD", self.NAME)
        (self.dev / "AUDIOBOOKS" / f"{nfd}.m4a").write_bytes(b"x")
        taken = sync.taken_names(str(self.dev), self.dev / "AUDIOBOOKS", "AUDIOBOOKS")
        self.assertEqual(list(taken), [self.NAME])

    def test_a_record_is_kept_composed(self):
        nfd = unicodedata.normalize("NFD", f"{self.NAME}.m4a")
        index_mod.record(str(self.dev), nfd, {"id": "x"}, [], "file", subdir="AUDIOBOOKS")
        self.assertEqual(list(index_mod.load(str(self.dev))["entries"]),
                         [f"AUDIOBOOKS/{self.NAME}.m4a"])
        self.assertEqual(index_mod.forget(str(self.dev), [nfd]), [f"AUDIOBOOKS/{self.NAME}.m4a"])

    def test_a_disk_that_opens_either_form_gives_the_same_answers(self):
        """APFS, and Chrome's folder access on a Mac, open a composed name on
        a file listed decomposed; Linux does not. The book is reached by the
        name the player lists either way, or a Mac names it one way and
        Linux the other (the macOS runner caught exactly that)."""
        from foldfs import normalization_blind
        nfd = unicodedata.normalize("NFD", f"{self.NAME}.m4a")
        (self.dev / "AUDIOBOOKS" / nfd).write_bytes(b"x")
        index_mod.record(str(self.dev), f"{self.NAME}.m4a", {"id": "x"}, [], "file",
                         subdir="AUDIOBOOKS")
        item = {"id": "x"}
        root = self.dev / "AUDIOBOOKS"
        plain = (sync.already_on_device(self.opts, item),
                 sync.taken_names(str(self.dev), root, "AUDIOBOOKS"))
        with normalization_blind():
            self.assertTrue((root / f"{self.NAME}.m4a").exists())   # the fake works
            blind = (sync.already_on_device(self.opts, item),
                     sync.taken_names(str(self.dev), root, "AUDIOBOOKS"))
        self.assertEqual(plain, (nfd, {self.NAME: "x"}))
        self.assertEqual(blind, plain)

class TestNamesListedInAnotherCase(DeviceBase):
    """A recorded name the player lists only in another case is the file a
    case-blind card opens by it. Where a disk tells case apart and holds two
    names that fold alike, neither is picked by case alone."""

    FILES = [{"ino": "1", "relPath": "a.m4b"}]

    def folder(self, *names):
        f = self.dev / "AUDIOBOOKS" / "Book"
        f.mkdir()
        for n in names:
            (f / n).write_bytes(n.encode())
        listed = sorted(p.name for p in f.iterdir())
        if len(listed) != len(names):
            self.skipTest("this disk does not tell case apart")
        return f

    def names(self, recorded, expected=("x.m4a",)):
        rec = {"kind": "dir", "files": [{"name": recorded, "ino": "1"}]}
        return sync._names_there(self.dev / "AUDIOBOOKS", "Book", rec, self.FILES, list(expected))

    def test_the_one_listed_in_another_case_is_the_recorded_file(self):
        self.folder("old a.m4a")
        self.assertEqual(self.names("Old A.m4a"), ["old a.m4a"])

    def test_the_recorded_spelling_wins_over_another_case_beside_it(self):
        self.folder("Old A.m4a", "old a.m4a")
        self.assertEqual(self.names("Old A.m4a"), ["Old A.m4a"])
        self.assertEqual(self.names("old a.m4a"), ["old a.m4a"])

    def test_two_that_fold_alike_are_not_picked_between(self):
        self.folder("Old A.m4a", "old a.m4a")
        self.assertEqual(self.names("OLD A.m4a"), [])
        self.assertIsNone(sync._one_folded(["Old A.m4a", "old a.m4a"], "OLD A.m4a"))


# -------------------------------------------------------------- config
class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = self.tmp / "config.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip(self):
        cfg = config_mod.load(path=self.path)
        cfg["absUrl"] = "http://x:1"
        cfg["apiKey"] = "secret"
        config_mod.save(cfg, path=self.path)
        self.assertEqual(config_mod.load(path=self.path)["absUrl"], "http://x:1")

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_key_is_never_in_a_file_others_can_read(self):
        """Owner-only from the moment the file exists, not chmodded after the
        key is in it: until then, with a usual umask, anyone on the machine
        could read it - and where chmod fails, for good."""
        import stat
        seen = []
        real_replace = os.replace

        def replace(src, dst, *a, **kw):
            seen.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst, *a, **kw)
        old = os.umask(0o022)
        try:
            self.path.write_text("{}")
            os.chmod(self.path, 0o644)           # an older file others could read
            with mock.patch.object(config_mod.os, "chmod", side_effect=OSError("no")), \
                    mock.patch.object(config_mod.os, "replace", replace):
                config_mod.save({**config_mod.DEFAULTS, "apiKey": "secret"}, path=self.path)
                config_mod.update({"absUrl": "http://x"}, path=self.path)
        finally:
            os.umask(old)
        self.assertEqual(seen, [0o600, 0o600])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(config_mod.load(path=self.path)["apiKey"], "secret")
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["config.json"])

    def test_a_config_held_open_elsewhere_is_retried_briefly(self):
        """On Windows os.replace fails with PermissionError while another
        process - the other helper, an editor, a virus scanner - has the file
        open. That lasts a moment; giving up at once lost the setting."""
        real_replace = os.replace
        calls = []

        def replace(src, dst, *a, **kw):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError(13, "The process cannot access the file")
            return real_replace(src, dst, *a, **kw)
        with mock.patch.object(config_mod.os, "replace", replace), \
                mock.patch.object(atomic.time, "sleep") as sleep:
            config_mod.save({**config_mod.DEFAULTS, "absUrl": "http://x"}, path=self.path)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(config_mod.load(path=self.path)["absUrl"], "http://x")

    def test_a_config_that_stays_locked_is_an_error_and_leaves_nothing_behind(self):
        self.path.write_text(json.dumps({"absUrl": "http://old"}))
        with mock.patch.object(config_mod.os, "replace",
                               side_effect=PermissionError(13, "locked")) as rep, \
                mock.patch.object(atomic.time, "sleep") as sleep:
            with self.assertRaises(PermissionError):
                config_mod.save({**config_mod.DEFAULTS, "absUrl": "http://x"}, path=self.path)
        self.assertGreater(rep.call_count, 1)
        total = sum(c.args[0] for c in sleep.call_args_list)
        self.assertTrue(0.1 <= total <= 0.25, total)
        self.assertEqual(config_mod.load(path=self.path)["absUrl"], "http://old")
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["config.json"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_config_kept_elsewhere_by_a_symlink_is_written_there(self):
        real = self.tmp / "dotfiles" / "absh.json"
        real.parent.mkdir()
        real.write_text("{}")
        self.path.symlink_to(real)
        config_mod.save({**config_mod.DEFAULTS, "absUrl": "http://x"}, path=self.path)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(json.loads(real.read_text())["absUrl"], "http://x")

    def test_secret_is_never_printed(self):
        r = config_mod.redacted({"apiKey": "secret", "absUrl": "http://x"})
        self.assertEqual(r["apiKey"], "***")
        self.assertEqual(r["absUrl"], "http://x")

    def test_environment_overrides_the_file(self):
        config_mod.save({**config_mod.DEFAULTS, "absUrl": "http://file"}, path=self.path)
        with mock.patch.dict("os.environ", {"ABSH_ABS_URL": "http://env"}):
            self.assertEqual(config_mod.load(path=self.path)["absUrl"], "http://env")

    def test_booleans_come_back_as_booleans(self):
        with mock.patch.dict("os.environ", {"ABSH_RENAME_M4B": "false"}):
            self.assertIs(config_mod.load(path=self.path)["renameM4b"], False)

    def test_missing_names_what_to_set(self):
        gaps = config_mod.missing(dict(config_mod.DEFAULTS))
        self.assertEqual(len(gaps), 3)

    def test_unreadable_file_falls_back_to_defaults(self):
        self.path.write_text("{ not json")
        self.assertEqual(config_mod.load(path=self.path)["subdir"], "AUDIOBOOKS")


# ------------------------------------------------------------- devices
class TestDeviceDiscovery(unittest.TestCase):
    """Finding the player, so nobody has to remember its path."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clip = self.tmp / "CLIP"
        (self.clip / "AUDIOBOOKS").mkdir(parents=True)
        self.backup = self.tmp / "BACKUP"
        self.backup.mkdir()
        self.patch = mock.patch.object(devices_mod, "roots",
                                       lambda system=None: [self.clip, self.backup])
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_one_with_an_audiobooks_folder_sorts_first(self):
        found = devices_mod.candidates()
        self.assertEqual([d["name"] for d in found], ["CLIP", "BACKUP"])
        self.assertTrue(found[0]["hasSubdir"])
        self.assertFalse(found[1]["hasSubdir"])

    def test_a_device_we_have_synced_to_before_scores_higher(self):
        plain = devices_mod.describe(self.backup)["score"]
        (self.backup / ".absh").mkdir()
        self.assertGreater(devices_mod.describe(self.backup)["score"], plain)

    def test_the_subdir_being_looked_for_is_the_configured_one(self):
        """Someone using a different folder must still be recognised."""
        odd = self.tmp / "ODD"
        (odd / "BOOKS").mkdir(parents=True)
        with mock.patch.object(devices_mod, "roots", lambda system=None: [odd]):
            self.assertFalse(devices_mod.candidates()[0]["hasSubdir"])
            self.assertTrue(devices_mod.candidates(subdir="BOOKS")[0]["hasSubdir"])

    def test_resolve_accepts_a_bare_volume_name(self):
        self.assertEqual(devices_mod.resolve("CLIP"), str(self.clip))
        self.assertEqual(devices_mod.resolve("clip"), str(self.clip), "case insensitive")

    def test_resolve_passes_an_existing_path_through(self):
        self.assertEqual(devices_mod.resolve(str(self.backup)), str(self.backup))

    def test_resolve_returns_nothing_for_a_name_that_is_not_mounted(self):
        self.assertIsNone(devices_mod.resolve("NOT_PLUGGED_IN"))
        self.assertIsNone(devices_mod.resolve(""))

    def test_reports_free_space(self):
        self.assertGreater(devices_mod.describe(self.clip)["free"], 0)

    def test_looking_for_audio_stops_early_on_a_big_volume(self):
        """A backup disk or a network share holds no audio near the top, and
        walking all of it took minutes while every other request waited."""
        big = self.tmp / "BIG"
        deep = big / "a" / "b" / "c" / "d"
        deep.mkdir(parents=True)
        (deep / "buried.mp3").write_bytes(b"x")          # below the depth looked at
        for i in range(devices_mod.WALK_ENTRIES + 50):
            (big / f"photo{i:05d}.jpg").write_bytes(b"")
        self.assertEqual(devices_mod._audio_count(big, limit=1), 0)
        top = self.tmp / "TOP"
        top.mkdir()
        (top / "book.m4a").write_bytes(b"x")
        self.assertEqual(devices_mod._audio_count(top, limit=1), 1)

    def test_a_volume_that_does_not_answer_is_listed_as_slow_not_waited_on(self):
        import threading, time
        release = threading.Event()
        real = devices_mod.describe

        def describe(p, subdir="AUDIOBOOKS"):
            if p == self.backup:
                release.wait(10)                          # a dead network mount
            return real(p, subdir)
        try:
            with mock.patch.object(devices_mod, "describe", describe):
                t0 = time.monotonic()
                found = devices_mod.candidates(budget=0.5)
                took = time.monotonic() - t0
        finally:
            release.set()
        self.assertLess(took, 3)
        by = {d["name"]: d for d in found}
        self.assertTrue(by["BACKUP"]["slow"])
        self.assertTrue(by["CLIP"]["hasSubdir"])
        self.assertEqual(found[0]["name"], "CLIP", "a slow volume sorts last")

    def test_probing_a_vanished_volume_does_not_raise(self):
        gone = devices_mod.describe(self.tmp / "unplugged")
        self.assertEqual(gone["total"], 0)
        self.assertEqual(gone["score"], 0)


class TestPlatformRoots(unittest.TestCase):
    """Each OS keeps mounted volumes somewhere different."""

    def test_mac_skips_the_boot_volume(self):
        """/Volumes carries a symlink to / - offering that as a "device" would
        point sync and, worse, remove at the whole filesystem."""
        tmp = Path(tempfile.mkdtemp())
        try:
            vols = tmp / "Volumes"
            (vols / "CLIP").mkdir(parents=True)
            try:
                (vols / "Macintosh HD").symlink_to("/")
            except (OSError, NotImplementedError):
                self.skipTest("symlinks not permitted here")
            self.assertEqual([p.name for p in devices_mod._mac_roots(vols)], ["CLIP"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    MAC_MOUNT = (
        "/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)\n"
        "/dev/disk4s1 on /Volumes/SANSA CLIPZ (msdos, local, nodev, nosuid, noowners)\n"
        "//bradford@nas.local/Media on /Volumes/Media (smbfs, nodev, nosuid, mounted by bradford)\n"
        "nas:/export/books on /Volumes/Books (nfs, nodev, nosuid)\n")
    MOUNTINFO = (
        "29 1 8:2 / / rw,relatime shared:1 - ext4 /dev/sda2 rw\n"
        "88 29 8:17 / /media/me/SANSA\\040CLIPZ rw,nosuid - vfat /dev/sdb1 rw\n"
        "90 29 0:51 / /mnt/nas rw,relatime - cifs //nas/media rw,vers=3.0\n"
        "91 29 0:52 / /mnt/nfs rw - nfs4 nas:/books rw\n")

    def test_reads_filesystem_types_from_mac_mount(self):
        t = devices_mod.parse_mac_mounts(self.MAC_MOUNT)
        self.assertEqual(t["/Volumes/SANSA CLIPZ"], "msdos")
        self.assertEqual(t["/Volumes/Media"], "smbfs")
        self.assertEqual(t["/Volumes/Books"], "nfs")

    def test_reads_filesystem_types_from_linux_mountinfo(self):
        t = devices_mod.parse_mountinfo(self.MOUNTINFO)
        self.assertEqual(t["/media/me/SANSA CLIPZ"], "vfat", "\\040 is a space")
        self.assertEqual(t["/mnt/nas"], "cifs")
        self.assertEqual(t["/mnt/nfs"], "nfs4")

    def test_a_network_share_is_never_offered_as_a_player(self):
        """A share under /Volumes held the device list up for minutes, and a
        player is never one. It is left out before anything in it is read."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        vols = tmp / "Volumes"
        for name in ("SANSA CLIPZ", "Media", "MUSICSD"):
            (vols / name).mkdir(parents=True)
        share = {str(vols / "Media")}
        self.assertEqual([p.name for p in devices_mod._mac_roots(vols, network=share)],
                         ["MUSICSD", "SANSA CLIPZ"])
        types = devices_mod.parse_mac_mounts(self.MAC_MOUNT)
        self.assertEqual({p for p, fs in types.items() if fs in devices_mod.NETWORK_FS},
                         {"/Volumes/Media", "/Volumes/Books"})

    def test_linux_leaves_out_shares_mounted_under_mnt(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        (tmp / "nas").mkdir()
        (tmp / "stick").mkdir()
        # /mnt is where shares are usually mounted by hand; tmp stands in for it.
        found = devices_mod._linux_roots(network={str(tmp / "nas")}, bases=[tmp])
        self.assertIn(tmp / "stick", found)
        self.assertNotIn(tmp / "nas", found)

    def test_a_search_folder_inside_another_is_not_a_player(self):
        """/media/$USER and /media are both searched, and /media/$USER is a
        folder in /media: it was listed as a player itself."""
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        media = tmp / "media"
        (media / "me" / "PLAYER").mkdir(parents=True)
        (media / "STICK").mkdir()
        found = devices_mod._linux_roots(network=set(), bases=[media / "me", media])
        self.assertEqual(found, [media / "me" / "PLAYER", media / "STICK"])

    def test_cannot_tell_means_nothing_is_left_out(self):
        with mock.patch.object(devices_mod.subprocess, "run", side_effect=OSError("no mount")):
            self.assertEqual(devices_mod.network_mounts("darwin"), set())
        self.assertEqual(devices_mod.network_mounts("win32"), set())

    def test_mac_handles_no_volumes_directory(self):
        self.assertEqual(devices_mod._mac_roots("/definitely/not/here"), [])

    def test_unknown_platform_falls_back_to_the_linux_layout(self):
        with mock.patch.object(devices_mod, "_linux_roots", lambda: ["sentinel"]):
            self.assertEqual(devices_mod.roots("freebsd13"), ["sentinel"])


class TestDeviceRootsOverride(unittest.TestCase):
    """ABSH_DEVICE_ROOTS replaces the per-OS search, for players mounted
    somewhere the desktop conventions do not cover."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "one").mkdir()
        (self.tmp / "two").mkdir()

    def test_it_replaces_the_platform_search(self):
        with mock.patch.dict(os.environ, {"ABSH_DEVICE_ROOTS": str(self.tmp / "one")}):
            self.assertEqual(devices_mod.roots(), [self.tmp / "one"])

    def test_several_roots_split_on_the_path_separator(self):
        val = os.pathsep.join([str(self.tmp / "one"), str(self.tmp / "two")])
        with mock.patch.dict(os.environ, {"ABSH_DEVICE_ROOTS": val}):
            self.assertEqual(devices_mod.roots(),
                             [self.tmp / "one", self.tmp / "two"])

    def test_paths_that_do_not_exist_are_dropped(self):
        val = os.pathsep.join([str(self.tmp / "one"), str(self.tmp / "nope")])
        with mock.patch.dict(os.environ, {"ABSH_DEVICE_ROOTS": val}):
            self.assertEqual(devices_mod.roots(), [self.tmp / "one"])

    def test_naming_a_root_that_is_gone_returns_nothing_not_the_platform_list(self):
        # Otherwise pulling the device out silently falls back to /media and
        # offers something else as "the player".
        with mock.patch.dict(os.environ, {"ABSH_DEVICE_ROOTS": str(self.tmp / "nope")}):
            self.assertEqual(devices_mod.roots(), [])

    def test_unset_leaves_the_platform_search_alone(self):
        env = dict(os.environ)
        env.pop("ABSH_DEVICE_ROOTS", None)
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(devices_mod, "_linux_roots",
                                   lambda: ["sentinel"]):
                self.assertEqual(devices_mod.roots("linux"), ["sentinel"])


# ----------------------------------------------------------------- tui
class TestTuiWithoutCurses(unittest.TestCase):
    """Windows Python ships no _curses. That must cost you the picker and
    nothing else - importing absh.tui, and so the whole CLI, has to survive
    it, and `absh tui` has to say what to install instead of tracebacking."""

    def _import_without_curses(self):
        real = builtins.__import__

        def fake(name, *a, **k):
            if name in ("curses", "_curses") or name.startswith("curses."):
                raise ImportError("no _curses (simulated Windows)")
            return real(name, *a, **k)

        saved = {k: v for k, v in sys.modules.items()
                 if k == "absh.tui" or k.startswith("curses")}
        for k in saved:
            del sys.modules[k]
        builtins.__import__ = fake
        try:
            return importlib.import_module("absh.tui")
        finally:
            builtins.__import__ = real
            del sys.modules["absh.tui"]
            sys.modules.update(saved)

    def test_the_module_still_imports(self):
        mod = self._import_without_curses()
        self.assertIsNone(mod.curses)

    def test_the_row_model_still_works(self):
        mod = self._import_without_curses()
        rows = mod.build_rows({"both": [], "serverOnly": [
            {"id": "li_1", "title": "Holes", "author": "Sachar", "size": 1}],
            "deviceOnly": []})
        self.assertEqual([r["title"] for r in rows], ["Holes"])

    def test_run_explains_itself_instead_of_tracebacking(self):
        mod = self._import_without_curses()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.run({"absUrl": "http://x", "apiKey": "k"})
        self.assertEqual(rc, 1)
        self.assertIn("windows-curses", buf.getvalue())


class TestTuiModel(unittest.TestCase):
    STATUS = {
        "both": [{"itemId": "li_1", "name": "A.m4a", "title": "Redwall",
                  "author": "Brian Jacques", "bytes": 100}],
        "serverOnly": [{"id": "li_2", "title": "Holes", "author": "Louis Sachar", "size": 200}],
        "deviceOnly": [{"name": "rip.m4a", "title": "Silmarillion",
                        "author": "Tolkien", "bytes": 400}],
        "free": {"free": 1000},
    }

    def test_actionable_rows_come_first(self):
        kinds = [r["kind"] for r in build_rows(self.STATUS)]
        self.assertEqual(kinds, ["server", "device", "both"])

    def test_filter_matches_the_device_filename_too(self):
        rows = build_rows(self.STATUS)
        self.assertEqual([r["title"] for r in filter_rows(rows, "rip")], ["Silmarillion"])

    def test_keys_are_unique_and_kind_aware(self):
        rows = build_rows(self.STATUS)
        self.assertEqual(len({_key(r) for r in rows}), len(rows))
        self.assertNotEqual(_key({"kind": "server", "id": "x", "name": None}),
                            _key({"kind": "both", "id": "x", "name": None}))

    def test_summary(self):
        rows = build_rows(self.STATUS)
        self.assertIn("nothing selected", summarise(rows, set()))
        self.assertIn("2 selected", summarise(rows, {_key(rows[0]), _key(rows[1])}))


class TestTuiActions(unittest.TestCase):
    """What each key does to a selection, without a terminal: the sync calls
    are stubbed and the screen refresh is skipped."""
    STATUS = {
        "both": [{"itemId": "li_1", "name": "A.m4a", "title": "Redwall",
                  "author": "Brian Jacques", "bytes": 100, "stale": True,
                  "item": {"id": "li_1"}},
                 {"itemId": "li_3", "name": "B.m4a", "title": "Mossflower",
                  "author": "Brian Jacques", "bytes": 100, "item": {"id": "li_3"}}],
        "serverOnly": [], "deviceOnly": [], "free": {},
    }

    def setUp(self):
        from absh import tui
        self.tui = tui
        self.app = tui.App({**config_mod.DEFAULTS, "absUrl": "http://x", "apiKey": "k",
                            "writeTags": "never", "libraryId": "lib"})
        self.app.rows = build_rows(self.STATUS)
        self.app.refresh = lambda: None
        for name in ("pull", "push", "remove"):
            p = mock.patch.object(tui.sync_mod, name, return_value={})
            setattr(self, name, p.start())
            self.addCleanup(p.stop)

    def select(self, *names):
        self.app.selected = {_key(r) for r in self.app.rows if r["name"] in names}

    def test_delete_removes_a_stale_book_instead_of_pulling_it(self):
        self.select("A.m4a", "B.m4a")
        self.app.act({self.tui.BOTH})
        self.pull.assert_not_called()
        self.assertEqual(sorted(self.remove.call_args[0][0]), ["A.m4a", "B.m4a"])

    def test_pull_still_refreshes_a_stale_book(self):
        self.select("A.m4a", "B.m4a")
        self.app.act({self.tui.SERVER})
        self.assertEqual(self.pull.call_args[0][1], [{"id": "li_1"}])
        self.remove.assert_not_called()

    def test_enter_never_removes(self):
        self.select("B.m4a")
        self.app.act()
        self.remove.assert_not_called()
        self.pull.assert_not_called()
        self.assertIn("d", self.app.message)

    def test_enter_pulls_a_stale_book_and_removes_nothing(self):
        self.select("A.m4a", "B.m4a")
        self.app.act()
        self.assertEqual(self.pull.call_args[0][1], [{"id": "li_1"}])
        self.remove.assert_not_called()

    def test_enter_pulls_and_pushes_a_mixed_selection(self):
        self.app.rows = build_rows({
            "both": [], "free": {},
            "serverOnly": [{"id": "li_9", "title": "Mattimeo"}],
            "deviceOnly": [{"name": "C.m4a", "title": "Outcast", "path": "/d/C.m4a"}],
        })
        self.app.selected = {_key(r) for r in self.app.rows}
        self.pull.return_value = {"copied": 1}
        self.push.return_value = {"uploaded": 1}
        self.app.cfg["folderId"] = "fold"
        self.app.act()
        self.assertEqual(self.pull.call_args[0][1], [{"id": "li_9", "title": "Mattimeo"}])
        self.assertEqual(self.push.call_args[0][1][0]["name"], "C.m4a")
        self.assertIn("copied 1", self.app.message)
        self.assertIn("uploaded 1", self.app.message)


class TestKeyOffTheCommandLine(unittest.TestCase):
    """`absh config --key KEY` leaves the key in the shell's history and in
    the process list. `--key -` reads it from stdin, and a bare `--key`
    asks for it without echoing it."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = self.tmp / "config.json"
        p = mock.patch.dict("os.environ", {"ABSH_CONFIG": str(self.cfg)})
        p.start()
        self.addCleanup(p.stop)

    def run_cli(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["config", *argv]), 0)
        self.assertNotIn("secret", out.getvalue(), "the key was printed")
        return json.loads(self.cfg.read_text()).get("apiKey")

    def test_a_dash_reads_it_from_stdin(self):
        with mock.patch("sys.stdin", io.StringIO("secret\r\n")):
            self.assertEqual(self.run_cli("--key", "-"), "secret")

    def test_no_value_asks_for_it_unechoed(self):
        with mock.patch("getpass.getpass", return_value=" secret ") as ask:
            self.assertEqual(self.run_cli("--key"), "secret")
        ask.assert_called_once()

    def test_no_value_before_another_flag_still_asks(self):
        with mock.patch("getpass.getpass", return_value="secret"):
            self.assertEqual(self.run_cli("--key", "--url", "http://x"), "secret")
        self.assertEqual(json.loads(self.cfg.read_text())["absUrl"], "http://x")

    def test_a_value_is_still_taken_as_it_is(self):
        self.assertEqual(self.run_cli("--key", "secret"), "secret")

    def test_an_empty_answer_changes_nothing(self):
        self.cfg.write_text(json.dumps({"apiKey": "kept"}))
        with mock.patch("sys.stdin", io.StringIO("")), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(["config", "--key", "-"])
        self.assertEqual(json.loads(self.cfg.read_text())["apiKey"], "kept")


class TestConfigPathIsKept(unittest.TestCase):
    """`absh --config other.json ...` writes other.json, and writes only what
    the file held plus what changed - never the environment's values."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.default = self.tmp / "default.json"
        self.other = self.tmp / "other.json"
        self.other.write_text(json.dumps({"absUrl": "http://old", "subdir": "BOOKS"}))
        env = {"ABSH_CONFIG": str(self.default), "ABSH_API_KEY": "from-env"}
        p = mock.patch.dict("os.environ", env)
        p.start()
        self.addCleanup(p.stop)

    def test_cli_config_writes_the_chosen_file_without_env_values(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = cli.main(["--config", str(self.other), "config", "--url", "http://new"])
        self.assertEqual(rc, 0)
        self.assertFalse(self.default.exists())
        data = json.loads(self.other.read_text())
        self.assertEqual(data["absUrl"], "http://new")
        self.assertEqual(data["subdir"], "BOOKS")
        self.assertNotEqual(data.get("apiKey"), "from-env")

    def test_cli_config_names_the_chosen_file(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(["--config", str(self.other), "config"])
        self.assertIn(str(self.other), buf.getvalue())

    def test_tui_settings_save_to_the_chosen_file_without_env_values(self):
        from absh import tui
        cfg = config_mod.load(path=self.other)
        app = tui.App(cfg, config_path=self.other)
        app.refresh = lambda: None
        app.cfg["subdir"] = "AUDIO"
        tui._save(app, "subdir", "folder set")
        self.assertFalse(self.default.exists())
        data = json.loads(self.other.read_text())
        self.assertEqual(data["subdir"], "AUDIO")
        self.assertEqual(data["absUrl"], "http://old")
        self.assertNotEqual(data.get("apiKey"), "from-env")

    def test_update_keeps_the_files_own_keys_and_writes_no_defaults(self):
        self.other.write_text(json.dumps({"absUrl": "http://old", "futureKey": 7}))
        config_mod.update({"subdir": "AUDIO"}, path=self.other)
        self.assertEqual(json.loads(self.other.read_text()),
                         {"absUrl": "http://old", "futureKey": 7, "subdir": "AUDIO"})

    def test_tui_tag_answer_is_remembered_in_the_chosen_file(self):
        from absh import tui
        app = tui.App(config_mod.load(path=self.other), config_path=self.other)
        app.ask = lambda label: "a"
        self.assertTrue(app.write_tags())
        self.assertFalse(self.default.exists())
        self.assertEqual(json.loads(self.other.read_text())["writeTags"], "always")


if __name__ == "__main__":
    unittest.main(verbosity=2)
