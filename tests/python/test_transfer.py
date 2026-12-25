"""Copying only what changed, and having Audiobookshelf write the tags.

Tags are written by Audiobookshelf's own Embed Metadata, on the server. The
fake server here does what that does to a file - rewrites its tag area -
and, like the real one, may not update the size and time it reports for the
file until it next scans.
"""
import argparse
import errno
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from absh import device, embed, index, sync   # noqa: E402
from absh import index as index_mod            # noqa: E402
from absh.abs_api import AbsError              # noqa: E402

AUDIO = bytes(range(256)) * 64            # 16 KB of "audio"
TAG_AREA = 4096                           # where the fake embed writes, one sector


def book_file(audio=AUDIO, tags=""):
    """A file: a fixed-size tag area, then the audio."""
    return tags.encode().ljust(TAG_AREA, b"\0") + audio


def tags_in(data):
    return data[:TAG_AREA].rstrip(b"\0").decode()


FULL = {
    "id": "li_1",
    "media": {
        "metadata": {
            "title": "Mossflower", "subtitle": "Redwall, Book 2",
            "authors": [{"id": "a1", "name": "Brian Jacques"}],
            "narrators": ["Brian Jacques", "Full Cast"],
            "series": [{"id": "s1", "name": "Redwall", "sequence": "2"},
                       {"id": "s2", "name": "Tales", "sequence": None}],
            "genres": ["Fantasy", "Children"], "publishedYear": "1988",
            "publisher": "Listening Library", "description": "Mice.",
        },
        "audioFiles": [{"index": 1, "ino": "111", "metadata": {
            "filename": "Mossflower.m4b", "relPath": "Mossflower.m4b",
            "size": 0, "mtimeMs": 1000}}],
    },
}


class TestEmbed(unittest.TestCase):
    def test_the_fingerprint_moves_with_the_details_and_only_them(self):
        a = embed.digest(FULL)
        self.assertEqual(a, embed.digest(json.loads(json.dumps(FULL))))
        moved = json.loads(json.dumps(FULL))
        moved["media"]["metadata"]["title"] = "Mattimeo"
        self.assertNotEqual(a, embed.digest(moved))

    def test_the_same_fields_audiobookshelf_embeds(self):
        self.assertEqual(embed.ffmetadata(FULL), {
            "title": "Mossflower",
            "artist": "Brian Jacques",
            "album_artist": "Brian Jacques",
            "album": "Mossflower: Redwall, Book 2",
            "genre": "Fantasy; Children",
            "date": "1988",
            "comment": "Mice.",
            "description": "Mice.",
            "composer": "Brian Jacques, Full Cast",
            "copyright": "Listening Library",
            "grouping": "Redwall #2; Tales",
        })

    def test_empty_fields_are_left_out(self):
        bare = {"media": {"metadata": {"title": "Holes", "authors": []}}}
        self.assertEqual(embed.ffmetadata(bare), {"title": "Holes", "album": "Holes"})

    def test_excluded_files_are_not_copied(self):
        full = {"media": {"audioFiles": [
            {"ino": "2", "metadata": {"filename": "b.m4b", "relPath": "b.m4b"}},
            {"ino": "1", "metadata": {"filename": "a.m4b", "relPath": "a.m4b"}},
            {"ino": "3", "exclude": True, "metadata": {"filename": "c.m4b", "relPath": "c.m4b"}}]}}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["1", "2"])


    def test_an_out_of_date_audio_entry_is_downloaded_by_its_library_file(self):
        """Seen on a real server: the audio entry kept an inode and a path the
        file no longer has, while the library files were right; asking by
        its inode is a 404, and a rescan changes nothing."""
        def lf(ino, name, kind="audio"):
            return {"ino": ino, "fileType": kind,
                    "metadata": {"filename": name, "relPath": name, "path": f"/b/{name}"}}

        def af(ino, name, path=None):
            return {"ino": ino, "metadata": {"filename": name, "relPath": name,
                                              "path": path or f"/b/{name}"}}

        # Path gone stale, name the same.
        full = {"media": {"audioFiles": [af("385", "a.m4b", "/old/a.m4b")]},
                "libraryFiles": [lf("9", "cover.jpg", "image"), lf("951", "a.m4b")]}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["951"])
        # Name and path both stale: the one audio file left is the one.
        full = {"media": {"audioFiles": [af("385", "a (old).m4b")]},
                "libraryFiles": [lf("9", "cover.jpg", "image"), lf("951", "a.m4b")]}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["951"])
        # Two parts, one stale: the match by path stands, the other pairs up.
        full = {"media": {"audioFiles": [af("1", "p1.m4b"), af("385", "p2 (old).m4b")]},
                "libraryFiles": [lf("1", "p1.m4b"), lf("22", "p2.m4b")]}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["1", "22"])
        # Nothing to pair with: its own inode, as before.
        full = {"media": {"audioFiles": [af("1", "p1.m4b"), af("2", "p2.m4b")]},
                "libraryFiles": [lf("1", "p1.m4b")]}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["1", "2"])
        # Renamed on disk: the inode is the same, every name differs. The
        # inode wins, and the size and time come from the library file.
        full = {"media": {"audioFiles": [dict(af("7", "old name.m4b"), metadata=dict(
                    af("7", "old name.m4b")["metadata"], size=10, mtimeMs=1))]},
                "libraryFiles": [dict(lf("7", "new name.m4b"), metadata=dict(
                    lf("7", "new name.m4b")["metadata"], size=20, mtimeMs=2))]}
        got = embed.audio_files(full)
        self.assertEqual([(f["ino"], f["filename"], f["size"], f["mtimeMs"], f["listed"]) for f in got],
                         [("7", "new name.m4b", 20, 2, True)])
        # Re-ripped: the disk gave p1's old inode to the new p2, so by inode
        # alone the parts would swap. The path, still right, is tried first.
        full = {"media": {"audioFiles": [af("1", "p1.mp3"), af("2", "p2.mp3")]},
                "libraryFiles": [lf("2", "p1.mp3"), lf("3", "p2.mp3")]}
        self.assertEqual([(f["filename"], f["ino"]) for f in embed.audio_files(full)],
                         [("p1.mp3", "2"), ("p2.mp3", "3")])
        # Nothing to pair with: its own inode, and not listed.
        full = {"media": {"audioFiles": [af("1", "p1.m4b"), af("2", "p2.m4b")]},
                "libraryFiles": [lf("1", "p1.m4b")]}
        self.assertEqual([(f["ino"], f["listed"]) for f in embed.audio_files(full)],
                         [("1", True), ("2", False)])
        # Two discs with the same file names and stale paths: the relative
        # path tells them apart, so the discs are not swapped.
        full = {"media": {"audioFiles": [af("1", "01.mp3", "/old/CD1/01.mp3") | {"metadata": {
                    "filename": "01.mp3", "relPath": "CD1/01.mp3", "path": "/old/CD1/01.mp3"}},
                                         {"ino": "2", "metadata": {
                    "filename": "01.mp3", "relPath": "CD2/01.mp3", "path": "/old/CD2/01.mp3"}}]},
                "libraryFiles": [{"ino": "22", "fileType": "audio", "metadata": {
                                     "filename": "01.mp3", "relPath": "CD2/01.mp3", "path": "/b/CD2/01.mp3"}},
                                 {"ino": "11", "fileType": "audio", "metadata": {
                                     "filename": "01.mp3", "relPath": "CD1/01.mp3", "path": "/b/CD1/01.mp3"}}]}
        self.assertEqual([f["ino"] for f in embed.audio_files(full)], ["11", "22"])

class Resp:
    def __init__(self, body):
        self.body = body

    def read(self, n=-1):
        out, self.body = (self.body, b"") if n is None or n < 0 else (self.body[:n], self.body[n:])
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Server:
    """Answers like Audiobookshelf, counts downloads and embeds, and embeds
    the way it does: in place, as a task that takes a moment."""

    ext = ".m4b"

    def __init__(self, files, meta=None, admin=True):
        self.files = dict(files)            # ino -> bytes
        self.mtimes = {ino: 1000 for ino in files}
        self.sizes = {ino: len(d) for ino, d in files.items()}
        self.meta = dict(FULL["media"]["metadata"], **(meta or {}))
        self.admin = admin
        self.fetched = []
        self.embeds = []
        self.busy = 0                       # polls left before the task is done

    def item(self, item_id):
        afs = [{"index": n, "ino": ino, "metadata": {
                   "filename": f"part {n}{self.ext}", "relPath": f"part {n}{self.ext}",
                   "size": self.sizes[ino], "mtimeMs": self.mtimes[ino]}}
               for n, ino in enumerate(sorted(self.files), 1)]
        return {"id": item_id, "media": {"metadata": self.meta, "audioFiles": afs}}

    def open_file(self, item_id, ino, timeout=None):
        self.fetched.append(ino)
        return Resp(self.files[ino])

    def embed_metadata(self, item_id):
        if not self.admin:
            raise AbsError("Audiobookshelf /api/tools/... responded 403", status=403)
        self.embeds.append(item_id)
        self.busy = 2
        title = self.meta["title"]
        for ino, data in self.files.items():
            # Rewritten in place. The size and time it reports stay as they
            # were until a scan - the case the copy has to cope with.
            self.files[ino] = book_file(data[TAG_AREA:], f"{title}|{sorted(self.files).index(ino) + 1}")

    def embedding(self, item_id):
        self.busy = max(0, self.busy - 1)
        return self.busy > 0

    def change(self, ino, data):
        self.files[ino] = data
        self.mtimes[ino] += 1
        self.sizes[ino] = len(data)


ITEM = {"id": "li_1", "title": "Mossflower", "author": "Brian Jacques"}


class TestPullByBytes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": True}
        patcher = mock.patch.object(sync.time, "sleep")
        self.sleeps = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pull(self, server, **kw):
        rep = sync.pull(server, [ITEM], dict(self.opts, **kw))
        self.assertEqual(rep["errors"], [])
        return rep

    def book(self):
        return self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower.m4b"

    def rec(self):
        return index_mod.load(str(self.dev))["entries"][f"AUDIOBOOKS/{self.book().name}"]

    def test_tags_are_embedded_by_audiobookshelf_then_copied(self):
        s = Server({"111": book_file()})
        rep = self.pull(s)
        self.assertEqual(s.embeds, ["li_1"])
        self.assertTrue(self.sleeps.called, "did not wait for the embed to finish")
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(tags_in(self.book().read_bytes()), "Mossflower|1")
        self.assertEqual(self.rec()["files"][0]["ino"], "111")
        self.assertEqual(self.rec()["files"][0]["tags"], embed.digest(s.item("li_1")))

    def test_without_tags_nothing_is_embedded_and_the_file_is_the_servers(self):
        s = Server({"111": book_file()})
        self.pull(s, writeTags=False)
        self.assertEqual(s.embeds, [])
        self.assertEqual(self.book().read_bytes(), book_file())
        self.assertIsNone(self.rec()["files"][0]["tags"])

    def test_nothing_changed_nothing_is_embedded_or_moved(self):
        s = Server({"111": book_file()})
        self.pull(s)
        rep = self.pull(s)
        self.assertEqual(s.embeds, ["li_1"], "embedded again for nothing")
        self.assertEqual(s.fetched, ["111"], "fetched the book again")
        self.assertEqual((rep["skipped"], rep["updated"], rep["written"]), (1, 0, 0))

    def test_new_details_embed_again_and_write_only_the_changed_sector(self):
        audio = AUDIO * 128                            # 2 MB, so blocks matter
        s = Server({"111": book_file(audio)})
        self.pull(s)
        s.meta = dict(s.meta, title="Mossflower (Redwall 2)")
        rep = self.pull(s)
        self.assertEqual(s.embeds, ["li_1", "li_1"])
        # The server did not say the file changed; it was fetched anyway.
        self.assertEqual(s.fetched, ["111", "111"])
        self.assertEqual(rep["updated"], 1)
        self.assertEqual(rep["written"], sync.SECTOR)
        self.assertEqual(tags_in(self.book().read_bytes()), "Mossflower (Redwall 2)|1")

    def test_turning_tags_on_later_embeds_and_updates_in_place(self):
        s = Server({"111": book_file()})
        self.pull(s, writeTags=False)
        rep = self.pull(s)
        self.assertEqual(s.embeds, ["li_1"])
        self.assertEqual(rep["written"], sync.SECTOR)
        self.assertEqual(tags_in(self.book().read_bytes()), "Mossflower|1")

    def test_a_key_that_is_not_an_admins_copies_without_tags_and_says_so(self):
        s = Server({"111": book_file()}, admin=False)
        rep = self.pull(s)
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(self.book().read_bytes(), book_file())
        self.assertEqual(len(rep["notes"]), 1)
        self.assertIn("admin", rep["notes"][0])
        self.assertIsNone(self.rec()["files"][0]["tags"])

    def test_a_400_for_an_embed_already_running_waits_for_it(self):
        """Audiobookshelf answers 400 "Library item is already in queue or
        processing" when the book is being embedded already: wait for that."""
        s = Server({"111": book_file()})
        real = s.embed_metadata

        def busy(item_id):
            real(item_id)
            raise AbsError("Audiobookshelf /api/tools/... responded 400. "
                           "Library item is already in queue or processing",
                           status=400, detail="Library item is already in queue or processing")
        s.embed_metadata = busy
        rep = self.pull(s)
        self.assertEqual(rep["notes"], [])
        self.assertEqual(tags_in(self.book().read_bytes()), "Mossflower|1")
        self.assertEqual(self.rec()["files"][0]["tags"], embed.digest(s.item("li_1")))

    def test_a_400_for_a_book_it_cannot_embed_copies_as_is_and_says_so(self):
        """Audiobookshelf also answers a bare 400 when the book is missing on
        the server or has no audio tracks. Nothing is queued, so polling would
        find nothing, call it done, and record tags that were never written."""
        s = Server({"111": book_file()})

        def refused(item_id):
            raise AbsError("Audiobookshelf /api/tools/... responded 400. Bad Request",
                           status=400, detail="Bad Request")
        s.embed_metadata = refused
        rep = self.pull(s)
        self.assertEqual(rep["copied"], 1)
        self.assertEqual(self.book().read_bytes(), book_file())
        self.assertEqual(len(rep["notes"]), 1, rep)
        self.assertIn("would not embed", rep["notes"][0])
        self.assertIsNone(self.rec()["files"][0]["tags"])

    def test_an_embed_that_never_finishes_gives_up_and_copies_as_is(self):
        s = Server({"111": book_file()})
        s.embedding = lambda item_id: True
        with mock.patch.object(sync, "EMBED_TIMEOUT", -1):
            rep = self.pull(s)
        self.assertEqual(rep["copied"], 1)
        self.assertIn("too long", rep["notes"][0])

    def test_a_changed_file_on_the_server_writes_only_the_blocks_that_differ(self):
        audio = bytearray(AUDIO * 128)
        s = Server({"111": book_file(bytes(audio))})
        self.pull(s, writeTags=False)
        audio[1_000_000] ^= 0xFF
        s.change("111", book_file(bytes(audio)))
        rep = self.pull(s, writeTags=False)
        self.assertEqual(s.fetched, ["111", "111"])
        self.assertEqual(rep["updated"], 1)
        self.assertEqual(rep["written"], sync.SECTOR)
        self.assertEqual(self.book().read_bytes(), book_file(bytes(audio)))

    def test_a_forced_copy_of_the_same_book_writes_nothing(self):
        s = Server({"111": book_file()})
        self.pull(s)
        rep = self.pull(s, force=True)
        self.assertEqual(s.fetched, ["111", "111"])
        self.assertEqual(s.embeds, ["li_1"])
        self.assertEqual(rep["written"], 0)
        self.assertEqual(rep["wrote"], {"li_1": 0})

    def test_a_forced_copy_repairs_a_damaged_file_in_place(self):
        s = Server({"111": book_file()})
        self.pull(s)
        good = self.book().read_bytes()
        bad = bytearray(good)
        bad[-100] ^= 0xFF
        self.book().write_bytes(bytes(bad))
        rep = self.pull(s, force=True)
        self.assertEqual(self.book().read_bytes(), good)
        self.assertEqual(rep["written"], sync.SECTOR)
        self.assertEqual(rep["wrote"], {"li_1": sync.SECTOR})

    def test_a_book_in_parts_moves_only_the_part_that_changed(self):
        s = Server({"1": book_file(), "2": book_file(AUDIO[::-1]), "3": book_file()})
        rep = self.pull(s, writeTags=False)
        self.assertEqual(rep["copied"], 3)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        names = sorted(p.name for p in folder.iterdir())
        self.assertEqual(names, ["001 - part 1.m4b", "002 - part 2.m4b", "003 - part 3.m4b"])
        s.change("2", book_file(AUDIO))
        rep = self.pull(s, writeTags=False)
        self.assertEqual(s.fetched, ["1", "2", "3", "2"])
        self.assertEqual(rep["updated"], 1)
        self.assertEqual((folder / names[1]).read_bytes(), book_file(AUDIO))

    def test_each_part_carries_its_own_track_number(self):
        s = Server({"1": book_file(), "2": book_file()})
        self.pull(s)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        self.assertEqual([tags_in(p.read_bytes()) for p in sorted(folder.iterdir())],
                         ["Mossflower|1", "Mossflower|2"])

    def test_a_book_copied_before_files_were_tracked_is_not_fetched_again(self):
        s = Server({"111": book_file()})
        self.book().write_bytes(book_file())
        index_mod.record(str(self.dev), self.book().name, ITEM,
                         [{"name": self.book().name, "size": len(book_file())}], "file", ".m4b")
        rep = self.pull(s, writeTags=False)
        self.assertEqual(s.fetched, [])
        self.assertEqual(rep["skipped"], 1)
        self.assertEqual(self.rec()["files"][0]["ino"], "111")

    def test_a_file_is_fetched_by_the_inode_the_server_downloads_it_by(self):
        """Audiobookshelf finds a file to download among the item's files,
        and the inode on its audio entry can be out of date: asking for
        that one is a 404."""
        class Stale(Server):
            def item(self, item_id):
                full = super().item(item_id)
                full["libraryFiles"] = []
                for af in full["media"]["audioFiles"]:
                    af["metadata"]["path"] = "/books/" + af["metadata"]["relPath"]
                    full["libraryFiles"].append({"ino": af["ino"], "metadata": dict(af["metadata"])})
                    af["ino"] = "999" + af["ino"]          # what a replaced file left behind
                return full

            def open_file(self, item_id, ino, timeout=None):
                if ino not in self.files:
                    raise AbsError("Audiobookshelf ... responded 404 - Not Found", status=404)
                return super().open_file(item_id, ino, timeout)

        s = Stale({"111": book_file()})
        self.pull(s, writeTags=False)
        self.assertEqual(s.fetched, ["111"])
        self.assertEqual(self.book().read_bytes(), book_file())

    def test_a_failure_is_said_by_book_when_two_share_a_title(self):
        """Two editions of a book can share a title, so "<title>: why" alone
        would mark both failed when one did."""
        class OneFails(Server):
            def open_file(self, item_id, ino, timeout=None):
                if item_id == "li_2":
                    raise AbsError("Audiobookshelf ... responded 404 - Not Found", status=404)
                return super().open_file(item_id, ino, timeout)

        other = dict(ITEM, id="li_2", narrator="Full Cast")
        rep = sync.pull(OneFails({"111": book_file()}), [ITEM, other], dict(self.opts, writeTags=False))
        self.assertEqual(list(rep["failed"]), ["li_2"])
        self.assertIn("404", rep["failed"]["li_2"])
        self.assertFalse(rep["failed"]["li_2"].startswith("Mossflower"))
        self.assertEqual(len(rep["errors"]), 1)

    def test_a_404_on_a_listed_file_says_to_rescan(self):
        """Every inode asked for comes from the server's own list of the
        book's files; a 404 on one of those means the list is not the disk,
        and only the server can mend that. One asked for by the audio
        entry's own inode, with no library file to match, gets no such hint."""
        class Listed(Server):
            def item(self, item_id):
                full = super().item(item_id)
                full["libraryFiles"] = [{"ino": af["ino"], "fileType": "audio",
                                         "metadata": dict(af["metadata"], path="/b/" + af["metadata"]["relPath"])}
                                        for af in full["media"]["audioFiles"]]
                return full

            def open_file(self, item_id, ino, timeout=None):
                raise AbsError("Audiobookshelf ... responded 404 - Not Found", status=404)

        rep = sync.pull(Listed({"111": book_file()}), [ITEM], dict(self.opts, writeTags=False))
        self.assertIn("Re-Scan", rep["errors"][0])

        class Unlisted(Listed):
            def item(self, item_id):
                full = super().item(item_id)
                full["libraryFiles"] = []
                return full

        rep = sync.pull(Unlisted({"111": book_file()}), [ITEM], dict(self.opts, writeTags=False))
        self.assertNotIn("Re-Scan", rep["errors"][0])
        self.assertIn("404", rep["errors"][0])

    def legacy_folder(self, inner):
        """A one-file book as older versions copied it: Audiobookshelf's
        download is a zip when the book's folder holds a cover too, so the
        book went into a folder of its own."""
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        folder.mkdir()
        bad = bytearray(book_file())
        bad[-100] ^= 0xFF
        (folder / inner).write_bytes(bytes(bad))
        index_mod.record(str(self.dev), folder.name, ITEM,
                         [{"name": inner, "size": len(bad)}], "dir", ".m4b")
        return folder

    def test_copy_again_puts_right_a_one_file_book_kept_in_a_folder(self):
        s = Server({"111": book_file()})
        folder = self.legacy_folder("001 - Mossflower.m4b")
        rep = self.pull(s, force=True, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["001 - Mossflower.m4b"])
        self.assertEqual((folder / "001 - Mossflower.m4b").read_bytes(), book_file())
        self.assertEqual(rep["written"], sync.SECTOR)
        self.assertFalse(self.book().exists())
        rec = index_mod.load(str(self.dev))["entries"][f"AUDIOBOOKS/{folder.name}"]
        self.assertEqual((rec["kind"], rec["files"][0]["ino"]), ("dir", "111"))

    def test_copy_again_keeps_a_name_changed_on_the_player(self):
        s = Server({"111": book_file()})
        folder = self.legacy_folder("Mossflower, cut short.m4b")
        self.pull(s, force=True, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Mossflower, cut short.m4b"])
        self.assertEqual((folder / "Mossflower, cut short.m4b").read_bytes(), book_file())

    def test_a_book_in_parts_renamed_on_the_player_is_written_over(self):
        s = Server({"1": book_file(), "2": book_file(AUDIO[::-1])})
        self.pull(s, writeTags=False)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        data = index_mod.load(str(self.dev))
        for n, r in enumerate(data["entries"][f"AUDIOBOOKS/{folder.name}"]["files"], 1):
            (folder / r["name"]).rename(folder / f"Part {n}.m4b")
            r["name"] = f"Part {n}.m4b"
        index_mod.save(str(self.dev), data)
        (folder / "Part 2.m4b").write_bytes(book_file())
        self.pull(s, force=True, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["Part 1.m4b", "Part 2.m4b"])
        self.assertEqual((folder / "Part 2.m4b").read_bytes(), book_file(AUDIO[::-1]))

    def test_a_book_changed_only_in_its_details_is_up_to_date_after_a_copy(self):
        """A new description moves the item's updatedAt but not its files.
        With tags off nothing is fetched, and the record must still take the
        new time, or the book is shown as changed on the server for good and
        every copy picks it again."""
        s = Server({"111": book_file()})
        rep = sync.pull(s, [dict(ITEM, updatedAt=100)], dict(self.opts, writeTags=False))
        self.assertEqual(rep["errors"], [])
        newer = dict(ITEM, updatedAt=200, series="Redwall")
        rep = sync.pull(s, [newer], dict(self.opts, writeTags=False))
        self.assertEqual(rep["errors"], [])
        self.assertEqual(s.fetched, ["111"], "fetched a file that had not changed")
        self.assertEqual((self.rec()["itemUpdatedAt"], self.rec()["series"]), (200, "Redwall"))
        st = device.status(str(self.dev), "AUDIOBOOKS", [newer], read_tags=False)
        self.assertFalse(st["both"][0]["stale"])

    def test_a_book_just_embedded_is_not_shown_as_changed_on_the_server(self):
        """Embedding rewrites the book's files, and Audiobookshelf moves its
        updatedAt for that. The time the listing gave from before the embed
        would mark the book changed the moment it was copied."""
        class Bumps(Server):
            updated = 100

            def item(self, item_id):
                return dict(super().item(item_id), updatedAt=self.updated)

            def embed_metadata(self, item_id):
                super().embed_metadata(item_id)
                self.updated = 150

        s = Bumps({"111": book_file()})
        self.assertEqual(sync.pull(s, [dict(ITEM, updatedAt=100)], self.opts)["errors"], [])
        self.assertEqual(s.embeds, ["li_1"])
        self.assertEqual(self.rec()["itemUpdatedAt"], 150)
        st = device.status(str(self.dev), "AUDIOBOOKS", [dict(ITEM, updatedAt=150)], read_tags=False)
        self.assertFalse(st["both"][0]["stale"])

    def test_a_book_in_fewer_parts_on_the_server_leaves_none_behind(self):
        s = Server({"1": book_file(), "2": book_file(), "3": book_file()})
        self.pull(s, writeTags=False)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        (folder / "cover.jpg").write_bytes(b"jpeg")             # not ours to touch
        del s.files["3"]
        self.pull(s, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["001 - part 1.m4b", "002 - part 2.m4b", "cover.jpg"])

    def test_a_book_split_on_the_server_does_not_play_twice_on_the_player(self):
        """The player's books are mostly one file in a folder of their own,
        some renamed there. When the server's copy becomes two files they are
        written under new names, and the one this tool put there before
        would be played as well: it goes. A file it did not put there stays."""
        folder = self.legacy_folder("Mossflower, cut short.m4b")
        (folder / "Mossflower, my notes.mp3").write_bytes(b"mine")
        s = Server({"111": book_file(), "222": book_file(AUDIO[::-1])})
        self.pull(s, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         ["001 - part 1.m4b", "002 - part 2.m4b", "Mossflower, my notes.mp3"])
        rec = index_mod.load(str(self.dev))["entries"][f"AUDIOBOOKS/{folder.name}"]
        self.assertEqual([f["name"] for f in rec["files"]], ["001 - part 1.m4b", "002 - part 2.m4b"])

    def test_a_record_naming_a_path_out_of_the_folder_deletes_nothing(self):
        folder = self.legacy_folder("Mossflower.m4b")
        outside = self.dev / "AUDIOBOOKS" / "Other.m4b"
        outside.write_bytes(b"other")
        data = index_mod.load(str(self.dev))
        data["entries"][f"AUDIOBOOKS/{folder.name}"]["files"].append({"name": "../Other.m4b", "size": 5})
        index_mod.save(str(self.dev), data)
        self.pull(Server({"111": book_file(), "222": book_file()}), writeTags=False)
        self.assertTrue(outside.exists())

    def test_a_leftover_differing_only_in_case_is_the_file_just_written(self):
        """The player is FAT or exFAT, and a Mac's own disks ignore case too:
        "001 - Part 1.m4b" in the record and "001 - part 1.m4b" written now
        are one file there. Treated as a leftover it would be deleted, and
        with it the copy just made."""
        folder = self.tmp / "book"
        folder.mkdir()
        (folder / "001 - part 1.m4b").write_bytes(b"new")
        # Windows and a Mac's own disks ignore case as the player does, so
        # the recorded name already opens the file. Linux tells the two
        # apart; there a second link stands for the name the record holds,
        # so deleting it shows as its absence.
        if not (folder / "001 - Part 1.m4b").exists():
            os.link(folder / "001 - part 1.m4b", folder / "001 - Part 1.m4b")
        rec = {"files": [{"name": "001 - Part 1.m4b"}, {"name": "002 - Part 2.m4b"}]}
        sync._drop_leftovers(folder, rec, {"001 - part 1.m4b"})
        self.assertTrue((folder / "001 - Part 1.m4b").exists())
        self.assertEqual((folder / "001 - part 1.m4b").read_bytes(), b"new")

    def test_a_leftover_that_is_a_kept_file_under_another_name_stays(self):
        """However the player's filesystem folds names, a recorded name that
        opens the very file just written is that file."""
        folder = self.tmp / "book"
        folder.mkdir()
        (folder / "001 - part 1.m4b").write_bytes(b"new")
        os.link(folder / "001 - part 1.m4b", folder / "001 - PART 1.M4B~")
        sync._drop_leftovers(folder, {"files": [{"name": "001 - PART 1.M4B~"}]},
                             {"001 - part 1.m4b"})
        self.assertTrue((folder / "001 - PART 1.M4B~").exists())

    def test_files_found_in_the_folder_are_never_taken_for_this_tools(self):
        """A record whose files are not all there falls back to what is in
        the folder. Only names this tool gives ("NNN - ...") count: a file
        someone added would otherwise be written over, recorded as ours, and
        deleted later as a leftover."""
        s = Server({"1": book_file(), "2": book_file(AUDIO[::-1])})
        self.pull(s, writeTags=False)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        (folder / "002 - part 2.m4b").unlink()
        (folder / "bonus.mp3").write_bytes(b"mine")
        files = embed.audio_files(s.item("li_1"))
        expected = ["001 - part 1.m4b", "002 - part 2.m4b"]
        self.assertEqual(sync._names_there(folder.parent, folder.name, self.rec_of(folder),
                                           files, expected),
                         ["001 - part 1.m4b"])
        self.pull(s, force=True, writeTags=False)
        self.assertEqual((folder / "bonus.mp3").read_bytes(), b"mine")
        self.assertNotIn("bonus.mp3", [f["name"] for f in self.rec_of(folder)["files"]])

    def test_a_file_someone_added_with_a_part_name_is_not_taken_over(self):
        """Named like this tool's parts ("NNN - ...") but not a name this
        book would have: taken for a part of the book it would be written
        over, recorded as this tool's, and deleted later as a leftover."""
        s = Server({"1": book_file(), "2": book_file(AUDIO[::-1])})
        self.pull(s, writeTags=False)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        (folder / "002 - part 2.m4b").unlink()
        (folder / "000 - My intro.mp3").write_bytes(b"mine")
        files = embed.audio_files(s.item("li_1"))
        self.assertEqual(sync._names_there(folder.parent, folder.name, self.rec_of(folder),
                                           files, ["001 - part 1.m4b", "002 - part 2.m4b"]),
                         ["001 - part 1.m4b"])
        self.pull(s, force=True, writeTags=False)
        self.assertEqual((folder / "000 - My intro.mp3").read_bytes(), b"mine")
        self.assertNotIn("000 - My intro.mp3", [f["name"] for f in self.rec_of(folder)["files"]])
        s.change("2", book_file(AUDIO[:100]))           # fewer bytes: leftovers are dropped
        self.pull(s, writeTags=False)
        self.assertEqual((folder / "000 - My intro.mp3").read_bytes(), b"mine")

    def test_recorded_names_go_back_to_their_own_files_by_inode(self):
        """A record lists each file's inode; the names it holds are kept for
        the file they were written for, not for whichever is in that place
        in the server's list now."""
        s = Server({"1": book_file(), "2": book_file(AUDIO[::-1])})
        self.pull(s, writeTags=False)
        folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
        data = index_mod.load(str(self.dev))
        rec = data["entries"][f"AUDIOBOOKS/{folder.name}"]
        (folder / "001 - part 1.m4b").rename(folder / "B.m4b")
        (folder / "002 - part 2.m4b").rename(folder / "A.m4b")
        rec["files"] = [dict(rec["files"][1], name="A.m4b"), dict(rec["files"][0], name="B.m4b")]
        index_mod.save(str(self.dev), data)
        self.pull(s, force=True, writeTags=False)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["A.m4b", "B.m4b"])
        self.assertEqual((folder / "B.m4b").read_bytes(), book_file())
        self.assertEqual((folder / "A.m4b").read_bytes(), book_file(AUDIO[::-1]))

    def test_a_record_whose_files_are_not_a_list_is_copied_over_not_a_crash(self):
        """The index is the player's own file, so anything may be in it.
        Files that are not a list say nothing of what was written: the book
        is copied again, with tags, and the record put right."""
        for bad in (5, "abc", {"name": "x"}, True):
            with self.subTest(files=bad):
                s = Server({"1": book_file(), "2": book_file(AUDIO[::-1])})
                try:
                    self.pull(s)
                    folder = self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower"
                    data = index_mod.load(str(self.dev))
                    data["entries"][f"AUDIOBOOKS/{folder.name}"]["files"] = bad
                    index_mod.save(str(self.dev), data)
                    self.pull(s, force=True)
                    rec = index_mod.load(str(self.dev))["entries"][f"AUDIOBOOKS/{folder.name}"]
                    self.assertEqual(len(rec["files"]), 2)
                finally:
                    shutil.rmtree(self.dev)
                    (self.dev / "AUDIOBOOKS").mkdir(parents=True)

    def test_an_index_key_leading_out_of_the_books_folder_is_not_the_book(self):
        """The index is the player's own file. A key such as "../X" names a
        place outside the books folder: taken for the book's, it would be
        written over, and files in it deleted as leftovers."""
        outside = self.dev / "Outside.m4b"
        outside.write_bytes(b"not a book")
        index_mod.record(str(self.dev), "../Outside.m4b", dict(ITEM, updatedAt=1),
                         [{"name": "Outside.m4b", "size": 10}], "file", ".m4b")
        opts = dict(self.opts, writeTags=False)
        self.assertIsNone(sync.already_on_device(opts, dict(ITEM, updatedAt=2)))
        self.assertNotIn("Outside", sync.taken_names(str(self.dev), self.dev / "AUDIOBOOKS"))
        s = Server({"111": book_file()})
        rep = sync.pull(s, [dict(ITEM, updatedAt=2)], dict(opts, force=True))
        self.assertEqual(rep["errors"], [])
        self.assertEqual(outside.read_bytes(), b"not a book")
        self.assertEqual(self.book().read_bytes(), book_file())

    def test_a_zip_is_paired_with_a_records_names_only_in_its_own_order(self):
        """A record made over the API (its files carry an inode) is in the
        server's track order, which need not be the zip's sorted order."""
        self.assertEqual(sync._zip_names({"files": [{"name": "B.m4b", "ino": "1"},
                                                    {"name": "A.m4b", "ino": "2"}]}), [])
        self.assertEqual(sync._zip_names({"files": [{"name": "B.m4b", "ino": "1"}]}), ["B.m4b"])
        self.assertEqual(sync._zip_names({"files": [{"name": "B.m4b"}, {"name": "A.m4b"}]}),
                         ["B.m4b", "A.m4b"])
        self.assertEqual(sync._zip_names({"files": "B.m4b"}), [])

    def rec_of(self, folder):
        return index_mod.load(str(self.dev))["entries"][f"AUDIOBOOKS/{folder.name}"]

    def test_a_one_file_book_split_on_the_server_is_a_note_not_a_failure(self):
        """It fails the same way on every pull --all until someone acts, so
        it is said, not counted as a failed copy each time."""
        s = Server({"111": book_file()})
        self.pull(s, writeTags=False)
        s.files["222"] = book_file(AUDIO[::-1])
        s.mtimes["222"], s.sizes["222"] = 1000, len(s.files["222"])
        rep = sync.pull(s, [ITEM], dict(self.opts, writeTags=False, force=True))
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["skipped"], 1)
        self.assertEqual(len(rep["notes"]), 1)
        self.assertIn("remove it from the player and copy it again", rep["notes"][0])
        self.assertEqual(sorted(p.name for p in (self.dev / "AUDIOBOOKS").iterdir()),
                         [self.book().name])

    def test_a_record_with_a_file_entry_that_is_not_a_dict_is_rewritten(self):
        self.assertTrue(sync._record_differs({"files": ["x.m4b"]}, ITEM, [{"name": "x.m4b", "tags": None}]))

    def test_a_player_pulled_out_mid_download_is_not_made_again(self):
        s = Server({"111": book_file(), "222": book_file()})
        dev = self.dev
        real_open = s.open_file

        def gone(item_id, ino, timeout=None):
            shutil.rmtree(dev)                  # out it comes, mid-download
            return real_open(item_id, ino)
        s.open_file = gone
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(rep["interrupted"], [ITEM["id"]])
        self.assertEqual(rep["errors"], [])
        self.assertFalse(dev.exists(), "the player's folders were made again on this disk")

    def test_a_server_without_per_file_downloads_still_copies(self):
        class Old:
            downloads = []

            def open_download(self, item_id, timeout=None):
                self.downloads.append(item_id)
                r = Resp(book_file())
                r.headers = {"Content-Type": "audio/mp4",
                             "Content-Disposition": 'attachment; filename="Mossflower.m4b"'}
                return r
        rep = sync.pull(Old(), [ITEM], self.opts)
        self.assertEqual(rep["copied"], 1)


# Files laid out the way ffmpeg writes them when Audiobookshelf embeds: an
# MP4 with its tags in moov/udta/meta/ilst, and an MP3 behind an ID3v2 tag
# (v2.3, latin-1 for plain text and UTF-16 for the rest; grouping in a TXXX).
MP3_AUDIO = b"\xff\xfb\x90\x00" + bytes(400)


def _atom(name, payload):
    return struct.pack(">I", len(payload) + 8) + name + payload


def mp4_file(tags, audio=b"\x00" * 64):
    ilst = b"".join(_atom(k, _atom(b"data", struct.pack(">II", 1, 0) + v.encode()))
                    for k, v in tags)
    meta = struct.pack(">I", 0) + _atom(b"hdlr", bytes(25)) + _atom(b"ilst", ilst)
    moov = _atom(b"moov", _atom(b"mvhd", bytes(100)) + _atom(b"udta", _atom(b"meta", meta)))
    return _atom(b"ftyp", b"isom\x00\x00\x02\x00") + _atom(b"mdat", audio) + moov


def _syncsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])


def _id3_str(text, major):
    if major == 4:
        return b"\x03" + text.encode("utf-8") + b"\x00"
    try:
        return b"\x00" + text.encode("latin-1") + b"\x00"
    except UnicodeEncodeError:
        return b"\x01" + text.encode("utf-16") + b"\x00\x00"


def mp3_file(frames, major=3, flags=0, audio=MP3_AUDIO):
    """frames: (id, text), or (b"TXXX", (name, text))."""
    body = b""
    for fid, text in frames:
        if fid == b"TXXX":
            name, value = text
            enc = _id3_str(name, major)
            payload = enc + _id3_str(value, major)[1:]
            if enc[0] == 1:             # UTF-16: one encoding byte for the whole frame
                payload = enc + value.encode("utf-16") + b"\x00\x00"
        else:
            payload = _id3_str(text, major)
        size = _syncsafe(len(payload)) if major == 4 else struct.pack(">I", len(payload))
        body += fid + size + b"\x00\x00" + payload
    body += bytes(64)                   # padding
    return b"ID3" + bytes([major, 0, flags]) + _syncsafe(len(body)) + body + audio


def mp4_tags(m):
    """What ffmpeg writes to an MP4 for embed.ffmetadata's keys."""
    atoms = {"title": b"\xa9nam", "artist": b"\xa9ART", "album_artist": b"aART",
             "album": b"\xa9alb", "composer": b"\xa9wrt", "genre": b"\xa9gen",
             "grouping": b"\xa9grp", "date": b"\xa9day", "comment": b"\xa9cmt",
             "description": b"desc", "copyright": b"cprt"}
    return [(atoms[k], v) for k, v in m.items()]


def mp3_tags(m):
    frames = {"title": b"TIT2", "artist": b"TPE1", "album_artist": b"TPE2",
              "album": b"TALB", "composer": b"TCOM", "genre": b"TCON", "copyright": b"TCOP"}
    out = [(frames[k], v) for k, v in m.items() if k in frames]
    return out + [(b"TXXX", (k, v)) for k, v in m.items() if k not in frames and k != "date"]


class TestReadingBackAnEmbed(unittest.TestCase):
    """embed.unwritten: whether a copy carries what the embed was to write.
    A failed embed must show, and a good one must never be taken for one."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.full = json.loads(json.dumps(FULL))
        m = self.full["media"]["metadata"]
        m.update(title="Le Château d'Été", authors=[{"name": "Zoë Ångström"}, {"name": "Brian O'Brien"}],
                 narrators=["Ñandú Pérez", "李小龍"],
                 series=[{"name": "Sérïes; Ünö", "sequence": "3"}, {"name": "Tales", "sequence": None}])
        self.want = embed.ffmetadata(self.full)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def file(self, name, data):
        p = self.tmp / name
        p.write_bytes(data)
        return p

    def test_an_mp4_as_audiobookshelf_tags_it_matches(self):
        p = self.file("a.m4b", mp4_file(mp4_tags(self.want)))
        self.assertEqual(embed.unwritten(self.full, [p]), [])

    def test_an_mp3_as_audiobookshelf_tags_it_matches(self):
        for major in (3, 4):
            p = self.file(f"a{major}.mp3", mp3_file(mp3_tags(self.want), major))
            self.assertEqual(embed.unwritten(self.full, [p]), [], f"v2.{major}")
        plain = json.loads(json.dumps(FULL))     # every value latin-1
        p = self.file("plain.mp3", mp3_file(mp3_tags(embed.ffmetadata(plain))))
        self.assertEqual(embed.unwritten(plain, [p]), [])

    def test_order_spacing_and_unicode_form_do_not_count(self):
        """The server may list authors, narrators, genres and series in
        another order than it embedded them; text may come back decomposed."""
        import unicodedata
        w = dict(self.want)
        w["artist"] = "Brian O'Brien,  Zoë Ångström"
        w["album_artist"] = w["artist"]
        w["composer"] = "李小龍, Ñandú Pérez"
        w["grouping"] = "Tales; Sérïes; Ünö #3"
        w["title"] = " " + unicodedata.normalize("NFD", w["title"]) + "\n"
        w["genre"] = "Children; Fantasy"
        p = self.file("b.m4b", mp4_file(mp4_tags(w)))
        self.assertEqual(embed.unwritten(self.full, [p]), [])

    def test_grouping_in_another_frame_than_ffmpegs_counts(self):
        tags = [t for t in mp3_tags(self.want) if t[0] != b"TXXX"]
        tags += [(b"TIT1", "Something else"), (b"GRP1", self.want["grouping"])]
        p = self.file("g.mp3", mp3_file(tags))
        self.assertEqual(embed.unwritten(self.full, [p]), [])

    def test_a_file_the_embed_never_reached_does_not_match(self):
        old = mp4_file([(b"\xa9nam", "Chapter 1"), (b"\xa9ART", "Somebody")])
        p = self.file("c.m4b", old)
        [(path, keys)] = embed.unwritten(self.full, [p])
        self.assertEqual((path, sorted(keys)), (p, sorted(embed.CHECKED)))
        bare = self.file("bare.m4b", _atom(b"ftyp", b"isom") + _atom(b"moov", _atom(b"mvhd", bytes(100))))
        q = self.file("bare.mp3", MP3_AUDIO)
        self.assertEqual([f for f, _ in embed.unwritten(self.full, [bare, q])], [bare, q])

    def test_one_stale_detail_is_named(self):
        w = dict(self.want, composer="Someone Else")
        p = self.file("d.mp3", mp3_file(mp3_tags(w)))
        self.assertEqual(embed.unwritten(self.full, [p]), [(p, ["composer"])])

    def test_only_the_details_the_book_has_are_checked(self):
        """An empty detail is not embedded at all, so whatever the file
        already had there stays - and is not compared."""
        bare = {"media": {"metadata": {"title": "Holes", "authors": [], "narrators": []}}}
        p = self.file("e.m4b", mp4_file([(b"\xa9nam", "Holes"), (b"\xa9alb", "Holes"),
                                         (b"\xa9wrt", "Old Narrator")]))
        self.assertEqual(embed.unwritten(bare, [p]), [])

    def test_tags_as_the_server_reports_them_are_compared_the_same_way(self):
        """embed.missing: the same check on what ffprobe on the server says a
        file holds - one string a key - rather than on a copy."""
        got = dict(self.want, artist="Brian O'Brien, Zoë Ångström")
        self.assertEqual(embed.missing(self.full, got, "a.m4b"), [])
        self.assertEqual(embed.missing(self.full, dict(got, composer="Someone Else"), "a.m4b"),
                         ["composer"])
        self.assertEqual(sorted(embed.missing(self.full, {"title": "Chapter 1"}, "a.m4b")),
                         sorted(k for k in embed.CHECKED if k in self.want))

    def test_an_mp3_genre_ffprobe_reads_as_an_id3v1_name_is_not_compared(self):
        """ffprobe reports an ID3 genre that starts with a number from 0 to
        191 as the old ID3v1 genre of that number: "3 Minute Reads" as
        "Dance", "20th Century" as "Alternative". The server's answer for an
        .mp3 says nothing about its genre; the read-back after the copy,
        which reads TCON as written, still checks it."""
        self.full["media"]["metadata"]["genres"] = ["3 Minute Reads", "Fiction"]
        want = embed.ffmetadata(self.full)
        probed = dict(want, genre="Dance")
        for name in ("part 1.mp3", "PART 1.MP3"):
            self.assertEqual(embed.missing(self.full, probed, name), [], name)
            self.assertEqual(embed.missing(self.full, dict(probed, title="Chapter 1"), name), ["title"])
        # Not in an MP4, whose ffprobe reports the genre as it is.
        self.assertEqual(embed.missing(self.full, probed, "part 1.m4b"), ["genre"])
        good = self.file("k.mp3", mp3_file(mp3_tags(want)))
        stale = self.file("l.mp3", mp3_file(mp3_tags(dict(want, genre="Dance"))))
        self.assertEqual(embed.unwritten(self.full, [good, stale]), [(stale, ["genre"])])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
    def test_what_real_ffprobe_says_of_a_real_embed_is_not_called_missing(self):
        """The same, through ffmpeg itself: written as Audiobookshelf writes it
        (ID3v2.3 for .mp3), probed as it probes it."""
        self.full["media"]["metadata"]["genres"] = ["20th Century", "Fiction"]
        want = embed.ffmetadata(self.full)
        for ext, args in ((".mp3", ["-c:a", "libmp3lame", "-id3v2_version", "3"]),
                          (".m4b", ["-c:a", "aac", "-f", "mp4"])):
            with self.subTest(ext):
                out = self.tmp / f"real{ext}"
                meta = [a for k, v in want.items() for a in ("-metadata", f"{k}={v}")]
                made = subprocess.run(
                    ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                     "-i", "sine=d=1", *args, *meta, "-metadata", "track=1", str(out)],
                    capture_output=True)
                if made.returncode:
                    self.skipTest(f"this ffmpeg cannot write {ext}: {made.stderr[-200:]!r}")
                probe = subprocess.run(
                    ["ffprobe", "-hide_banner", "-loglevel", "fatal", "-show_format",
                     "-print_format", "json", str(out)], capture_output=True, check=True)
                tags = json.loads(probe.stdout)["format"].get("tags", {})
                got = {str(k).lower(): str(v) for k, v in tags.items()}
                self.assertEqual(embed.missing(self.full, got, out.name), [], got)
                self.assertEqual(embed.unwritten(self.full, [out]), [])

    def test_what_cannot_be_read_is_not_called_unwritten(self):
        files = [
            self.file("f.flac", b"fLaC" + bytes(100)),               # tagged another way
            self.file("g.m4b", b"not an mp4 at all" + bytes(100)),
            self.file("h.mp3", b"neither ID3 nor audio"),
            self.file("i.mp3", b"ID3\x02\x00\x00" + _syncsafe(10) + bytes(10)),   # v2.2
            self.file("j.mp3", mp3_file([(b"TIT2", "x")], flags=0x80)),          # unsynchronised
            self.tmp / "gone.m4b",
        ]
        self.assertEqual(embed.unwritten(self.full, files), [])


class TestPullReadsTheTagsBack(unittest.TestCase):
    """Audiobookshelf takes a failed embed off its task list in the same
    moment it marks it failed, so to the helper it looks done. The copy is
    read back: untagged, it says so and records no fingerprint."""

    class Tagging(Server):
        """Embeds into real MP4s, as ffmpeg would - or, when `fails`, not at
        all, while its task list says it is done just the same."""
        fails = False

        def embed_metadata(self, item_id):
            self.embeds.append(item_id)
            self.busy = 2
            if self.fails:
                return
            want = embed.ffmetadata(self.item(item_id))
            for ino in self.files:
                self.files[ino] = mp4_file(mp4_tags(want))

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": True}
        patcher = mock.patch.object(sync.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pull(self, server):
        rep = sync.pull(server, [ITEM], self.opts)
        self.assertEqual(rep["errors"], [])
        return rep

    def recs(self):
        entries = index_mod.load(str(self.dev))["entries"]
        return [f["tags"] for e in entries.values() for f in e["files"]]

    def test_a_good_embed_is_recorded_without_a_note(self):
        s = self.Tagging({"1": mp4_file([]), "2": mp4_file([])})
        rep = self.pull(s)
        self.assertEqual(rep["notes"], [])
        self.assertEqual(self.recs(), [embed.digest(s.item("li_1"))] * 2)

    def test_an_embed_that_failed_quietly_is_noted_and_asked_again_next_time(self):
        s = self.Tagging({"1": mp4_file([]), "2": mp4_file([])})
        s.fails = True
        rep = self.pull(s)
        self.assertEqual(rep["copied"], 2, "the copy itself still goes ahead")
        self.assertEqual(len(rep["notes"]), 1, rep["notes"])
        self.assertIn("copied without tags - Audiobookshelf didn't write them", rep["notes"][0])
        self.assertEqual(self.recs(), [None, None])
        s.fails = False
        rep = self.pull(s)
        self.assertEqual(s.embeds, ["li_1", "li_1"], "did not ask for the tags again")
        self.assertEqual(rep["notes"], [])
        self.assertEqual(self.recs(), [embed.digest(s.item("li_1"))] * 2)

    def test_one_file_left_untagged_is_enough(self):
        s = self.Tagging({"1": mp4_file([]), "2": mp4_file([])})
        real = s.embed_metadata

        def half(item_id):
            real(item_id)
            s.files["2"] = mp4_file([])
        s.embed_metadata = half
        rep = self.pull(s)
        self.assertEqual(len(rep["notes"]), 1)
        self.assertIn("1 of 2 files was copied without tags - Audiobookshelf didn't write it",
                      rep["notes"][0])
        self.assertEqual(self.recs(), [None, None])

    def test_the_note_says_what_to_check(self):
        """An embed that keeps failing - a library folder Audiobookshelf
        cannot write to, most often - is asked for again on every copy, so
        the note names the likely cause."""
        s = self.Tagging({"1": mp4_file([]), "2": mp4_file([])})
        s.fails = True
        rep = self.pull(s)
        self.assertIn("write access to the book's folder", rep["notes"][0])

    def test_details_edited_while_the_embed_ran_are_not_a_failure(self):
        """The book is edited in Audiobookshelf after the helper fetched it
        but before the embed task ran: the files carry the newer details,
        which is what the item fetched after the embed says."""
        s = self.Tagging({"1": mp4_file([]), "2": mp4_file([])})
        real = s.embed_metadata

        def edited_first(item_id):
            s.meta = dict(s.meta, title="Mossflower (Revised)")
            real(item_id)
        s.embed_metadata = edited_first
        rep = self.pull(s)
        self.assertEqual(rep["notes"], [])


class TestPullAsksTheServerWhatWasWritten(unittest.TestCase):
    """The task list cannot tell a failed embed from a finished one, but the
    server can still be asked what its files hold: it runs ffprobe on each
    one the embed wrote (GET /api/items/:id/ffprobe/:ino). A book whose files
    do not hold what was asked for is not copied, and the report says why."""

    class Probed(TestPullReadsTheTagsBack.Tagging):
        """Answers the probe from the tags in its files, as ffprobe would:
        one value a key. `unreadable` inodes answer as a probe that failed,
        `stale` ones as an inode it no longer lists (404)."""
        unreadable = ()
        stale = ()

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.probed = []

        def file_tags(self, item_id, ino):
            self.probed.append(ino)
            if ino in self.stale:
                raise AbsError("Audiobookshelf /api/items/... responded 404", status=404)
            if ino in self.unreadable:
                return None
            fd, path = tempfile.mkstemp(suffix=".m4b")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(self.files[ino])
                got = embed.tags_mod.embedded(path) or {}
            finally:
                os.unlink(path)
            return {k: v[0] for k, v in got.items()}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": True}
        patcher = mock.patch.object(sync.time, "sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def on_player(self):
        return sorted(p.name for p in (self.dev / "AUDIOBOOKS").rglob("*") if p.is_file())

    def test_a_good_embed_is_checked_on_the_server_and_copied(self):
        s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual((rep["errors"], rep["notes"]), ([], []))
        self.assertEqual(sorted(s.probed), ["1", "2"])
        self.assertEqual(rep["copied"], 2)

    def test_a_failed_embed_stops_the_copy_with_the_reason(self):
        s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
        s.fails = True
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertEqual(s.fetched, [], "downloaded a book whose embed failed")
        self.assertEqual(self.on_player(), [])
        self.assertEqual(len(rep["errors"]), 1, rep["errors"])
        why = rep["failed"]["li_1"]
        self.assertIn("Audiobookshelf could not write the tags", why)
        self.assertIn("not copied", why)
        self.assertIn("write access to the book's folder", why)
        self.assertEqual(rep["notes"], [])
        # Fixed on the server: the next copy asks again, and goes ahead.
        s.fails = False
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual((rep["errors"], rep["copied"]), ([], 2))
        self.assertEqual(s.embeds, ["li_1", "li_1"])

    def test_one_file_left_untagged_stops_the_copy_and_says_how_many(self):
        s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
        real = s.embed_metadata

        def half(item_id):
            real(item_id)
            s.files["2"] = mp4_file([])
        s.embed_metadata = half
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(self.on_player(), [])
        self.assertIn("1 of 2 files", rep["failed"]["li_1"])

    def test_details_edited_while_the_embed_ran_are_not_a_failure(self):
        s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
        real = s.embed_metadata

        def edited_first(item_id):
            s.meta = dict(s.meta, title="Mossflower (Revised)")
            real(item_id)
        s.embed_metadata = edited_first
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual((rep["errors"], rep["notes"], rep["copied"]), ([], [], 2))

    def test_an_mp3_genre_ffprobe_misreads_is_left_to_the_read_back(self):
        """ffprobe reports an ID3 genre that starts with a number from 0 to
        191 as an old ID3v1 genre name, so the server's answer for an .mp3
        cannot say whether its genre was written: the copy goes ahead, and
        the read-back checks the genre as written."""
        id3v1 = {3: "Dance", 20: "Alternative"}

        class Mp3(self.Probed):
            ext = ".mp3"
            genre_kept = False

            def embed_metadata(self, item_id):
                self.embeds.append(item_id)
                self.busy = 2
                want = embed.ffmetadata(self.item(item_id))
                if self.genre_kept:
                    want = dict(want, genre="Old Genre")
                for ino in self.files:
                    self.files[ino] = mp3_file(mp3_tags(want))

            def file_tags(self, item_id, ino):
                self.probed.append(ino)
                got = self._read(ino)
                n = re.match(r"\(?(\d+)", got.get("genre", ""))
                if n and int(n.group(1)) in id3v1:
                    got["genre"] = id3v1[int(n.group(1))]
                return got

            def _read(self, ino):
                fd, path = tempfile.mkstemp(suffix=".mp3")
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(self.files[ino])
                    return {k: v[0] for k, v in (embed.tags_mod.embedded(path) or {}).items()}
                finally:
                    os.unlink(path)

        s = Mp3({"1": mp3_file([]), "2": mp3_file([])}, meta={"genres": ["3 Minute Reads"]})
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual((rep["errors"], rep["notes"], rep["copied"]), ([], [], 2))
        self.assertEqual(sorted(s.probed), ["1", "2"])
        # A genre the embed did not write is still caught, after the copy.
        shutil.rmtree(self.dev)
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        s = Mp3({"1": mp3_file([]), "2": mp3_file([])}, meta={"genres": ["3 Minute Reads"]})
        s.genre_kept = True
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual((rep["errors"], rep["copied"]), ([], 2))
        self.assertIn("copied without tags", rep["notes"][0])

    def test_a_file_the_server_cannot_probe_is_left_to_the_read_back(self):
        """No answer is not a wrong one: a probe that fails, or an inode the
        server no longer lists, says nothing, and the copy is read back as
        before - noted, not stopped."""
        for attr in ("unreadable", "stale"):
            with self.subTest(attr):
                shutil.rmtree(self.dev)
                (self.dev / "AUDIOBOOKS").mkdir(parents=True)
                s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
                setattr(s, attr, ("1", "2"))
                s.fails = True
                rep = sync.pull(s, [ITEM], self.opts)
                self.assertEqual(rep["errors"], [])
                self.assertEqual(rep["copied"], 2)
                self.assertIn("copied without tags", rep["notes"][0])

    def test_one_file_known_bad_is_enough_though_another_cannot_be_probed(self):
        s = self.Probed({"1": mp4_file([]), "2": mp4_file([])})
        s.unreadable = ("2",)
        s.fails = True
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(self.on_player(), [])
        self.assertIn("1 of 2 files", rep["failed"]["li_1"])


class TestEmbedApi(unittest.TestCase):
    """The two calls, asked the way Audiobookshelf answers them."""

    def client(self, answers):
        from absh.abs_api import Client
        seen = []

        def opener(req, timeout=None):
            seen.append((req.get_method(), req.full_url))
            return Resp(json.dumps(answers.pop(0)).encode())
        c = Client("http://abs", "k", opener=opener)
        return c, seen

    def test_embed_is_a_post_to_the_tools_route(self):
        c, seen = self.client([{}])
        c.embed_metadata("li 1")
        self.assertEqual(seen, [("POST", "http://abs/api/tools/item/li%201/embed-metadata")])

    def test_embedding_while_queued_or_running_and_not_after(self):
        task = {"action": "embed-metadata", "isFinished": False, "data": {"libraryItemId": "li_1"}}
        c, seen = self.client([
            {"tasks": [task]},
            {"tasks": [], "queuedTaskData": {"embedMetadata": [{"libraryItemId": "li_1"}]}},
            {"tasks": [dict(task, data={"libraryItemId": "other"})],
             "queuedTaskData": {"embedMetadata": []}},
        ])
        self.assertTrue(c.embedding("li_1"))
        self.assertTrue(c.embedding("li_1"))
        self.assertFalse(c.embedding("li_1"))
        self.assertEqual(seen[0], ("GET", "http://abs/api/tasks?include=queue"))

    def test_file_tags_asks_the_server_to_probe_the_file(self):
        """Keys as ffprobe gives them - upper case from some containers - are
        lower-cased; a probe that failed comes back without a format."""
        c, seen = self.client([
            {"format": {"tags": {"TITLE": "Holes", "artist": "Louis Sachar"}}},
            {"format": {}},
            {"error": {}},
        ])
        self.assertEqual(c.file_tags("li 1", "7/8"), {"title": "Holes", "artist": "Louis Sachar"})
        self.assertEqual(seen, [("GET", "http://abs/api/items/li%201/ffprobe/7%2F8")])
        self.assertEqual(c.file_tags("li_1", "7"), {})
        self.assertIsNone(c.file_tags("li_1", "7"))


class TestAskingAboutTags(unittest.TestCase):
    """Writing tags is asked about unless the flag or the setting says."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg_file = self.tmp / "config.json"
        self.cfg_file.write_text(json.dumps({"absUrl": "http://abs", "writeTags": "ask"}))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def choose(self, answers, tags=None, setting="ask", tty=True, ask=True):
        from absh import cli
        args = argparse.Namespace(tags=tags, config=str(self.cfg_file))
        replies = iter(answers)
        with mock.patch("sys.stdin") as stdin, \
                mock.patch("builtins.input", lambda prompt="": next(replies)), \
                mock.patch("builtins.print"):
            stdin.isatty.return_value = tty
            return cli.tags_choice(args, {"writeTags": setting}, ask=ask)

    def saved(self):
        return json.loads(self.cfg_file.read_text()).get("writeTags")

    def test_the_flag_wins_without_asking(self):
        self.assertTrue(self.choose([], tags=True, setting="never"))
        self.assertFalse(self.choose([], tags=False, setting="always"))

    def test_the_setting_answers_when_it_is_not_ask(self):
        self.assertTrue(self.choose([], setting="always"))
        self.assertFalse(self.choose([], setting="never"))

    def test_nobody_at_the_keyboard_means_no(self):
        self.assertFalse(self.choose([], tty=False))
        self.assertFalse(self.choose([], ask=False))

    def test_yes_and_no_are_for_this_time_only(self):
        self.assertTrue(self.choose(["y"]))
        self.assertFalse(self.choose(["n"]))
        self.assertFalse(self.choose([""]))
        self.assertEqual(self.saved(), "ask")

    def test_always_and_never_are_remembered_and_nothing_else_changes(self):
        self.assertTrue(self.choose(["what", "a"]))
        self.assertEqual(self.saved(), "always")
        self.assertFalse(self.choose(["never"]))
        self.assertEqual(self.saved(), "never")
        self.assertEqual(json.loads(self.cfg_file.read_text())["absUrl"], "http://abs")


class TestIndexFromTwoThreads(unittest.TestCase):
    """The host answers a status while a copy runs (host.CONCURRENT): the
    scan prunes the index while the copy records a book in it. Each reads
    the whole file, changes it and writes it back, so one could write over
    the other's change, and a book whose record was lost is copied again."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "AUDIOBOOKS"
        self.root.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_record_made_while_the_index_is_pruned_is_kept(self):
        index.record(str(self.tmp), "Deleted in Finder.m4b", {"id": "li_0"}, [], "file")
        real_load = index.load
        pruning = threading.Event()

        def slow_load(device_path):
            data = real_load(device_path)
            if threading.current_thread().name == "prune":
                pruning.set()
                time.sleep(0.3)             # the copy gets in here, if it can
            return data

        with mock.patch.object(index, "load", slow_load):
            t = threading.Thread(target=index.prune, args=(str(self.tmp), set()), name="prune")
            t.start()
            pruning.wait(2)
            index.record(str(self.tmp), "Brian Jacques - Mossflower.m4b", ITEM, [], "file")
            t.join()
        self.assertEqual(list(index.load(str(self.tmp))["entries"]),
                         ["AUDIOBOOKS/Brian Jacques - Mossflower.m4b"])

    def test_a_book_copied_while_the_player_is_scanned_keeps_its_record(self):
        """The scan lists the folder, then prunes what it did not see. A book
        that arrived in between was not seen, but it is there."""
        real_prune = index.prune

        def copied_meanwhile(device_path, *a, **kw):
            (self.root / "Brian Jacques - Mossflower.m4b").write_bytes(book_file())
            index.record(device_path, "Brian Jacques - Mossflower.m4b", ITEM, [], "file")
            return real_prune(device_path, *a, **kw)

        with mock.patch.object(index, "prune", copied_meanwhile):
            self.assertEqual(device.scan(str(self.tmp), "AUDIOBOOKS", read_tags=False), [])
        self.assertIn("AUDIOBOOKS/Brian Jacques - Mossflower.m4b",
                      index.load(str(self.tmp))["entries"])


class TestChangedOnTheServer(unittest.TestCase):
    def test_only_a_newer_server_copy_of_a_book_this_tool_copied_is_stale(self):
        e = {"source": "index", "itemUpdatedAt": 100}
        self.assertTrue(device.stale(e, {"updatedAt": 200}))
        self.assertFalse(device.stale(e, {"updatedAt": 100}))
        self.assertFalse(device.stale(dict(e, itemUpdatedAt=0), {"updatedAt": 200}))
        self.assertFalse(device.stale(dict(e, source="tags"), {"updatedAt": 200}))

    def test_the_index_remembers_when_the_server_last_changed_the_book(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            book = tmp / "AUDIOBOOKS" / "Brian Jacques - Mossflower.m4b"
            book.parent.mkdir()
            book.write_bytes(book_file())
            index.record(str(tmp), book.name, dict(ITEM, updatedAt=100),
                         [{"name": book.name, "size": book.stat().st_size, "tags": "ab"}], "file")
            st = device.status(str(tmp), "AUDIOBOOKS", [dict(ITEM, updatedAt=200)],
                               "{author} - {title}", read_tags=False)
            self.assertEqual(len(st["both"]), 1)
            self.assertTrue(st["both"][0]["stale"])
            self.assertTrue(st["both"][0]["tagged"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class Breaks(Resp):
    """A download that drops partway: some bytes, then the connection goes."""
    headers = {"Content-Type": "audio/mp4",
               "Content-Disposition": 'attachment; filename="Mossflower.m4b"'}

    def read(self, n=-1):
        if not self.body:
            raise ConnectionResetError("the server went away mid-book")
        return super().read(min(n, 1000) if n and n > 0 else 1000)


class TestADroppedDownloadLeavesNoTempFile(unittest.TestCase):
    """A download is spooled to a temp file before it is put on the player.
    One cut off partway left that file behind - up to a whole book, every
    time it happened."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.spool = self.tmp / "spool"
        self.spool.mkdir()
        patcher = mock.patch.object(tempfile, "tempdir", str(self.spool))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": False}

    def test_per_file(self):
        s = Server({"111": book_file()})
        s.open_file = lambda item_id, ino, timeout=None: Breaks(book_file()[:5000])
        rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertEqual(len(rep["errors"]), 1)
        self.assertEqual(list(self.spool.iterdir()), [])

    def test_whole_book(self):
        class Old:
            def open_download(self, item_id, timeout=None):
                return Breaks(book_file()[:5000])
        rep = sync.pull(Old(), [ITEM], self.opts)
        self.assertEqual(rep["copied"], 0)
        self.assertEqual(len(rep["errors"]), 1)
        self.assertEqual(list(self.spool.iterdir()), [])


class TestDownloadsGoStraightToThePlayer(unittest.TestCase):
    """A download used to be put whole in the system's temp folder first.
    Where that is a RAM disk (Fedora, Arch) a book of a few GB filled
    memory, and every byte was written twice. A single file goes straight
    to the player now; only a zip, which has to be read out of order, is
    kept aside first."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": False}
        patcher = mock.patch.object(sync.tempfile, "NamedTemporaryFile",
                                    side_effect=AssertionError("kept in the temp folder"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def book(self):
        return self.dev / "AUDIOBOOKS" / "Brian Jacques - Mossflower.m4b"

    def pull(self, client, **kw):
        rep = sync.pull(client, [ITEM], dict(self.opts, **kw))
        self.assertEqual(rep["errors"], [])
        return rep

    def test_per_file(self):
        s = Server({"111": book_file()})
        self.assertEqual(self.pull(s)["copied"], 1)
        self.assertEqual(self.book().read_bytes(), book_file())
        s.change("111", book_file(tags="new"))
        rep = self.pull(s)
        self.assertEqual((rep["updated"], rep["written"]), (1, TAG_AREA))
        self.assertEqual(self.book().read_bytes(), book_file(tags="new"))
        self.assertEqual([p.name for p in (self.dev / "AUDIOBOOKS").iterdir()], [self.book().name])

    def test_whole_book(self):
        body = {"data": book_file()}

        class Old:
            def open_download(self, item_id, timeout=None):
                r = Resp(body["data"])
                r.headers = {"Content-Type": "audio/mp4",
                             "Content-Disposition": 'attachment; filename="Mossflower.m4b"'}
                return r
        self.assertEqual(self.pull(Old())["copied"], 1)
        body["data"] = book_file(tags="new")
        rep = self.pull(Old(), force=True)
        self.assertEqual(rep["written"], TAG_AREA)
        self.assertEqual(self.book().read_bytes(), book_file(tags="new"))
        self.assertEqual([p.name for p in (self.dev / "AUDIOBOOKS").iterdir()], [self.book().name])

    def test_a_download_dropped_while_its_changes_are_written_leaves_no_mixed_file(self):
        """Compared and written as it arrives, a download that drops partway
        has changed some of the file and not the rest. Left there, that
        file looks whole; gone, the next copy puts it right."""
        s = Server({"111": book_file()})
        self.pull(s)
        new = book_file(audio=bytes(reversed(AUDIO)), tags="new")
        s.change("111", new)
        s.open_file = lambda item_id, ino, timeout=None: Breaks(new[:TAG_AREA * 2])
        with mock.patch.object(sync, "BLOCK", TAG_AREA):
            rep = sync.pull(s, [ITEM], self.opts)
        self.assertEqual(len(rep["errors"]), 1)
        self.assertFalse(self.book().exists(), "a file part old and part new was left")
        del s.open_file
        self.pull(s)
        self.assertEqual(self.book().read_bytes(), new)


class TestABookTooBigForThePlayerFailsBeforeAnyIsWritten(unittest.TestCase):
    """A book that cannot fit used to be written until the player was full,
    then deleted: minutes of copying, a full player meanwhile, and the same
    error at the end. The server says how big the file is before any of it
    arrives, so it fails at once, with the error a full player gives."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dev = self.tmp / "dev"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS", "renameM4b": False,
                     "folderTemplate": "{author} - {title}", "writeTags": False}
        self.read = 0
        test = self

        class Counted(Resp):
            def read(self, n=-1):
                test.read += 1
                return super().read(n)

        class Old:
            def open_download(self, item_id, timeout=None):
                r = Counted(book_file())
                r.headers = {"Content-Type": "audio/mp4", "Content-Length": str(len(book_file())),
                             "Content-Disposition": 'attachment; filename="Mossflower.m4b"'}
                return r
        self.server = Old()

    def pull(self, free, **kw):
        usage = shutil.disk_usage(str(self.dev))._replace(free=free)
        with mock.patch.object(sync.shutil, "disk_usage", return_value=usage):
            return sync.pull(self.server, [ITEM], dict(self.opts, **kw))

    def test_too_big(self):
        rep = self.pull(len(book_file()) - 1)
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        self.assertEqual(rep["errors"], [f"Mossflower: download failed - {full}"])
        self.assertEqual(self.read, 0, "the download was read")
        self.assertEqual(list((self.dev / "AUDIOBOOKS").iterdir()), [])

    def test_room_enough(self):
        rep = self.pull(len(book_file()))
        self.assertEqual((rep["errors"], rep["copied"]), ([], 1))

    def test_a_book_there_unrecorded_and_the_same_size_is_skipped_on_a_full_player(self):
        # The index lost, or a player adopted with books already on it: the
        # file under this name is the size the server gives, so it is taken
        # for the book and nothing is written - no room is needed for that.
        self.pull(len(book_file()))
        (self.dev / ".absh" / "index.json").unlink()
        self.read = 0
        rep = self.pull(0)
        self.assertEqual((rep["errors"], rep["skipped"], rep["copied"]), ([], 1, 0))
        self.assertEqual(self.read, 0, "the download was read")

    def test_a_forced_copy_writes_over_what_is_there_and_needs_no_room(self):
        self.pull(len(book_file()))
        rep = self.pull(0, force=True)
        self.assertEqual(rep["errors"], [])
