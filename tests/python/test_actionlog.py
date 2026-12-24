"""The record of what the helper changed: removals, uploads, adopted
folders and updates of itself. Before it, nothing said afterwards which
books a remove took off the player, or who asked."""
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from absh import actionlog, cli, host, sync, update   # noqa: E402
from absh.abs_api import Client                        # noqa: E402

KEY = "sekrit-api-key-0123456789"


class Uploads:
    def __init__(self, fail=False):
        self.fail = fail

    def upload(self, library_id, folder_id, title, author, files, series=None):
        if self.fail:
            # The real client, with a network that refuses the connection.
            def refused(req, timeout=None):
                raise urllib.error.URLError("refused")
            Client("https://abs.example:13378", KEY, opener=refused).upload(
                library_id, folder_id, title, author, files, series=series)


class TestActionLog(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = self.tmp / "conf" / "config.json"
        p = mock.patch.dict(os.environ, {"ABSH_CONFIG": str(self.cfg)})
        p.start()
        self.addCleanup(p.stop)
        self.dev = self.tmp / "PLAYER"
        (self.dev / "AUDIOBOOKS").mkdir(parents=True)
        self.opts = {"devicePath": str(self.dev), "subdir": "AUDIOBOOKS",
                     "folderTemplate": "{author} - {title}", "apiKey": KEY,
                     "absUrl": "https://abs.example", "libraryId": "lib1", "folderId": "f1"}
        self.log = self.cfg.parent / "absh.log"

    def lines(self):
        # Read as bytes and split on \n alone, so a stray \r would show.
        return self.log.read_bytes().decode("utf-8").split("\n")[:-1]

    def test_it_lives_beside_the_config(self):
        self.assertEqual(actionlog.log_path(), self.log)
        self.assertEqual(actionlog.log_path(self.tmp / "x" / "c.json"),
                         self.tmp / "x" / "absh.log")

    def test_nothing_is_written_unless_a_command_asks(self):
        (self.dev / "AUDIOBOOKS" / "a.m4a").write_bytes(b"x")
        sync.remove(["a.m4a"], self.opts)
        self.assertFalse(self.log.exists())

    def test_remove_names_the_book_on_the_player_not_the_whole_path(self):
        (self.dev / "AUDIOBOOKS" / "Brian Jacques - Redwall.m4a").write_bytes(b"x" * 10)
        with actionlog.to():
            sync.remove(["Brian Jacques - Redwall.m4a", "../escape"], self.opts)
        lines = self.lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertRegex(lines[0], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\S* remove player="PLAYER" '
                                   r'name="AUDIOBOOKS/Brian Jacques - Redwall\.m4a"$')
        self.assertIn('remove refused player="PLAYER" name="../escape"', lines[1])
        self.assertNotIn(str(self.tmp), self.log.read_text(encoding="utf-8"))

    def test_the_command_line_writes_it(self):
        (self.dev / "AUDIOBOOKS" / "a.m4a").write_bytes(b"x")
        with mock.patch("builtins.print"):
            cli.main(["--device", str(self.dev), "rm", "a.m4a", "--yes"])
        self.assertIn('remove player="PLAYER" name="AUDIOBOOKS/a.m4a"', self.lines()[0])

    def test_push_names_the_book_and_never_the_key_or_server(self):
        f = self.dev / "AUDIOBOOKS" / "Redwall.m4a"
        f.write_bytes(b"x")
        entry = {"name": f.name, "title": "Redwall\nforged line", "paths": [str(f)]}
        with actionlog.to():
            sync.push(Uploads(), [entry], self.opts)
            sync.push(Uploads(fail=True), [entry], self.opts)
        lines = self.lines()
        self.assertEqual(len(lines), 2, "a newline in a title made a line of its own")
        self.assertIn('push title="Redwall\\nforged line" files=["Redwall.m4b"] '
                      'library="lib1" folder="f1"', lines[0])
        self.assertIn('push failed title="Redwall\\nforged line" library="lib1"', lines[1])
        # No status (the server never answered): a fixed word, not nothing.
        self.assertIn('status="unreachable"', lines[1])
        text = self.log.read_text(encoding="utf-8")
        self.assertNotIn(KEY, text)
        self.assertNotIn("abs.example", text)

    def test_a_refused_remove_logs_the_reason_not_the_path(self):
        (self.dev / "AUDIOBOOKS" / "Redwall.m4a").write_bytes(b"x")
        where = str(self.dev / "AUDIOBOOKS" / "Redwall.m4a")
        denied = PermissionError(13, "Permission denied", where)
        with actionlog.to(), mock.patch.object(sync.Path, "unlink", side_effect=denied):
            rep = sync.remove(["Redwall.m4a"], self.opts)
        self.assertTrue(rep["errors"])
        line = self.lines()[0]
        self.assertIn('remove refused player="PLAYER" name="Redwall.m4a" why="Permission denied"',
                      line)
        self.assertNotIn(str(self.tmp), self.log.read_text(encoding="utf-8"))

    def test_adopt(self):
        with actionlog.to():
            host.handle({"cmd": "adopt", "devicePath": str(self.dev), "apiKey": KEY})
        self.assertIn(f'adopt folder="{self.dev}"'.replace("\\", "\\\\"), self.lines()[0])
        self.assertNotIn(KEY, self.log.read_text(encoding="utf-8"))

    def test_update_refused_and_done(self):
        checkout = self.tmp / "checkout"
        (checkout / ".git").mkdir(parents=True)
        with actionlog.to():
            with self.assertRaises(update.UpdateError):
                update.apply(root=checkout)
            with mock.patch.object(update, "_apply", return_value={
                    "updated": True, "current": "v1.0.0", "latest": "v1.1.0",
                    "prerelease": False}):
                update.apply()
        lines = self.lines()
        # A fixed reason, not the error's words: those name the install's
        # folder ("... is a git checkout").
        self.assertIn('update failed why="not updatable"', lines[0])
        self.assertNotIn(str(self.tmp), lines[0])
        self.assertIn('update installed="v1.1.0" replaced="v1.0.0"', lines[1])

    def test_a_failed_update_logs_its_kind_never_its_words(self):
        where = str(self.tmp / "install" / "absh")
        cases = [(update.UpdateError(f"could not download x.zip: {where}", reason="download"),
                  'why="download"'),
                 (update.UpdateError(f"{where} broke"), 'why="failed"')]
        with actionlog.to():
            for err, _ in cases:
                with mock.patch.object(update, "_apply", side_effect=err):
                    with self.assertRaises(update.UpdateError):
                        update.apply()
        lines = self.lines()
        for line, (_, why) in zip(lines, cases):
            self.assertIn(f"update failed {why}", line)
        self.assertNotIn(where, self.log.read_text(encoding="utf-8"))

    def test_a_folder_that_cannot_be_made_does_not_stop_the_command_or_print(self):
        # Anything on stderr paints over the curses screen, and logging's
        # own "--- Logging error ---" report goes there.
        blocker = self.tmp / "file"
        blocker.write_text("x")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), actionlog.to(blocker / "c.json"):
            actionlog.record("remove", name="a")
        self.assertEqual(err.getvalue(), "")

    def test_an_unwritable_log_does_not_stop_a_remove_or_print(self):
        # A log folder that cannot be made stands in for any log that cannot
        # be written, on every system: a read-only folder, a full disk.
        (self.dev / "AUDIOBOOKS" / "a.m4a").write_bytes(b"x")
        blocker = self.tmp / "file"
        blocker.write_text("x")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), actionlog.to(blocker / "c.json"):
            rep = sync.remove(["a.m4a"], self.opts)
        self.assertEqual(rep["removed"], ["a.m4a"])
        self.assertFalse((self.dev / "AUDIOBOOKS" / "a.m4a").exists())
        self.assertEqual(err.getvalue(), "")

    def test_it_rotates_at_the_limit(self):
        with mock.patch.object(actionlog, "MAX_BYTES", 200), actionlog.to():
            for i in range(30):
                actionlog.record("remove", name=f"book {i}")
        self.assertTrue(Path(f"{self.log}.1").exists())
        self.assertFalse(Path(f"{self.log}.{actionlog.BACKUPS + 1}").exists())
        self.assertLessEqual(self.log.stat().st_size, 200)
        self.assertIn('name="book 29"', self.lines()[-1])

    def test_a_rotation_that_fails_keeps_appending(self):
        # On Windows a file another process holds open cannot be renamed:
        # the native host holds absh.log while the command line rotates it.
        err = io.StringIO()
        with mock.patch.object(actionlog, "MAX_BYTES", 100), \
                mock.patch.object(actionlog.os, "replace", side_effect=PermissionError(13, "in use")), \
                mock.patch.object(actionlog.os, "rename", side_effect=PermissionError(13, "in use")), \
                contextlib.redirect_stderr(err), actionlog.to():
            for i in range(10):
                actionlog.record("remove", name=f"book {i}")
        self.assertEqual(len(self.lines()), 10)
        self.assertEqual(err.getvalue(), "")

    def test_a_run_that_changes_nothing_makes_no_folder(self):
        with actionlog.to():
            pass
        self.assertFalse(self.cfg.parent.exists())

if __name__ == "__main__":
    unittest.main()
