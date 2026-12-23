"""Watching for volumes coming and going.

The point of absh/mounts.py is that the page stops asking. So the test that
matters is not "does the code run" but "does a real mount actually wake it" -
which is why the Linux case here mounts something for real and waits, rather
than calling the callback itself and checking it was called.
"""
import os
import shutil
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
from absh import mounts as M  # noqa: E402


def can_mount():
    """Whether this machine will let the test mount anything."""
    if not sys.platform.startswith("linux") or not shutil_which("mount"):
        return False
    # A directory of its own, not a fixed name: two suites running at once on
    # one machine would otherwise mount over and unmount each other's probe.
    base = Path(tempfile.mkdtemp(prefix="absh-mount-probe-"))
    src, dst = base / "src", base / "dst"
    src.mkdir()
    dst.mkdir()
    ok = subprocess.run(["mount", "--bind", str(src), str(dst)],
                        capture_output=True).returncode == 0
    if ok:
        subprocess.run(["umount", str(dst)], capture_output=True)
    shutil.rmtree(base, ignore_errors=True)
    return ok


def shutil_which(name):
    return shutil.which(name)


def scratch(test):
    """A directory only this test uses, removed afterwards.

    Fixed names under /tmp were shared by every suite running on the machine
    at once, and these tests create and delete the very directories they
    watch: one run's cleanup failed the other's assertions."""
    base = Path(tempfile.mkdtemp(prefix="absh-mounts-"))
    test.addCleanup(shutil.rmtree, base, ignore_errors=True)
    return base


class Snapshot(unittest.TestCase):
    def test_reports_the_roots_it_would_offer(self):
        """The thing compared is what the user would be offered as a device."""
        base = scratch(self)
        one, two = base / "one", base / "two"
        one.mkdir()
        os.environ["ABSH_DEVICE_ROOTS"] = f"{one}{os.pathsep}{two}"
        try:
            paths = lambda: [p for p, _ in M._snapshot()]   # noqa: E731
            self.assertEqual(paths(), [str(one)])
            two.mkdir()
            self.assertEqual(paths(), sorted([str(one), str(two)]))
        finally:
            os.environ.pop("ABSH_DEVICE_ROOTS", None)

    def test_a_volume_mounted_on_a_folder_already_there_changes_it(self):
        """An fstab entry mounts the player on /mnt/player, which is there
        whether or not anything is mounted on it. The list of folders does not
        move, so the snapshot has to say what is mounted on each."""
        base = scratch(self)
        os.environ["ABSH_DEVICE_ROOTS"] = str(base)
        real_stat = os.stat
        mounted = [False]

        def stat(p, *a, **kw):
            st = real_stat(p, *a, **kw)
            if str(p) == str(base) and mounted[0]:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev + 1) + tuple(st)[3:])
            return st
        try:
            with mock.patch.object(M.os, "stat", stat):
                before = M._snapshot()
                mounted[0] = True
                self.assertNotEqual(M._snapshot(), before)
        finally:
            os.environ.pop("ABSH_DEVICE_ROOTS", None)

    def test_says_when_it_is_reduced_to_polling(self):
        # The caller reports this to the extension, so it has to be honest
        # rather than optimistic: Windows has no event worth the ctypes.
        self.assertTrue(M.is_polling("win32"))
        self.assertTrue(M.is_polling("sunos5"))


class Fallback(unittest.TestCase):
    """The timer path, which is what Windows runs."""

    def test_compares_the_thing_the_answer_depends_on(self):
        """The cheap Windows check is only cheap when it is also correct.

        A drive bitmask says nothing about whether a named folder has appeared,
        and naming one is exactly what ABSH_DEVICE_ROOTS does - so that case
        has to fall back to comparing the roots however cheap the bitmask is.
        This ran green on Linux and failed on Windows, because the platform
        chooses the reader.
        """
        os.environ.pop("ABSH_DEVICE_ROOTS", None)
        self.assertIs(M._fallback_reader("win32"), M._drive_bitmask)
        self.assertIs(M._fallback_reader("linux"), M._snapshot)
        base = scratch(self)
        os.environ["ABSH_DEVICE_ROOTS"] = str(base)
        try:
            self.assertIs(M._fallback_reader("win32"), M._snapshot)
        finally:
            os.environ.pop("ABSH_DEVICE_ROOTS", None)

    def test_fires_only_when_the_set_changes(self):
        base = scratch(self)
        one, two = base / "one", base / "two"
        one.mkdir()
        os.environ["ABSH_DEVICE_ROOTS"] = f"{one}{os.pathsep}{two}"
        hits, stop = [], threading.Event()
        t = threading.Thread(
            target=M._watch_fallback,
            args=(lambda: hits.append(1), stop), kwargs={"interval": 0.05},
            daemon=True)
        t.start()
        try:
            time.sleep(0.2)
            self.assertEqual(hits, [], "fired without anything changing")
            two.mkdir()
            deadline = time.time() + 3
            while not hits and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(hits, "a new volume did not wake it")
        finally:
            stop.set()
            os.environ.pop("ABSH_DEVICE_ROOTS", None)


@unittest.skipUnless(can_mount(), "needs to be able to mount (root, Linux)")
class RealMount(unittest.TestCase):
    """A real mount and a real unmount, through the real kernel event.

    Everything else about this feature can be right while the one thing that
    matters is wrong, and only an actual mount tells you. /mnt is one of the
    directories absh looks in for a player, so mounting there is also what the
    user's automounter effectively does.
    """

    def setUp(self):
        # Unique names, under /mnt as a player would be: with one fixed name,
        # a second suite running at the same time mounted over this one's
        # mount point and unmounted it from under it.
        # Made by the test, after the watcher starts, as an automounter would:
        # a directory already under /mnt is already one of the roots, and
        # mounting on it changes nothing the watcher reports.
        self.src = scratch(self)
        self.dst = Path("/mnt") / f"absh-real-player-{os.getpid()}-{id(self):x}"
        self.hits = []
        self.stop = M.watch_in_background(lambda: self.hits.append(time.time()))
        time.sleep(0.4)                  # let the watcher reach the kernel

    def tearDown(self):
        self.stop.set()
        subprocess.run(["umount", str(self.dst)], capture_output=True)
        if self.dst.exists():
            self.dst.rmdir()

    def wait(self, seconds=5):
        deadline = time.time() + seconds
        while not self.hits and time.time() < deadline:
            time.sleep(0.05)
        return bool(self.hits)

    def test_a_mount_wakes_it_and_an_unmount_wakes_it_again(self):
        self.dst.mkdir()
        subprocess.run(["mount", "--bind", str(self.src), str(self.dst)],
                       check=True, capture_output=True)
        self.assertTrue(self.wait(), "mounting a volume did not wake the watcher")

        self.hits.clear()
        subprocess.run(["umount", str(self.dst)], check=True, capture_output=True)
        # The automounter removes the directory after unmounting, which is the
        # change that matters and lands after the kernel event - the reason
        # _settle looks a second time.
        self.dst.rmdir()
        self.assertTrue(self.wait(), "unmounting a volume did not wake the watcher")

    def test_a_mount_on_a_folder_that_was_already_there_wakes_it(self):
        """/mnt/player from fstab: the folder is there before and after, and
        only what is mounted on it changes."""
        self.stop.set()
        self.dst.mkdir(exist_ok=True)
        time.sleep(0.6)                  # the old watcher is gone
        self.hits.clear()
        self.stop = M.watch_in_background(lambda: self.hits.append(time.time()))
        time.sleep(0.4)
        subprocess.run(["mount", "--bind", str(self.src), str(self.dst)],
                       check=True, capture_output=True)
        self.assertTrue(self.wait(), "a mount on an existing folder did not wake the watcher")
        self.hits.clear()
        subprocess.run(["umount", str(self.dst)], check=True, capture_output=True)
        self.assertTrue(self.wait(), "unmounting it, folder left in place, did not wake it")


if __name__ == "__main__":
    unittest.main()
