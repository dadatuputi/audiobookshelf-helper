"""The native messaging protocol itself.

What the engine does is covered in test_absh.py; this covers the wire: framing,
opt-in progress, request ids, and turning failures into answers rather than a
dead helper.
"""
import io, json, os, struct, subprocess, sys, shutil, tempfile, time, types, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import host as H  # noqa: E402

HOST_SCRIPT = ROOT / "native" / "absh_host.py"


def frame(msgs):
    return b"".join(struct.pack("<I", len(b)) + b
                    for b in (json.dumps(m).encode() for m in msgs))


def unframe(raw):
    out, i = [], 0
    while i < len(raw):
        n = struct.unpack("<I", raw[i:i + 4])[0]
        i += 4
        out.append(json.loads(raw[i:i + n]))
        i += n
    return out


class TestFraming(unittest.TestCase):
    def test_short_reads_are_reassembled(self):
        """A pipe may hand back one byte at a time; the framing must cope or
        every message after the first is garbage."""
        class Dribble(io.RawIOBase):
            def __init__(self, data):
                self.data, self.i = data, 0

            def read(self, n=-1):
                chunk = self.data[self.i:self.i + 1]
                self.i += len(chunk)
                return chunk

        stream = Dribble(frame([{"cmd": "ping"}]))
        self.assertEqual(H.read_msg(stream), {"cmd": "ping"})

    def test_clean_end_of_stream(self):
        self.assertIsNone(H.read_msg(io.BytesIO(b"")))

    def test_truncated_body_is_not_a_hang(self):
        self.assertIsNone(H.read_msg(io.BytesIO(struct.pack("<I", 50) + b"short")))

    def test_write_then_read_round_trip(self):
        buf = io.BytesIO()
        H.write_msg({"hello": "world", "n": 3}, buf)
        buf.seek(0)
        self.assertEqual(H.read_msg(buf), {"hello": "world", "n": 3})


class TestDispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = self.tmp / "config.json"
        self.cfg.write_text(json.dumps({"absUrl": "http://127.0.0.1:9",
                                        "apiKey": "k", "devicePath": str(self.tmp / "gone")}))
        self.env = dict(os.environ, ABSH_CONFIG=str(self.cfg))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_host(self, msgs):
        p = subprocess.run([sys.executable, str(HOST_SCRIPT)], input=frame(msgs),
                           capture_output=True, timeout=120, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:600])
        return unframe(p.stdout)

    def test_ping_reports_what_the_helper_can_do(self):
        r = self.run_host([{"cmd": "ping"}])[0]
        self.assertTrue(r["ok"])
        self.assertIn("version", r)
        self.assertIn(r["tags"], ("mutagen", "builtin"))

    def test_ping_is_answered_while_a_slow_request_holds_the_main_loop(self):
        """A server that accepts and never answers holds `status` on the main
        loop. Ping must still come back: queued behind it, the popup sat at
        "Checking the helper…" with no end."""
        import socket, threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)                                  # accepts into the backlog, never replies
        dev = self.tmp / "player"
        dev.mkdir()
        self.cfg.write_text(json.dumps({"absUrl": f"http://127.0.0.1:{srv.getsockname()[1]}",
                                        "apiKey": "k", "devicePath": str(dev)}))
        p = subprocess.Popen([sys.executable, str(HOST_SCRIPT)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=self.env)
        try:
            p.stdin.write(frame([{"cmd": "status", "rid": 1}, {"cmd": "ping", "rid": 2},
                                 {"cmd": "devices", "rid": 3}]))
            p.stdin.flush()
            got = []

            def read():
                for _ in range(2):
                    n = struct.unpack("<I", p.stdout.read(4))[0]
                    got.append(json.loads(p.stdout.read(n)))
            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(20)
            self.assertEqual(sorted(m["rid"] for m in got), [2, 3],
                             f"ping and devices waited behind status: {got}")
        finally:
            p.kill()
            p.wait()
            srv.close()

    def test_ping_is_not_held_behind_a_copy_after_an_update_that_went_nowhere(self):
        """An update that is refused (here: this is a git checkout) does not
        restart the helper, so the connection carries on. Ping must go back
        to being answered at once: left queued behind the next long request,
        it outlived the extension's ping timeout and the helper was dropped
        mid-copy."""
        import socket, threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)                                  # accepts into the backlog, never replies
        dev = self.tmp / "player"
        dev.mkdir()
        self.cfg.write_text(json.dumps({"absUrl": f"http://127.0.0.1:{srv.getsockname()[1]}",
                                        "apiKey": "k", "devicePath": str(dev)}))
        p = subprocess.Popen([sys.executable, str(HOST_SCRIPT)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=self.env)
        got = []

        def read(n_msgs):
            for _ in range(n_msgs):
                n = struct.unpack("<I", p.stdout.read(4))[0]
                got.append(json.loads(p.stdout.read(n)))
        try:
            p.stdin.write(frame([{"cmd": "update", "rid": 1}]))
            p.stdin.flush()
            t = threading.Thread(target=read, args=(1,), daemon=True)
            t.start()
            t.join(20)
            self.assertEqual(len(got), 1, "the update was never answered")
            self.assertFalse(got[0].get("restarting"), got[0])
            # The pull hangs on the server that never answers, holding the
            # main loop the way a copy does; ping after it must not wait.
            p.stdin.write(frame([{"cmd": "pull", "rid": 2}, {"cmd": "ping", "rid": 3}]))
            p.stdin.flush()
            t = threading.Thread(target=read, args=(1,), daemon=True)
            t.start()
            t.join(20)
            self.assertEqual([m["rid"] for m in got[1:]], [3],
                             f"ping waited behind the pull: {got}")
        finally:
            p.kill()
            p.wait()
            srv.close()

    def test_ping_is_answered_while_an_update_waits_behind_a_copy(self):
        """An update asked for mid-copy waits its turn behind the copy. Until it
        starts, nothing has changed on disk, so ping is still this code's to
        answer: held behind the update, it waited out the whole copy, tripped
        the extension's ping timeout, and the helper was dropped mid-copy."""
        import socket, threading
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)                                  # accepts into the backlog, never replies
        dev = self.tmp / "player"
        dev.mkdir()
        self.cfg.write_text(json.dumps({"absUrl": f"http://127.0.0.1:{srv.getsockname()[1]}",
                                        "apiKey": "k", "devicePath": str(dev)}))
        p = subprocess.Popen([sys.executable, str(HOST_SCRIPT)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, env=self.env)
        got = []

        def read():
            n = struct.unpack("<I", p.stdout.read(4))[0]
            got.append(json.loads(p.stdout.read(n)))
        try:
            p.stdin.write(frame([{"cmd": "pull", "rid": 1}]))
            p.stdin.flush()
            # Let the pull get going first, as a copy has when the page asks
            # for an update.
            import time
            time.sleep(1)
            p.stdin.write(frame([{"cmd": "update", "rid": 2}, {"cmd": "ping", "rid": 3}]))
            p.stdin.flush()
            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(20)
            self.assertEqual([m["rid"] for m in got], [3],
                             f"ping waited behind the queued update: {got}")
        finally:
            p.kill()
            p.wait()
            srv.close()

    def test_unknown_command(self):
        r = self.run_host([{"cmd": "nope"}])[0]
        self.assertFalse(r["ok"])
        self.assertIn("unknown cmd", r["error"])

    def test_several_messages_get_several_replies(self):
        self.assertEqual(len(self.run_host([{"cmd": "ping"}] * 3)), 3)

    def test_a_missing_device_is_an_answer_not_a_crash(self):
        r = self.run_host([{"cmd": "status"}])[0]
        self.assertFalse(r["ok"])
        self.assertIn("not mounted", r["error"])

    def test_request_id_is_echoed(self):
        r = self.run_host([{"cmd": "ping", "rid": 42}])[0]
        self.assertEqual(r["rid"], 42)

    def test_every_reply_is_marked_done(self):
        for r in self.run_host([{"cmd": "ping"}, {"cmd": "nope"}]):
            self.assertEqual(r["event"], "done")

    def test_the_api_key_is_never_echoed_back(self):
        r = self.run_host([{"cmd": "config"}])[0]
        self.assertEqual(r["config"]["apiKey"], "***")


class TestUpdateGate(unittest.TestCase):
    """Once an update has started replacing files, nothing else is answered
    by this process: the code in memory is about to be the old code."""

    def run_main(self, update_fn):
        import queue, threading
        from unittest import mock
        inbox, out = queue.Queue(), queue.Queue()
        with mock.patch.object(H, "read_msg", lambda stream=None: inbox.get()), \
                mock.patch.object(H, "write_msg", lambda obj, stream=None: out.put(obj)), \
                mock.patch.dict(H.COMMANDS, {"update": update_fn}):
            t = threading.Thread(target=H.main, daemon=True)
            t.start()
            yield inbox, out
            inbox.put(None)
            t.join(20)

    def test_ping_waits_once_the_update_has_started(self):
        import queue, threading
        started, release = threading.Event(), threading.Event()

        def update(msg, emit):
            started.set()
            release.wait(20)
            return {"ok": True, "updated": True, "restarting": True}
        gen = self.run_main(update)
        inbox, out = next(gen)
        inbox.put({"cmd": "update", "rid": 1})
        self.assertTrue(started.wait(20))
        inbox.put({"cmd": "ping", "rid": 2})
        with self.assertRaises(queue.Empty,
                               msg="ping was answered by code being replaced"):
            out.get(timeout=1)
        release.set()
        self.assertEqual(out.get(timeout=20)["rid"], 1)
        # It restarted: the ping queued behind it is the next helper's to answer.
        with self.assertRaises(queue.Empty):
            out.get(timeout=1)
        next(gen, None)

    def test_an_update_that_did_not_restart_lets_ping_through_again(self):
        import threading
        gen = self.run_main(lambda msg, emit: {"ok": False, "error": "refused"})
        inbox, out = next(gen)
        inbox.put({"cmd": "update", "rid": 1})
        self.assertEqual(out.get(timeout=20)["rid"], 1)
        inbox.put({"cmd": "ping", "rid": 2})
        self.assertEqual(out.get(timeout=20)["rid"], 2)
        next(gen, None)

    def test_ping_sent_on_reading_a_refused_update_is_not_held(self):
        """The page pings as soon as it reads the update's reply. Marked as
        running until after that reply went out, the update held that ping
        behind whatever came next - here a pull that never ends."""
        import queue, threading
        from unittest import mock
        inbox, out = queue.Queue(), queue.Queue()
        hang = threading.Event()

        def write(obj, stream=None):
            out.put(obj)
            if obj.get("rid") == 1:
                inbox.put({"cmd": "pull", "rid": 2})
                inbox.put({"cmd": "ping", "rid": 3})
                time.sleep(0.5)                 # the reader reads both meanwhile

        def pull(msg, emit):
            hang.wait(20)
            return {"ok": True}
        with mock.patch.object(H, "read_msg", lambda stream=None: inbox.get()), \
                mock.patch.object(H, "write_msg", write), \
                mock.patch.dict(H.COMMANDS, {"pull": pull,
                                             "update": lambda m, e: {"ok": False}}):
            t = threading.Thread(target=H.main, daemon=True)
            t.start()
            try:
                inbox.put({"cmd": "update", "rid": 1})
                self.assertEqual(out.get(timeout=20)["rid"], 1)
                self.assertEqual(out.get(timeout=5)["rid"], 3,
                                 "ping waited behind the pull after the update")
            finally:
                hang.set()
                inbox.put(None)
                t.join(20)

    def test_ping_is_answered_between_two_queued_commands_ahead_of_an_update(self):
        """Between one queued item and the next the main loop runs nothing.
        With a copy and then an update still queued, that is no reason to
        hold ping: it would wait out the whole next copy behind the update,
        which has changed nothing yet. The pause here is the main loop
        reaching for its next item after the first pull is done."""
        import queue, threading
        from unittest import mock
        release_a, in_window, leave_window = (threading.Event(), threading.Event(),
                                              threading.Event())
        gets = []

        class Work(queue.Queue):
            def get(self, *a, **k):
                gets.append(1)
                if len(gets) == 2:          # pull A is done, pull B is next
                    in_window.set()
                    leave_window.wait(20)
                return super().get(*a, **k)

        def pull(msg, emit):
            if msg.get("rid") == 1:
                release_a.wait(20)
            return {"ok": True}
        # Only the main loop's own queue; the test's inbox stays a plain one.
        with mock.patch.object(H, "queue", types.SimpleNamespace(Queue=Work)):
            gen = self.run_main(lambda msg, emit: {"ok": False, "error": "refused"})
            inbox, out = next(gen)
            with mock.patch.dict(H.COMMANDS, {"pull": pull}):
                for m in ({"cmd": "pull", "rid": 1}, {"cmd": "pull", "rid": 2},
                          {"cmd": "update", "rid": 3}):
                    inbox.put(m)
                time.sleep(0.3)                     # all three read and queued
                release_a.set()
                self.assertEqual(out.get(timeout=20)["rid"], 1)
                self.assertTrue(in_window.wait(20))
                inbox.put({"cmd": "ping", "rid": 4})
                try:
                    self.assertEqual(out.get(timeout=5)["rid"], 4,
                                     "ping was held behind the queued update")
                finally:
                    leave_window.set()
                self.assertEqual([out.get(timeout=20)["rid"] for _ in range(2)], [2, 3])
            next(gen, None)


class TestProgressOptIn(unittest.TestCase):
    """A caller that sends one message and reads one reply must not find
    progress events queued ahead of its answer."""

    def test_off_by_default(self):
        seen = []
        H.handle({"cmd": "ping"}, seen.append)
        self.assertEqual(seen, [])

    def test_settings_from_the_request_win_over_the_file(self):
        cfg = H.settings({"cmd": "ping", "subdir": "CUSTOM"})
        self.assertEqual(cfg["subdir"], "CUSTOM")

    def test_blank_request_values_do_not_clobber_the_file(self):
        cfg = H.settings({"cmd": "ping", "subdir": ""})
        self.assertEqual(cfg["subdir"], "AUDIOBOOKS")


class TestKeyStaysWithItsServer(unittest.TestCase):
    """The stored API key belongs to the stored server. A request that names
    another server and no key must not have the stored one sent there."""

    def setUp(self):
        from unittest import mock
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"absUrl": "http://abs.home:13378", "apiKey": "secret"}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("ABSH_")}
        env["ABSH_CONFIG"] = str(cfg)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_another_server_without_a_key_gets_no_key(self):
        cfg = H.settings({"cmd": "libraries", "absUrl": "http://elsewhere.example", "apiKey": ""})
        self.assertEqual(cfg["absUrl"], "http://elsewhere.example")
        self.assertEqual(cfg["apiKey"], "")

    def test_and_so_is_refused_before_anything_is_sent(self):
        out = H.handle({"cmd": "libraries", "absUrl": "http://elsewhere.example"})
        self.assertFalse(out["ok"])
        self.assertIn("apiKey", out["error"])

    def test_the_stored_server_keeps_its_key(self):
        self.assertEqual(H.settings({"cmd": "ping"})["apiKey"], "secret")
        cfg = H.settings({"cmd": "ping", "absUrl": "http://abs.home:13378/", "apiKey": ""})
        self.assertEqual(cfg["apiKey"], "secret")

    def test_a_key_sent_with_the_request_is_used(self):
        cfg = H.settings({"cmd": "ping", "absUrl": "http://elsewhere.example", "apiKey": "theirs"})
        self.assertEqual(cfg["apiKey"], "theirs")


class TestOnlyAPlayerIsWrittenTo(unittest.TestCase):
    """A request names its own devicePath and subdir. Before pull, push or
    remove act on one, it has to be a place a player can be: the device set
    in the config, a volume where removable media mount (or one named in
    ABSH_DEVICE_ROOTS), or a folder this helper has synced to before.
    Anything else - a home folder - is refused before it is touched."""

    def setUp(self):
        from unittest import mock
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        (self.home / "Documents" / "taxes").mkdir(parents=True)
        (self.home / "Documents" / "taxes" / "2025.pdf").write_bytes(b"x")
        self.mounted = self.tmp / "media" / "PLAYER"
        self.configured = self.tmp / "mnt-player"
        for d in (self.mounted, self.configured):
            (d / "AUDIOBOOKS" / "Book").mkdir(parents=True)
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"absUrl": "http://127.0.0.1:9", "apiKey": "k",
                                   "devicePath": str(self.configured)}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("ABSH_")}
        env.update(ABSH_CONFIG=str(cfg), ABSH_DEVICE_ROOTS=str(self.mounted))
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # Nothing may reach a server: the refusal comes first.
        c = mock.patch.object(H, "client_for", side_effect=AssertionError("asked the server"))
        c.start()
        self.addCleanup(c.stop)

    def remove(self, dev, subdir, name):
        return H.handle({"cmd": "remove", "devicePath": str(dev), "subdir": subdir,
                         "names": [name]})

    def test_a_home_folder_is_not_a_player(self):
        out = self.remove(self.home, "Documents", "taxes")
        self.assertFalse(out["ok"])
        self.assertIn("does not look like a player", out["error"])
        self.assertTrue((self.home / "Documents" / "taxes" / "2025.pdf").exists())

    def test_nor_for_a_pull_or_a_push(self):
        for cmd in ("pull", "push"):
            out = H.handle({"cmd": cmd, "devicePath": str(self.home), "subdir": "Documents"})
            self.assertFalse(out["ok"], cmd)
            self.assertIn("does not look like a player", out["error"])

    def test_a_folder_inside_a_player_is_not_the_player(self):
        out = self.remove(self.mounted / "AUDIOBOOKS", ".", "Book")
        self.assertFalse(out["ok"])
        self.assertTrue((self.mounted / "AUDIOBOOKS" / "Book").exists())

    def test_a_volume_where_players_mount_is_one(self):
        out = self.remove(self.mounted, "AUDIOBOOKS", "Book")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["removed"], ["Book"])

    def test_the_configured_device_is_one(self):
        out = self.remove(self.configured, "AUDIOBOOKS", "Book")
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["removed"], ["Book"])

    def test_one_synced_to_before_is_one(self):
        moved = self.tmp / "elsewhere"
        (moved / "AUDIOBOOKS" / "Book").mkdir(parents=True)
        (moved / ".absh").mkdir()
        out = self.remove(moved, "AUDIOBOOKS", "Book")
        self.assertTrue(out["ok"], out)

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_marker_that_is_a_link_does_not_count(self):
        (self.home / ".absh").symlink_to(self.configured, target_is_directory=True)
        out = self.remove(self.home, "Documents", "taxes")
        self.assertFalse(out["ok"])
        self.assertTrue((self.home / "Documents" / "taxes").exists())


class TestAdoptAFolder(unittest.TestCase):
    """A player can mount where nothing marks it as one: an fstab line such
    as /srv/player, or a USB SSD that Windows reports as a fixed disk. The
    person picks it in the popup and says it is the player; adopt then marks
    it with an empty .absh/, which require_player takes as a player. It
    refuses what can never be one - home, the folders above it, the system
    disk's root - and anything that is not a real folder."""

    def setUp(self):
        from unittest import mock
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home" / "me"
        (self.home / "mnt" / "player" / "AUDIOBOOKS" / "Book").mkdir(parents=True)
        self.player = self.home / "mnt" / "player"
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"absUrl": "http://127.0.0.1:9", "apiKey": "k"}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("ABSH_")}
        env.update(ABSH_CONFIG=str(cfg), ABSH_DEVICE_ROOTS=str(self.tmp / "nothing"),
                   HOME=str(self.home), USERPROFILE=str(self.home))
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        c = mock.patch.object(H, "client_for", side_effect=AssertionError("asked the server"))
        c.start()
        self.addCleanup(c.stop)

    def adopt(self, path):
        return H.handle({"cmd": "adopt", "devicePath": str(path)})

    def test_a_refusal_says_what_would_make_it_a_player(self):
        out = H.handle({"cmd": "remove", "devicePath": str(self.player),
                        "subdir": "AUDIOBOOKS", "names": ["Book"]})
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "not-a-player")
        self.assertEqual(out["path"], str(self.player))
        # Still useful on the command line, where there is no popup.
        self.assertIn("absh config --device", out["error"])
        self.assertTrue((self.player / "AUDIOBOOKS" / "Book").exists())

    def test_an_adopted_folder_is_a_player(self):
        out = self.adopt(self.player)
        self.assertTrue(out["ok"], out)
        self.assertTrue((self.player / ".absh").is_dir())
        out = H.handle({"cmd": "remove", "devicePath": str(self.player),
                        "subdir": "AUDIOBOOKS", "names": ["Book"]})
        self.assertTrue(out["ok"], out)

    def test_adopting_twice_is_fine(self):
        self.assertTrue(self.adopt(self.player)["ok"])
        self.assertTrue(self.adopt(self.player)["ok"])

    def assertRefused(self, path, why):
        out = self.adopt(path)
        self.assertFalse(out["ok"], path)
        self.assertIn(why, out["error"])
        self.assertFalse((Path(path) / ".absh").exists(), path)

    def test_not_home(self):
        self.assertRefused(self.home, "home folder")

    def test_nor_a_folder_above_it(self):
        self.assertRefused(self.home.parent, "home folder")
        self.assertRefused(self.tmp, "home folder")

    def test_nor_home_spelled_another_way(self):
        self.assertRefused(str(self.home / "mnt" / ".."), "home folder")
        self.assertRefused(str(self.home) + os.sep, "home folder")

    def test_nor_the_system_disk(self):
        root = Path(os.environ.get("SystemDrive", "C:") + "\\") if os.name == "nt" else Path("/")
        out = self.adopt(root)
        self.assertFalse(out["ok"])

    def test_nor_a_folder_that_is_not_there(self):
        self.assertRefused(self.tmp / "gone", "not a folder")

    def test_nor_a_file(self):
        f = self.tmp / "file"
        f.write_bytes(b"x")
        out = self.adopt(f)
        self.assertFalse(out["ok"])
        self.assertIn("not a folder", out["error"])

    def test_nor_a_relative_path(self):
        out = self.adopt("player")
        self.assertFalse(out["ok"])

    def test_nor_no_path(self):
        out = H.handle({"cmd": "adopt"})
        self.assertFalse(out["ok"])

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_nor_a_link(self):
        link = self.tmp / "link"
        link.symlink_to(self.player, target_is_directory=True)
        self.assertRefused(link, "link")
        self.assertFalse((self.player / ".absh").exists())

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_nor_one_whose_marker_is_a_link(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (self.player / ".absh").symlink_to(elsewhere, target_is_directory=True)
        out = self.adopt(self.player)
        self.assertFalse(out["ok"])
        self.assertIn("link", out["error"])

    def test_only_what_is_named_is_adopted_not_the_saved_device(self):
        # A request with no path of its own must not fall back to the
        # config's device: adopt marks only the folder the person picked.
        cfg = Path(os.environ["ABSH_CONFIG"])
        cfg.write_text(json.dumps({"absUrl": "http://127.0.0.1:9", "apiKey": "k",
                                   "devicePath": str(self.player)}))
        out = H.handle({"cmd": "adopt"})
        self.assertFalse(out["ok"])
        self.assertFalse((self.player / ".absh").exists())


class TestSamePath(unittest.TestCase):
    """Where the filesystem folds case, so does the comparison: on a Mac,
    /volumes/player is /Volumes/PLAYER."""

    def test_the_same_folder_typed_in_another_case(self):
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / "PLAYER"
            real.mkdir()
            other = Path(d) / "player"
            folds = other.exists()             # a case-insensitive filesystem
            self.assertEqual(H._same_path(str(real), str(other)), folds)

    def test_two_folders_are_not_the_same(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a").mkdir()
            (Path(d) / "b").mkdir()
            self.assertFalse(H._same_path(str(Path(d) / "a"), str(Path(d) / "b")))

    def test_on_a_mac_case_is_folded_for_a_folder_not_there(self):
        from unittest import mock
        with mock.patch.object(H.sys, "platform", "darwin"):
            self.assertTrue(H._same_path("/Volumes/PLAYER-gone-xyz", "/volumes/player-GONE-xyz"))


class TestCopyAgain(unittest.TestCase):
    """The extension's Force copy sends force; a plain pull does not."""

    def run_pull(self, msg):
        from unittest import mock
        seen = {}

        class C:
            def items(self, lib):
                return [{"id": "a", "title": "A"}]

        def pull(client, items, cfg, emit):
            seen.update(cfg)
            return {"books": 0}
        with tempfile.TemporaryDirectory() as dev, \
                mock.patch.object(H, "client_for", lambda cfg: C()), \
                mock.patch.object(H.sync_mod, "pull", pull):
            (Path(dev) / ".absh").mkdir()           # a player synced to before
            H.cmd_pull(dict(msg, devicePath=dev, libraryId="L"), lambda e: None)
        return seen

    def test_force_reaches_the_sync(self):
        self.assertTrue(self.run_pull({"ids": ["a"], "force": True}).get("force"))

    def test_a_plain_pull_is_not_forced(self):
        self.assertFalse(self.run_pull({"ids": ["a"]}).get("force"))


class TestPullMissing(unittest.TestCase):
    """An id the chosen library does not have is a failure of that book, by
    its id - not left out, which the extension counted as copied."""

    def run_pull(self, ids, have=("a",)):
        from unittest import mock
        asked = {}

        class C:
            def items(self, lib):
                asked["lib"] = lib
                return [{"id": i, "title": i.upper()} for i in have]

        def pull(client, items, cfg, emit):
            rep = H.sync_mod.Report()
            rep["books"] = len(items)
            asked["pulled"] = [i["id"] for i in items]
            return rep
        with tempfile.TemporaryDirectory() as dev, \
                mock.patch.object(H, "client_for", lambda cfg: C()), \
                mock.patch.object(H.sync_mod, "pull", pull):
            (Path(dev) / ".absh").mkdir()           # a player synced to before
            out = H.handle({"cmd": "pull", "ids": ids, "devicePath": dev, "libraryId": "L2"})
        return out, asked

    def test_a_missing_id_fails_by_id(self):
        out, asked = self.run_pull(["a", "gone"])
        self.assertTrue(out["ok"])
        self.assertEqual(asked, {"lib": "L2", "pulled": ["a"]})
        self.assertEqual(list(out["failed"]), ["gone"])
        self.assertIn("not in this library", out["failed"]["gone"])
        self.assertEqual(len(out["errors"]), 1)
        self.assertTrue(out["errors"][0].startswith("gone: "))

    def test_none_found_still_answers_for_each(self):
        out, asked = self.run_pull(["x", "y"])
        self.assertTrue(out["ok"])
        self.assertNotIn("pulled", asked)          # nothing to copy, nothing swept
        self.assertEqual(sorted(out["failed"]), ["x", "y"])

    def test_pull_everything_from_an_empty_library_is_an_error(self):
        out, _ = self.run_pull([], have=())
        self.assertFalse(out["ok"])
        self.assertIn("no matching books", out["error"])


class TestWirePayload(unittest.TestCase):
    def test_status_does_not_leak_filesystem_paths(self):
        st = {"both": [{"name": "a", "kind": "file", "bytes": 1, "files": 1,
                        "title": "T", "author": "A", "itemId": "i", "matchedBy": "id",
                        "paths": ["/Users/someone/secret/a.m4a"],
                        "item": {"id": "i", "title": "T", "author": "A", "size": 1}}],
              "serverOnly": [], "deviceOnly": [], "free": {}, "onDeviceBytes": 1}
        wire = json.dumps(H._serialisable(st))
        self.assertNotIn("/Users/someone", wire)
        self.assertIn('"matchedBy": "id"', wire)

if __name__ == "__main__":
    unittest.main(verbosity=2)


class Watch(unittest.TestCase):
    """The one command that answers and then keeps talking."""

    def test_answers_at_once_and_says_whether_it_has_to_poll(self):
        reply = H.handle({"cmd": "watch"})
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["watching"])
        # Honest about the platform rather than claiming events everywhere.
        self.assertIn(reply["polls"], (True, False))

    def test_asking_twice_does_not_start_a_second_watcher(self):
        before = H._WATCHING
        H.handle({"cmd": "watch"})
        self.assertIs(H._WATCHING, before or H._WATCHING)
        first = H._WATCHING
        H.handle({"cmd": "watch"})
        self.assertIs(H._WATCHING, first)

    def test_an_event_is_framed_like_any_other_message(self):
        """The push shares the pipe with replies, so it must be framed and
        whole - a half-written event would desynchronise every reply after
        it."""
        buf = io.BytesIO()
        H.write_msg({"event": "devices-changed"}, stream=buf)
        self.assertEqual(unframe(buf.getvalue()), [{"event": "devices-changed"}])




class TestPushFolder(unittest.TestCase):
    """Upload goes into a folder of the library it is sent to. The saved
    folder belongs to the saved library, so on a page for another library it
    would put the book in the wrong one. The same cases hold folder.js in
    tests/js/folder.test.js."""

    FOLDERS = {"A": [{"id": "fa1"}, {"id": "fa2"}], "B": [{"id": "fb1"}, {"id": "fb2"}],
               "E": [], "M": [{"id": ""}, {"id": "fm1"}], "N": [{"id": ""}, {"id": None}, {}]}

    def run_push(self, msg, saved_folder="fa2"):
        from unittest import mock
        seen = {}
        folders = self.FOLDERS

        class C:
            def library_folders(self, lib):
                return folders[lib]

        def push(client, chosen, opts, emit):
            seen.update(libraryId=opts["libraryId"], folderId=opts["folderId"])
            return {"books": 0}
        with tempfile.TemporaryDirectory() as dev:
            (Path(dev) / "AUDIOBOOKS").mkdir()
            (Path(dev) / "AUDIOBOOKS" / "x.m4a").write_bytes(b"x")
            (Path(dev) / ".absh").mkdir()           # a player synced to before
            with mock.patch.object(H, "client_for", lambda cfg: C()), \
                    mock.patch.object(H.sync_mod, "push", push), \
                    mock.patch.object(H.config_mod, "config_path",
                                      lambda p=None: Path(dev) / "no-config.json"):
                H.cmd_push(dict(msg, devicePath=dev, subdir="AUDIOBOOKS",
                                folderId=saved_folder), lambda e: None)
        return seen

    def test_the_saved_folder_on_its_own_library(self):
        self.assertEqual(self.run_push({"libraryId": "A"}),
                         {"libraryId": "A", "folderId": "fa2"})

    def test_another_library_gets_its_own_first_folder(self):
        self.assertEqual(self.run_push({"libraryId": "B"}),
                         {"libraryId": "B", "folderId": "fb1"})

    def test_no_saved_folder_takes_the_first(self):
        self.assertEqual(self.run_push({"libraryId": "A"}, saved_folder=""),
                         {"libraryId": "A", "folderId": "fa1"})

    def test_a_library_with_no_folder_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no folder"):
            self.run_push({"libraryId": "E"})

    def test_a_folder_with_no_id_is_not_one_to_upload_to(self):
        # No folder saved, and a folder with no id would match it.
        self.assertEqual(self.run_push({"libraryId": "M"}, saved_folder=""),
                         {"libraryId": "M", "folderId": "fm1"})

    def test_a_library_whose_folders_have_no_ids_is_refused(self):
        with self.assertRaisesRegex(ValueError, "no folder"):
            self.run_push({"libraryId": "N"})


class TestMalformedFrames(unittest.TestCase):
    """What the browser would never send, but a pipe can carry: a frame that is
    not a request, or a length no request has. Either is treated as a broken
    connection - one error, then the host ends - rather than a thread dying
    and leaving the host waiting for work that will never come."""

    def test_a_frame_that_is_not_an_object_is_malformed(self):
        for body in ([1, 2], "ping", 3, None):
            with self.subTest(body=body), self.assertRaises(ValueError):
                H.read_msg(io.BytesIO(frame([body])))

    def test_a_length_over_the_cap_is_refused_before_reading_it(self):
        read = []

        class Counting(io.BytesIO):
            def read(self, n=-1):
                read.append(n)
                return super().read(n)

        stream = Counting(struct.pack("<I", H.MAX_REQUEST + 1) + b"{}")
        with self.assertRaises(ValueError):
            H.read_msg(stream)
        self.assertEqual(read, [4], "nothing past the length is read")

    def _host(self, raw):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        env = dict(os.environ, ABSH_CONFIG=str(tmp / "none.json"))
        p = subprocess.run([sys.executable, str(HOST_SCRIPT)], input=raw,
                           capture_output=True, timeout=30, env=env)
        return p, unframe(p.stdout)

    def test_a_non_object_frame_ends_the_host_instead_of_hanging_it(self):
        # The ping after it is never read: the stream is not to be trusted
        # past a frame that made no sense.
        p, replies = self._host(frame([[1, 2], {"cmd": "ping"}]))
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:600])
        self.assertEqual(len(replies), 1)
        self.assertFalse(replies[0]["ok"])
        self.assertIn("malformed", replies[0]["error"])

    def test_an_absurd_length_ends_the_host_instead_of_buffering_it(self):
        p, replies = self._host(struct.pack("<I", 0xFFFFFFF0) + b"{}")
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:600])
        self.assertEqual(len(replies), 1)
        self.assertIn("malformed", replies[0]["error"])

    def test_json_nested_past_the_parser_is_malformed_too(self):
        body = b"[" * 200000
        p, replies = self._host(struct.pack("<I", len(body)) + body)
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:600])
        self.assertIn("malformed", replies[0]["error"])


class TestReplySize(unittest.TestCase):
    """Chrome and Firefox both drop a message from the helper over 1 MB and
    close the port with it. A library of a few thousand books makes a status
    reply that big, so such a reply crosses in parts when the request says it
    can take them, and is refused in words when it cannot."""

    def test_write_msg_refuses_rather_than_sends_an_oversize_frame(self):
        buf = io.BytesIO()
        with self.assertRaises(H.ReplyTooLarge):
            H.write_msg({"x": "a" * H.MAX_REPLY}, buf)
        self.assertEqual(buf.getvalue(), b"", "nothing half-written")

    def test_a_reply_that_fits_goes_as_one_frame_either_way(self):
        for parts in (True, False):
            buf = io.BytesIO()
            H.write_reply({"ok": True, "event": "done", "rid": 4}, 4, parts, buf)
            self.assertEqual(unframe(buf.getvalue()), [{"ok": True, "event": "done", "rid": 4}])

    def test_a_big_reply_crosses_in_parts_that_each_fit(self):
        reply = {"ok": True, "event": "done", "rid": 9,
                 "rows": ["é\"\\ " * 50 + str(i) for i in range(5000)]}
        buf = io.BytesIO()
        H.write_reply(reply, 9, True, buf)
        raw, frames, i = buf.getvalue(), [], 0
        while i < len(raw):
            n = struct.unpack("<I", raw[i:i + 4])[0]
            self.assertLessEqual(n, H.MAX_REPLY)
            frames.append(json.loads(raw[i + 4:i + 4 + n]))
            i += 4 + n
        *parts, done = frames
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(f["event"] == "part" and f["rid"] == 9 for f in parts))
        self.assertEqual(done, {"event": "done", "rid": 9, "parts": len(parts)})
        self.assertEqual(json.loads("".join(f["part"] for f in parts)), reply)

    def test_a_big_reply_to_a_caller_that_cannot_take_parts_is_a_refusal(self):
        buf = io.BytesIO()
        H.write_reply({"ok": True, "event": "done", "rid": 2, "x": "a" * H.MAX_REPLY},
                      2, False, buf)
        [r] = unframe(buf.getvalue())
        self.assertEqual((r["ok"], r["event"], r["rid"]), (False, "done", 2))
        self.assertIn("1 MB", r["error"])


class TestBigLibrary(unittest.TestCase):
    """5,000 books, through the real host, against a stand-in server."""

    N = 5000

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        n = cls.N

        class Abs(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if "/items" in self.path:
                    body = {"results": [{
                        "id": f"li_{i:05d}", "relPath": f"Author {i}/Book {i}", "size": 123456789,
                        "media": {"numTracks": 12, "duration": 45678.9, "metadata": {
                            "title": f"A Reasonably Long Book Title, Number {i}",
                            "subtitle": "Being the Further Adventures of Somebody",
                            "authorName": "Firstname Lastname, Other Author",
                            "narratorName": "Some Narrator, Another Narrator",
                            "seriesName": f"A Series Name #{i % 7}",
                            "publishedYear": "2001"}}} for i in range(n)]}
                else:
                    body = {"libraries": [{"id": "lib1", "name": "Books", "mediaType": "book"}]}
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Abs)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.tmp = Path(tempfile.mkdtemp())
        (cls.tmp / "dev" / "AUDIOBOOKS").mkdir(parents=True)
        cls.env = dict(os.environ, ABSH_CONFIG=str(cls.tmp / "none.json"))
        cls.req = {"cmd": "status", "readTags": False, "libraryId": "lib1",
                   "absUrl": f"http://127.0.0.1:{cls.srv.server_address[1]}",
                   "apiKey": "k", "devicePath": str(cls.tmp / "dev")}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_host(self, msgs):
        p = subprocess.run([sys.executable, str(HOST_SCRIPT)], input=frame(msgs),
                           capture_output=True, timeout=120, env=self.env)
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:600])
        raw, out, i = p.stdout, [], 0
        while i < len(raw):
            n = struct.unpack("<I", raw[i:i + 4])[0]
            self.assertLessEqual(n, H.MAX_REPLY, "a frame the browser would drop")
            out.append(json.loads(raw[i + 4:i + 4 + n]))
            i += 4 + n
        return out

    def test_the_whole_shelf_arrives_in_parts(self):
        frames = self.run_host([{**self.req, "rid": 1, "parts": True}])
        parts = [f for f in frames if f.get("event") == "part"]
        [done] = [f for f in frames if f.get("event") == "done"]
        self.assertEqual(done["parts"], len(parts))
        text = "".join(f["part"] for f in parts)
        self.assertGreater(len(text), H.MAX_REPLY, "big enough to need parts")
        reply = json.loads(text)
        self.assertTrue(reply["ok"], reply.get("error"))
        self.assertEqual(len(reply["serverOnly"]), self.N)
        self.assertEqual(reply["rid"], 1)

    def test_an_older_extension_hears_why_and_the_helper_carries_on(self):
        frames = self.run_host([{**self.req, "rid": 1}, {"cmd": "ping", "rid": 2}])
        by_rid = {f["rid"]: f for f in frames}
        self.assertFalse(by_rid[1]["ok"])
        self.assertIn("1 MB", by_rid[1]["error"])
        self.assertTrue(by_rid[2]["ok"])
