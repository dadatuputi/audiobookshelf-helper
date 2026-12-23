"""Cue sheets beside a book, for Rockbox: what they say, where they go, and
that a sheet this tool did not write is never touched.

Rockbox reads book.cue beside book.m4a when Cuesheet Support is on (builds
from 2026-10-27 on prefer chapters inside the file when it has them). The chapters come from Audiobookshelf's
expanded item, in seconds from the start of the whole book.
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from absh import config, cues, device, sync   # noqa: E402
from absh import index as index_mod            # noqa: E402
from absh.abs_api import AbsError              # noqa: E402


def chapters(*starts, length=None, titles=None):
    """Chapters starting at `starts`, each ending where the next starts."""
    ends = list(starts[1:]) + [length if length is not None else starts[-1] + 60]
    return [{"id": i, "start": s, "end": e, "title": (titles or {}).get(i, f"Part {i + 1}")}
            for i, (s, e) in enumerate(zip(starts, ends))]


def item(chaps, files, title="Mossflower"):
    """An expanded item. `files` are (relPath, duration, index)."""
    return {"id": "li_1", "media": {
        "metadata": {"title": title},
        "chapters": chaps,
        "audioFiles": [{"index": ix, "ino": str(100 + n), "duration": d,
                        "metadata": {"filename": Path(rel).name, "relPath": rel,
                                     "size": 3, "mtimeMs": 1000}}
                       for n, (rel, d, ix) in enumerate(files)]}}


class TestFormat(unittest.TestCase):
    def test_the_sheet_is_what_rockbox_was_shown_to_read(self):
        got = cues.sheet("Mossflower", "Brian Jacques - Mossflower.m4a",
                         [(0, "Opening"), (754.2, "Book One")])
        self.assertEqual(got, "\ufeff" + "\r\n".join([
            "REM made by audiobookshelf-helper",
            'TITLE "Mossflower"',
            'FILE "Brian Jacques - Mossflower.m4a" WAVE',
            "  TRACK 01 AUDIO",
            '    TITLE "Opening"',
            "    INDEX 01 00:00:00",
            "  TRACK 02 AUDIO",
            '    TITLE "Book One"',
            "    INDEX 01 12:34:15",
        ]) + "\r\n")

    def test_times_are_frames_of_a_75th_and_minutes_run_past_99(self):
        self.assertEqual(cues.index(0), "00:00:00")
        self.assertEqual(cues.index(59.995), "01:00:00")
        self.assertEqual(cues.index(7000), "116:40:00")
        # Half a frame rounds up on both sides; Python's round() would not.
        self.assertEqual(cues.index(2.5 / 75), "00:00:03")

    def test_titles_lose_double_quotes_and_stop_at_80(self):
        self.assertEqual(cues.text('He said "no"'), "He said 'no'")
        self.assertEqual(cues.text("  a\t\tb\nc  "), "a b c")
        self.assertEqual(len(cues.text("x" * 200)), 80)

    def test_more_than_98_chapters_keeps_98_spread_evenly(self):
        for n in (99, 150, 200, 1000):
            got = cues.sheet("T", "f.m4a", [(i * 10.0, f"c{i}") for i in range(n)])
            self.assertEqual(got.count("TRACK"), 98, n)
            self.assertIn('TITLE "c0"', got)
            self.assertIn(f'TITLE "c{n - 1}"', got)
        self.assertEqual(cues.picks(98), list(range(98)))
        # 99 chapters lose one, not half of them.
        self.assertEqual(len(cues.picks(99)), 98)

    def test_a_lone_surrogate_is_the_replacement_character(self):
        self.assertEqual(cues.text("a\ud800b"), "a\ufffdb")
        self.assertEqual(cues.text("\udc00"), "\ufffd")
        self.assertEqual(cues.text("\U0001f600"), "\U0001f600")
        # So the sheet encodes as UTF-8 with nothing left to replace.
        cues.sheet(cues.text("x\udfff"), "f.m4a", [(0, cues.text("\ud83d")), (1, "b")]).encode()


class TestSheets(unittest.TestCase):
    def test_a_one_file_book_gets_one_sheet_with_all_its_chapters(self):
        full = item(chapters(0, 100, 200), [("Mossflower.m4b", 260, 1)])
        got = cues.sheets(full, [("Mossflower.m4b", "Brian Jacques - Mossflower.m4a")])
        self.assertEqual(list(got), ["Brian Jacques - Mossflower.cue"])
        self.assertEqual(got["Brian Jacques - Mossflower.cue"].count("TRACK"), 3)

    def test_fewer_than_two_chapters_is_no_sheet(self):
        full = item(chapters(0), [("a.m4b", 60, 1)])
        self.assertEqual(cues.sheets(full, [("a.m4b", "a.m4a")]), {})
        self.assertEqual(cues.sheets(item([], [("a.m4b", 60, 1)]), [("a.m4b", "a.m4a")]), {})

    def test_a_missing_title_is_the_chapters_number(self):
        full = item([{"start": 0, "end": 5, "title": ""}, {"start": 5, "end": 9}],
                    [("a.m4b", 9, 1)])
        got = cues.sheets(full, [("a.m4b", "a.m4a")])["a.cue"]
        self.assertIn('TITLE "Chapter 1"', got)
        self.assertIn('TITLE "Chapter 2"', got)

    def test_chapters_across_files_are_timed_from_each_files_start(self):
        # Two files of 300 s; a chapter runs across the join.
        full = item(chapters(0, 120, 250, 400, length=600),
                    [("CD1/01.mp3", 300, 1), ("CD2/01.mp3", 300, 2)])
        got = cues.sheets(full, [("CD1/01.mp3", "001 - 01.mp3"), ("CD2/01.mp3", "002 - 01.mp3")])
        self.assertEqual(sorted(got), ["001 - 01.cue", "002 - 01.cue"])
        first, second = got["001 - 01.cue"], got["002 - 01.cue"]
        self.assertEqual(first.count("TRACK"), 3)
        # The chapter carried over starts the second file at 0.
        self.assertIn('TITLE "Part 3"\r\n    INDEX 01 00:00:00', second)
        self.assertIn('TITLE "Part 4"\r\n    INDEX 01 01:40:00', second)

    def test_files_are_placed_in_the_order_audiobookshelf_plays_them(self):
        # Sorted by name, "b" comes second; Audiobookshelf plays it first.
        full = item(chapters(0, 50, 100, 150, length=200),
                    [("a.mp3", 100, 2), ("b.mp3", 100, 1)])
        got = cues.sheets(full, [("a.mp3", "001 - a.mp3"), ("b.mp3", "002 - b.mp3")])
        self.assertIn('TITLE "Part 1"', got["002 - b.cue"])
        self.assertIn('TITLE "Part 3"', got["001 - a.cue"])

    def test_one_chapter_per_file_gives_no_sheets(self):
        full = item(chapters(0, 100, length=200), [("1.mp3", 100, 1), ("2.mp3", 100, 2)])
        self.assertEqual(cues.sheets(full, [("1.mp3", "001 - 1.mp3"), ("2.mp3", "002 - 2.mp3")]), {})

    def test_anything_unknown_about_the_files_is_no_sheets_rather_than_wrong_ones(self):
        chaps = chapters(0, 50, 150, 250, length=300)
        pairs = [("1.mp3", "001 - 1.mp3"), ("2.mp3", "002 - 2.mp3")]
        self.assertEqual(cues.sheets(item(chaps, [("1.mp3", 150, 1), ("2.mp3", None, 2)]), pairs), {})
        self.assertEqual(cues.sheets(item(chaps, [("1.mp3", 150, 1), ("3.mp3", 150, 2)]), pairs), {})
        # Chapters that run past the end of the files: the lengths are wrong.
        self.assertEqual(cues.sheets(item(chaps, [("1.mp3", 100, 1), ("2.mp3", 100, 2)]), pairs), {})

    def test_a_chapter_with_no_end_ends_where_the_next_starts(self):
        """Not at infinity: that would put it into every later file at 0."""
        chaps = [{"start": s, "title": f"c{s}"} for s in (250, 0, 100, 150, 220)]
        files = [("1.mp3", 120, 1), ("2.mp3", 120, 2), ("3.mp3", 60, 3)]
        pairs = [("1.mp3", "001 - 1.mp3"), ("2.mp3", "002 - 2.mp3"), ("3.mp3", "003 - 3.mp3")]
        full = item(chaps, files)
        full["media"]["duration"] = 300
        self.assertEqual([c[1] for c in cues.chapters_of(full)], [100, 150, 220, 250, 300])
        got = cues.sheets(full, pairs)
        self.assertEqual(sorted(got), ["001 - 1.cue", "002 - 2.cue", "003 - 3.cue"])
        self.assertNotIn("c0", got["002 - 2.cue"])
        self.assertNotIn("c0", got["003 - 3.cue"])
        self.assertNotIn("c100", got["003 - 3.cue"])
        self.assertIn('TITLE "c220"\r\n    INDEX 01 00:00:00', got["003 - 3.cue"])
        self.assertEqual(got["003 - 3.cue"].count("TRACK"), 2)
        # Without the book's length, the last one runs on.
        del full["media"]["duration"]
        self.assertEqual(cues.chapters_of(full)[-1][1], float("inf"))

    def test_more_than_98_chapters_in_a_book_of_several_files(self):
        full = item(chapters(*[i * 10 for i in range(150)], length=1500),
                    [("1.mp3", 1200, 1), ("2.mp3", 300, 2)])
        got = cues.sheets(full, [("1.mp3", "001 - 1.mp3"), ("2.mp3", "002 - 2.mp3")])
        self.assertEqual(got["001 - 1.cue"].count("TRACK"), 98)
        self.assertIn('TITLE "Part 1"', got["001 - 1.cue"])
        self.assertIn('TITLE "Part 120"', got["001 - 1.cue"])
        self.assertEqual(got["002 - 2.cue"].count("TRACK"), 30)

    def test_an_excluded_file_is_not_counted(self):
        full = item(chapters(0, 50, 150, 250, length=300),
                    [("1.mp3", 150, 1), ("x.mp3", 999, 2), ("2.mp3", 150, 3)])
        full["media"]["audioFiles"][1]["exclude"] = True
        got = cues.sheets(full, [("1.mp3", "001 - 1.mp3"), ("2.mp3", "002 - 2.mp3")])
        self.assertEqual(sorted(got), ["001 - 1.cue", "002 - 2.cue"])


class Resp:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}

    def read(self, n=-1):
        out, self.body = (self.body, b"") if n is None or n < 0 else (self.body[:n], self.body[n:])
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Server:
    """An Audiobookshelf with one book, its chapters and files."""

    def __init__(self, files, chaps):
        self.files = files                   # [(relPath, bytes, duration)]
        self.chaps = chaps
        self.fetched = []

    def item(self, item_id):
        return {"id": item_id, "media": {
            "metadata": {"title": "Mossflower"}, "chapters": self.chaps,
            "audioFiles": [{"index": n, "ino": str(n), "duration": d,
                            "metadata": {"filename": Path(rel).name, "relPath": rel,
                                         "size": len(b), "mtimeMs": 1000}}
                           for n, (rel, b, d) in enumerate(self.files, 1)]}}

    def open_file(self, item_id, ino, timeout=None):
        self.fetched.append(ino)
        return Resp(self.files[int(ino) - 1][1])


ITEM = {"id": "li_1", "title": "Mossflower", "author": "Brian Jacques"}
NAME = "Brian Jacques - Mossflower"


class DeviceCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        self.root = self.dev / "AUDIOBOOKS"
        self.root.mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": True,
                     "folderTemplate": "{author} - {title}", "writeTags": False,
                     "writeCues": True}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pull(self, server, **kw):
        rep = sync.pull(server, [ITEM], dict(self.opts, **kw))
        self.assertEqual(rep["errors"], [])
        return rep

    def rec(self, name):
        return index_mod.load(str(self.dev))["entries"][name]


class TestPull(DeviceCase):
    def one_file(self, *starts):
        return Server([("Mossflower.m4b", b"abc", 600)], chapters(*starts, length=600))

    def test_off_by_default(self):
        self.assertFalse(config.DEFAULTS["writeCues"])
        self.pull(self.one_file(0, 100), writeCues=config.DEFAULTS["writeCues"])
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [NAME + ".m4a"])
        self.assertNotIn("cues", self.rec(NAME + ".m4a"))

    def test_a_one_file_book_gets_its_sheet_beside_it(self):
        self.pull(self.one_file(0, 100, 200))
        cue = (self.root / (NAME + ".cue")).read_bytes()
        self.assertTrue(cue.startswith(b"\xef\xbb\xbfREM made by audiobookshelf-helper\r\n"))
        self.assertIn(f'FILE "{NAME}.m4a" WAVE'.encode(), cue)
        self.assertEqual(self.rec(NAME + ".m4a")["cues"], [NAME + ".cue"])

    def test_new_chapters_rewrite_it_and_none_removes_it(self):
        s = self.one_file(0, 100)
        self.pull(s)
        s.chaps = chapters(0, 100, 300, length=600)
        self.pull(s)
        self.assertEqual((self.root / (NAME + ".cue")).read_text("utf-8-sig").count("TRACK"), 3)
        self.assertEqual(s.fetched, ["1"], "the audio was fetched again for a cue sheet")
        s.chaps = chapters(0, length=600)
        self.pull(s)
        self.assertFalse((self.root / (NAME + ".cue")).exists())
        self.assertEqual(self.rec(NAME + ".m4a")["cues"], [])

    def test_a_sheet_someone_else_wrote_is_left_alone_and_said_so(self):
        theirs = self.root / (NAME + ".cue")
        # Bytes, not text: in text mode Windows would turn the \n into \r\n
        # and the comparison below would fail on the test, not the code.
        theirs.write_bytes(b"REM made by make-cues.py\r\n")
        rep = self.pull(self.one_file(0, 100))
        self.assertEqual(theirs.read_bytes(), b"REM made by make-cues.py\r\n")
        self.assertIn("did not write it", rep["notes"][0])
        self.assertEqual(self.rec(NAME + ".m4a")["cues"], [])

    def test_a_book_in_a_folder_of_its_own_gets_its_sheet_in_there(self):
        folder = self.root / NAME
        folder.mkdir()
        (folder / "001 - Mossflower.m4a").write_bytes(b"abc")
        index_mod.record(str(self.dev), NAME, ITEM, [{"name": "001 - Mossflower.m4a", "size": 3}],
                         "dir")
        self.pull(self.one_file(0, 100))
        self.assertIn('FILE "001 - Mossflower.m4a" WAVE',
                      (folder / "001 - Mossflower.cue").read_text("utf-8-sig"))
        self.assertEqual(self.rec(NAME)["cues"], ["001 - Mossflower.cue"])

    def test_a_book_in_several_files_gets_a_sheet_for_each_that_has_chapters(self):
        s = Server([("CD1.mp3", b"a", 300), ("CD2.mp3", b"b", 300)],
                   chapters(0, 100, 200, 400, 500, length=600))
        self.pull(s)
        self.assertEqual(sorted(p.name for p in (self.root / NAME).iterdir()),
                         ["001 - CD1.cue", "001 - CD1.mp3", "002 - CD2.cue", "002 - CD2.mp3"])
        self.assertIn("INDEX 01 01:40:00", (self.root / NAME / "002 - CD2.cue").read_text("utf-8-sig"))

    def test_the_sheet_does_not_change_what_is_on_the_player(self):
        self.pull(self.one_file(0, 100))
        entries = device.scan(str(self.dev), "AUDIOBOOKS")
        self.assertEqual([(e["name"], e["source"]) for e in entries], [(NAME + ".m4a", "index")])
        st = device.status(str(self.dev), "AUDIOBOOKS", [dict(ITEM, updatedAt=0)], read_tags=False)
        self.assertEqual([b["name"] for b in st["both"]], [NAME + ".m4a"])
        self.assertEqual(st["deviceOnly"], [])
        # Copied again, it is the same book in the same place - not a second one.
        self.pull(self.one_file(0, 100), force=True)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [NAME + ".cue", NAME + ".m4a"])

    def test_without_the_item_the_whole_book_download_still_gets_a_sheet(self):
        """The path a server that cannot list a book's files takes."""
        class Whole:
            def item(self, item_id):
                return Server([("Mossflower.m4b", b"abc", 600)], chapters(0, 100)).item(item_id)

            def open_download(self, item_id, timeout=None):
                return Resp(b"abc", {"Content-Type": "audio/mp4",
                                     "Content-Disposition": 'attachment; filename="Mossflower.m4b"'})
        self.pull(Whole())
        self.assertTrue((self.root / (NAME + ".cue")).is_file())

    def test_a_server_that_will_not_say_writes_no_sheet_and_the_book_is_fine(self):
        class Refuses:
            def item(self, item_id):
                raise AbsError("Audiobookshelf /api/items/li_1 responded 500")

            def open_download(self, item_id, timeout=None):
                return Resp(b"abc", {"Content-Type": "audio/mp4",
                                     "Content-Disposition": 'attachment; filename="M.m4b"'})
        rep = self.pull(Refuses())
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [NAME + ".m4a"])

    def test_a_sheet_that_cannot_be_written_is_a_note_not_a_failure(self):
        real = sync._write_whole

        def flaky(dst, fill):
            if dst.suffix == ".cue":
                raise OSError("read-only")
            return real(dst, fill)
        with mock.patch.object(sync, "_write_whole", flaky):
            rep = self.pull(self.one_file(0, 100))
        self.assertEqual(rep["copied"], 1)
        self.assertIn("no cue sheet", rep["notes"][0])
        self.assertNotIn("cues", self.rec(NAME + ".m4a"), "would not be tried again")


class TestRemove(DeviceCase):
    def test_removing_a_book_removes_its_sheet_and_nothing_else(self):
        self.pull(Server([("Mossflower.m4b", b"abc", 600)], chapters(0, 100)))
        size = (self.root / (NAME + ".cue")).stat().st_size
        (self.root / "Other.mp3").write_bytes(b"x")
        (self.root / "Other.cue").write_text("theirs", encoding="utf-8")
        rep = sync.remove([NAME + ".m4a", "Other.mp3"], self.opts)
        self.assertEqual(rep["freed"], 3 + size + 1)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["Other.cue"])

    def test_a_sheet_of_ours_for_another_file_of_the_same_name_stays(self):
        body = cues.sheet("T", "Book.mp3", [(0, "a"), (5, "b")]).encode("utf-8")
        (self.root / "Book.cue").write_bytes(body)
        (self.root / "Book.m4a").write_bytes(b"x")
        sync.remove(["Book.m4a"], self.opts)
        self.assertEqual((self.root / "Book.cue").read_bytes(), body)


class TestLeftovers(unittest.TestCase):
    """A book's file the server's copy no longer has is deleted as a
    leftover (sync._drop_leftovers). Its cue sheet would then be a list of
    chapters for nothing, and Rockbox shows it as a book of its own."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def test_a_leftovers_sheet_of_ours_goes_with_it(self):
        (self.folder / "001 - old.mp3").write_bytes(b"old")
        (self.folder / "001 - old.cue").write_bytes(
            cues.sheet("T", "001 - old.mp3", [(0, "a"), (5, "b")]).encode("utf-8"))
        (self.folder / "001 - new.m4b").write_bytes(b"new")
        sync._drop_leftovers(self.folder, {"files": [{"name": "001 - old.mp3"}]},
                             {"001 - new.m4b"})
        self.assertEqual([p.name for p in self.folder.iterdir()], ["001 - new.m4b"])

    def test_a_sheet_someone_else_wrote_stays(self):
        (self.folder / "001 - old.mp3").write_bytes(b"old")
        (self.folder / "001 - old.cue").write_text("theirs", encoding="utf-8")
        sync._drop_leftovers(self.folder, {"files": [{"name": "001 - old.mp3"}]}, set())
        self.assertEqual([p.name for p in self.folder.iterdir()], ["001 - old.cue"])

    def test_a_sheet_of_ours_for_a_kept_file_of_the_same_stem_stays(self):
        # book.mp3 gone and book.m4b kept share book.cue; the sheet names
        # the file it is for, and this one is the kept file's.
        (self.folder / "book.mp3").write_bytes(b"old")
        (self.folder / "book.m4b").write_bytes(b"new")
        body = cues.sheet("T", "book.m4b", [(0, "a"), (5, "b")]).encode("utf-8")
        (self.folder / "book.cue").write_bytes(body)
        sync._drop_leftovers(self.folder, {"files": [{"name": "book.mp3"}]}, {"book.m4b"})
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["book.cue", "book.m4b"])
        self.assertEqual((self.folder / "book.cue").read_bytes(), body)


class TestSettings(unittest.TestCase):
    def test_words_for_yes_and_no(self):
        for v in (True, "true", "on", "1", "yes"):
            self.assertTrue(config.writes_cues({"writeCues": v}), v)
        for v in (False, "", None, "false", "off", "0"):
            self.assertFalse(config.writes_cues({"writeCues": v}), v)

    def test_the_environment_can_turn_it_on(self):
        with mock.patch.dict(os.environ, {"ABSH_WRITE_CUES": "1"}):
            self.assertTrue(config.load(path="/nonexistent")["writeCues"])

    def test_the_config_flags_save_it(self):
        from absh import cli
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "config.json"
            with mock.patch.dict(os.environ, {"ABSH_CONFIG": str(path)}), \
                    mock.patch("builtins.print"):
                cli.main(["config", "--cues"])
                self.assertIs(json.loads(path.read_text())["writeCues"], True)
                cli.main(["config", "--no-cues"])
                self.assertIs(json.loads(path.read_text())["writeCues"], False)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_pull_takes_cues_for_this_run(self):
        from absh import cli
        ap = cli.build_parser()
        self.assertTrue(ap.parse_args(["pull", "--all", "--cues"]).cues)
        self.assertFalse(ap.parse_args(["pull", "--all", "--no-cues"]).cues)
        self.assertIsNone(ap.parse_args(["pull", "--all"]).cues)

    def test_turning_it_on_reaches_books_already_on_the_player(self):
        """absh pull goes over them for their chapters, without fetching audio."""
        from absh import cli
        tmp = Path(tempfile.mkdtemp())
        try:
            dev = tmp / "dev"
            (dev / "AUDIOBOOKS").mkdir(parents=True)
            s = Server([("Mossflower.m4b", b"abc", 600)], chapters(0, 100))
            s.libraries = lambda: [{"id": "lib1", "name": "Books", "mediaType": "book"}]
            s.items = lambda lib: [dict(ITEM, updatedAt=1, series="")]
            cfg = dict(config.DEFAULTS, devicePath=str(dev), absUrl="http://abs", apiKey="k",
                       libraryId="lib1")
            args = argparse.Namespace(query=[], all=True, force=False, dry_run=False, quiet=True,
                                      tags=False, cues=None, config=None)
            with mock.patch.object(cli, "client_for", lambda cfg: s), \
                    mock.patch("builtins.print"):
                cli.cmd_pull(args, cfg)
                self.assertFalse((dev / "AUDIOBOOKS" / (NAME + ".cue")).exists())
                cli.cmd_pull(args, dict(cfg, writeCues=True))
            self.assertTrue((dev / "AUDIOBOOKS" / (NAME + ".cue")).exists())
            self.assertEqual(s.fetched, ["1"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def test_a_dry_run_says_which_books_only_need_cue_sheets(self):
        from absh import cli
        tmp = Path(tempfile.mkdtemp())
        try:
            dev = tmp / "dev"
            (dev / "AUDIOBOOKS").mkdir(parents=True)
            s = Server([("Mossflower.m4b", b"abc", 600)], chapters(0, 100))
            s.libraries = lambda: [{"id": "lib1", "name": "Books", "mediaType": "book"}]
            s.items = lambda lib: [dict(ITEM, updatedAt=1, series="")]
            cfg = dict(config.DEFAULTS, devicePath=str(dev), absUrl="http://abs", apiKey="k",
                       libraryId="lib1")
            args = argparse.Namespace(query=[], all=True, force=False, dry_run=False, quiet=True,
                                      tags=False, cues=None, config=None)
            with mock.patch.object(cli, "client_for", lambda cfg: s), \
                    mock.patch("builtins.print"):
                cli.cmd_pull(args, cfg)
            args.dry_run = True
            with mock.patch.object(cli, "client_for", lambda cfg: s), \
                    mock.patch("builtins.print") as out:
                cli.cmd_pull(args, dict(cfg, writeCues=True))
            said = "\n".join(str(c.args[0]) for c in out.call_args_list if c.args)
            self.assertIn("would add cue sheets", said)
            self.assertNotIn("would update", said)
            self.assertFalse((dev / "AUDIOBOOKS" / (NAME + ".cue")).exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
