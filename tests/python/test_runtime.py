"""The helper's own Python environment (absh/runtime.py), without building one.

A real build downloads from PyPI; tests/python/test_update_from_release.py
does that, end to end. Here: which environment a copy wants, when one counts
as ready, what a failed build leaves behind and says, and that a helper
started on another Python moves into a ready environment and otherwise
carries on where it is.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import runtime  # noqa: E402


def made_venv(path):
    """What `python -m venv path` leaves, as far as a build looks: its
    python. A build checks the environment is ready before it points the
    launcher at it."""
    py = runtime.env_python(Path(path))
    py.parent.mkdir(parents=True)
    py.write_bytes(b"")


class RuntimeCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="absh-rt-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "absh").mkdir()
        shutil.copy2(ROOT / "absh" / "runtime.py", self.root / "absh" / "runtime.py")
        (self.root / "absh" / "requirements.txt").write_bytes(b"pynacl==1 \\\n  --hash=sha256:00\n")
        (self.root / "absh" / "requirements-pip.txt").write_bytes(b"pip==1 \\\n  --hash=sha256:00\n")

    def fake_env(self, key=None, python=None, version=None):
        """A built environment as far as anything but running it can tell.
        `version`: the (major, minor) of another Python it was built for."""
        if version:
            key = runtime.key_for(self.root, version, sys.implementation.name)
        key = key or runtime.key_for(self.root)
        env = runtime.env_base(self.root) / key
        py = runtime.env_python(env)
        py.parent.mkdir(parents=True)
        if python:
            py.write_text(python)
            py.chmod(0o755)
        else:
            py.write_bytes(b"")
        v = version or sys.version_info[:2]
        (env / runtime.STAMP).write_text(json.dumps({
            "key": key, "base": sys.executable, "python": f"{v[0]}.{v[1]}",
            "implementation": sys.implementation.name}))
        runtime.record_base(env, sys.executable)
        return env

    def base_gone(self, env):
        """As after its Python is uninstalled. On Windows the environment's
        python.exe is a redirector to that Python and outlives it, so its
        being there says nothing; what it was made from is recorded."""
        gone = str(self.root / "uninstalled" / Path(sys.executable).name)
        stamp = json.loads((env / runtime.STAMP).read_text())
        (env / runtime.STAMP).write_text(json.dumps(dict(stamp, base=gone)))
        runtime.record_base(env, gone)
        return gone


class Keys(RuntimeCase):
    def test_one_environment_per_requirements_and_python(self):
        a = runtime.key_for(self.root, (3, 12), "cpython")
        self.assertEqual(a, runtime.key_for(self.root, (3, 12), "cpython"))
        self.assertNotEqual(a, runtime.key_for(self.root, (3, 13), "cpython"))
        (self.root / "absh" / "requirements.txt").write_bytes(b"pynacl==2\n")
        self.assertNotEqual(a, runtime.key_for(self.root, (3, 12), "cpython"))

    def test_line_endings_do_not_make_another_environment(self):
        lf = runtime.key_for(self.root)
        req = self.root / "absh" / "requirements.txt"
        req.write_bytes(req.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(runtime.key_for(self.root), lf)

    def test_a_new_pip_pin_makes_another_environment(self):
        a = runtime.key_for(self.root, (3, 12), "cpython")
        (self.root / "absh" / "requirements-pip.txt").write_bytes(b"pip==2\n")
        self.assertNotEqual(a, runtime.key_for(self.root, (3, 12), "cpython"))

    def test_no_requirements_no_environment(self):
        (self.root / "absh" / "requirements.txt").unlink()
        self.assertIsNone(runtime.key_for(self.root))
        self.assertEqual(runtime.status(self.root)["state"], "missing")


class Ready(RuntimeCase):
    def test_ready_only_with_its_stamp_and_its_python(self):
        self.assertIsNone(runtime.ready_env(self.root))
        env = self.fake_env()
        self.assertEqual(runtime.ready_env(self.root), env)
        self.assertEqual(runtime.status(self.root)["state"], "ready")
        runtime.env_python(env).unlink()          # the Python it came from went
        self.assertIsNone(runtime.ready_env(self.root))

    def test_not_ready_once_the_python_it_came_from_is_gone(self):
        env = self.fake_env()
        self.base_gone(env)
        self.assertTrue(runtime.env_python(env).exists())     # the redirector
        self.assertIsNone(runtime.ready_env(self.root))
        self.assertEqual(runtime.status(self.root)["state"], "missing")

    def test_not_ready_once_its_pyvenv_home_is_gone(self):
        env = self.fake_env()
        (env / "pyvenv.cfg").write_text(
            f"home = {self.root / 'uninstalled'}\ninclude-system-site-packages = false\n")
        self.assertIsNone(runtime.ready_env(self.root))
        (env / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n")
        self.assertEqual(runtime.ready_env(self.root), env)

    def test_not_ready_without_the_record_the_launcher_reads(self):
        # The launcher takes the environment only with it; a helper that
        # counted the environment as ready without it would never repair it.
        env = self.fake_env()
        (env / runtime.BASE).unlink()
        self.assertIsNone(runtime.ready_env(self.root))

    def test_a_build_replaces_an_environment_whose_python_is_gone(self):
        env = self.fake_env(key=runtime.key_for(self.root, (3, 12), "cpython"))
        self.base_gone(env)
        ran = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            ran.append(argv)
            if "venv" in argv:
                made_venv(argv[-1])
            out = b"cpython 3 12\n" if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)

        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            self.assertEqual(runtime.build(self.root, base=sys.executable), env)
        self.assertTrue([a for a in ran if "venv" in a])
        self.assertEqual(runtime.recorded_base(env), sys.executable)

    def test_a_half_built_environment_is_not_ready(self):
        env = self.fake_env()
        (env / runtime.STAMP).unlink()
        self.assertIsNone(runtime.ready_env(self.root))

    def test_another_requirements_files_environment_is_not_this_ones(self):
        self.fake_env()
        (self.root / "absh" / "requirements.txt").write_bytes(b"keyring==1\n")
        self.assertIsNone(runtime.ready_env(self.root))


class AnotherPython(RuntimeCase):
    """`python3 -m absh.cli` run with a Python other than the one the
    environment was built for: that Python has no environment of its own,
    and the one `current` names serves it, as the CLI is pure Python."""

    OTHER = (3, 99)

    def test_the_environment_current_names_serves_another_python(self):
        env = self.fake_env(version=self.OTHER)
        runtime._point(self.root, env.name)
        self.assertIsNone(runtime.ready_env(self.root))
        self.assertEqual(runtime.current_env(self.root), (env, None))

    def test_not_once_the_python_it_came_from_is_gone(self):
        env = self.fake_env(version=self.OTHER)
        runtime._point(self.root, env.name)
        gone = self.base_gone(env)
        found, why = runtime.current_env(self.root)
        self.assertIsNone(found)
        self.assertIn(gone, why)

    def test_not_one_built_for_other_requirements(self):
        env = self.fake_env(version=self.OTHER)
        runtime._point(self.root, env.name)
        (self.root / "absh" / "requirements.txt").write_bytes(b"keyring==1\n")
        found, why = runtime.current_env(self.root)
        self.assertIsNone(found)
        self.assertIn("requirements", why)

    def test_nothing_built_yet(self):
        found, why = runtime.current_env(self.root)
        self.assertIsNone(found)
        self.assertTrue(why)

    def test_update_says_why_when_the_helpers_environment_cannot_serve_it(self):
        from absh import update
        env = self.fake_env(version=self.OTHER)
        runtime._point(self.root, env.name)
        gone = self.base_gone(env)
        why = update._no_verifier(self.root)
        self.assertNotIn("It is built when the helper starts", why)
        self.assertIn(f"{sys.version_info[0]}.{sys.version_info[1]}", why)
        self.assertIn(gone, why)

    def test_update_without_any_environment_says_it_is_not_set_up(self):
        from absh import update
        self.assertIn("not set up", update._no_verifier(self.root))


class BaseUpgraded(RuntimeCase):
    """The Python an environment was made from moved on to another version
    under the same path: `brew upgrade`, or a distribution upgrade, takes
    /usr/bin/python3 from 3.12 to 3.13. On POSIX the environment's python
    is a link to that path, so it runs 3.13 now, but its packages are in
    lib/python3.12, which 3.13 does not read. It is not ready, and a
    helper running in it builds the one for 3.13."""

    OTHER = (3, 99)

    def pointed(self, **kw):
        env = self.fake_env(version=self.OTHER, **kw)
        runtime._point(self.root, env.name)
        return env

    def activate_in(self, env, reexec=False):
        started = []
        with mock.patch.dict(os.environ), \
                mock.patch.object(runtime.sys, "prefix", str(env)), \
                mock.patch.object(runtime, "build_in_background",
                                  side_effect=lambda *a, **k: started.append(a) or True):
            os.environ.pop(runtime._REEXEC, None)
            if reexec:
                os.environ[runtime._REEXEC] = "1"
            runtime.activate(self.root, argv=["host.py"], auto_build=True)
        return started

    def test_not_ready_from_inside_once_it_runs_another_version(self):
        env = self.pointed()
        with mock.patch.object(runtime.sys, "prefix", str(env)):
            self.assertIsNone(runtime.ready_env(self.root, env.name))
            found, why = runtime.current_env(self.root)
        self.assertIsNone(found)
        self.assertIn(f"{sys.version_info[0]}.{sys.version_info[1]}", why)
        self.assertEqual(runtime.current_env(self.root), (env, None))   # from outside

    def test_not_ready_when_pyvenv_cfg_names_another_version(self):
        env = self.pointed()
        (env / "pyvenv.cfg").write_text("home = /x\nversion = 3.98.1\n".replace(
            "/x", str(Path(sys.executable).parent)))
        self.assertIsNone(runtime.ready_env(self.root, env.name))
        (env / "pyvenv.cfg").write_text(
            f"home = {Path(sys.executable).parent}\nversion_info = 3.99.0.final.0\n")
        self.assertEqual(runtime.ready_env(self.root, env.name), env)

    @unittest.skipIf(os.name == "nt", "the environment's python is a link on POSIX only")
    def test_not_ready_when_its_python_now_links_to_another_version(self):
        env = self.pointed()
        py = runtime.env_python(env)
        py.unlink()
        real = self.root / "bin" / "python3.98"
        real.parent.mkdir()
        real.write_text("")
        py.symlink_to(real)
        self.assertIsNone(runtime.ready_env(self.root, env.name))
        real.rename(real.with_name("python3.99"))
        py.unlink()
        py.symlink_to(real.with_name("python3.99"))
        self.assertEqual(runtime.ready_env(self.root, env.name), env)

    def test_a_helper_running_in_it_builds_the_one_for_its_python(self):
        env = self.pointed()
        self.assertTrue(self.activate_in(env))

    def test_so_does_one_moved_into_it_from_another_python(self):
        env = self.pointed()
        self.assertTrue(self.activate_in(env, reexec=True))

    def test_one_that_still_fits_builds_nothing(self):
        env = self.fake_env()
        runtime._point(self.root, env.name)
        self.assertFalse(self.activate_in(env))
        self.assertFalse(self.activate_in(env, reexec=True))


def _two_pythons():
    """Two CPython interpreters of different minor versions on this machine,
    or None."""
    seen = {}
    for name in ("python3.9", "python3.10", "python3.11", "python3.12",
                 "python3.13", "python3.14"):
        exe = shutil.which(name)
        if exe and not exe.startswith(sys.prefix):
            seen[name] = exe
        if len(seen) == 2:
            return list(seen.values())
    return None


@unittest.skipIf(os.name == "nt", "the environment's python is a link on POSIX only")
@unittest.skipUnless(_two_pythons(), "needs two Python versions")
class BaseUpgradedForReal(RuntimeCase):
    """As a reviewer found it: an environment made from an unversioned
    python3 link, the link then pointed at a newer Python."""

    def test_the_next_start_builds_the_one_for_the_new_python(self):
        old, new = _two_pythons()
        link = self.root / "bin" / "python3"
        link.parent.mkdir()
        link.symlink_to(old)
        probe = "import sys; print(sys.implementation.name, *sys.version_info[:2])"
        impl, major, minor = subprocess.run(
            [str(link), "-c", probe], capture_output=True, text=True,
            check=True).stdout.split()
        key = runtime.key_for(self.root, (int(major), int(minor)), impl)
        env = runtime.env_base(self.root) / key
        subprocess.run([str(link), "-m", "venv", "--without-pip", str(env)], check=True)
        runtime.record_base(env, str(link))
        (env / runtime.STAMP).write_text(json.dumps({
            "key": key, "base": str(link), "python": f"{major}.{minor}",
            "implementation": impl}))
        runtime._point(self.root, key)
        self.assertEqual(runtime.ready_env(self.root, key), env)
        # A framework Python (python.org on macOS) makes the venv link to its
        # own binary, not through the link it was started by, so moving the
        # link changes nothing there and there is nothing to test.
        chain, at = [], runtime.env_python(env)
        while at.is_symlink() and len(chain) < 10:
            at = at.parent / os.readlink(at)
            chain.append(str(at))
        if str(link) not in chain:
            self.skipTest("this Python's venv does not run through the link")

        link.unlink()
        link.symlink_to(new)                    # brew upgrade
        self.assertIsNone(runtime.ready_env(self.root, key))
        self.assertIsNone(runtime.current_env(self.root)[0])
        code = (f"import sys; sys.path.insert(0, {str(self.root / 'absh')!r}); "
                "import runtime; "
                "runtime.build_in_background = lambda *a, **k: print('build started'); "
                f"runtime.activate({str(self.root)!r}, argv=['host.py'], auto_build=True); "
                "print('stayed')")
        env_vars = dict(os.environ)
        env_vars.pop(runtime._REEXEC, None)
        # As the launcher runs it, and as a helper started by another
        # Python ends up in it.
        for extra in ({}, {runtime._REEXEC: "1"}):
            p = subprocess.run([str(runtime.env_python(env)), "-c", code],
                               capture_output=True, text=True, timeout=60,
                               env=dict(env_vars, **extra))
            self.assertEqual(p.stdout.split(), ["build", "started", "stayed"], p.stderr)


class Fails(RuntimeCase):
    def test_a_python_that_cannot_make_a_venv_says_what_to_install(self):
        # A Debian Python without python3-venv: `-m venv` fails.
        fake = self.root / "fakepy.py"
        fake.write_text(textwrap.dedent("""\
            import sys
            if "-c" in sys.argv:
                print(sys.implementation.name, *sys.version_info[:2])
            else:
                sys.exit("Error: ensurepip is not available")
        """))
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_as(fake)):
            with self.assertRaises(runtime.EnvError) as e:
                runtime.build(self.root, base="python-under-test")
        self.assertIn("python3-venv", str(e.exception))
        st = runtime.status(self.root)
        self.assertEqual(st["state"], "failed")
        self.assertIn("ensurepip", st["reason"])
        # Nothing half-built is left for a launcher to pick up, and no lock.
        left = sorted(p.name for p in runtime.env_base(self.root).iterdir())
        self.assertEqual(left, [runtime.LOG, runtime.FAILURE])

    @staticmethod
    def run_as(script):
        real = subprocess.run

        def run(argv, **kw):
            return real([sys.executable, str(script), *map(str, argv[1:])], **kw)
        return run

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("ABSH_ENV_BUILD", None)

    def test_a_recent_failure_is_not_retried_in_the_background(self):
        runtime._record_failure(self.root, runtime.key_for(self.root), "no network")
        with mock.patch.object(runtime.subprocess, "Popen") as popen:
            self.assertFalse(runtime.build_in_background(self.root))
        popen.assert_not_called()

    def test_an_old_failure_is(self):
        runtime._record_failure(self.root, runtime.key_for(self.root), "no network")
        old = time.time() - runtime.RETRY_AFTER - 1
        data = json.loads((runtime.env_base(self.root) / runtime.FAILURE).read_text())
        data["time"] = old
        (runtime.env_base(self.root) / runtime.FAILURE).write_text(json.dumps(data))
        with mock.patch.object(runtime.subprocess, "Popen") as popen:
            self.assertTrue(runtime.build_in_background(self.root))
        argv = popen.call_args.args[0]
        self.assertEqual(argv[-2:], ["build", str(self.root)])
        # Never on the browser's channel.
        self.assertEqual(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)

    def test_a_running_build_is_not_started_twice(self):
        runtime.env_base(self.root).mkdir()
        (runtime.env_base(self.root) / runtime.LOCK).write_text(str(os.getpid()))
        self.assertEqual(runtime.status(self.root)["state"], "building")
        with mock.patch.object(runtime.subprocess, "Popen") as popen:
            self.assertFalse(runtime.build_in_background(self.root))
        popen.assert_not_called()

    def test_a_dead_builds_lock_is_taken_over(self):
        runtime.env_base(self.root).mkdir()
        lock = runtime.env_base(self.root) / runtime.LOCK
        lock.write_text("1")
        old = time.time() - runtime.STALE_LOCK - 1
        os.utime(lock, (old, old))
        self.assertIsNotNone(runtime._take_lock(self.root))


class BuildRaces(RuntimeCase):
    """What a build does when another finished first, and what it leaves
    when it fails in a way nobody planned for."""

    def run_mock(self, make_python=True):
        ran = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            ran.append(argv)
            if "venv" in argv:
                py = runtime.env_python(Path(argv[-1]))
                py.parent.mkdir(parents=True)
                if make_python:
                    py.write_bytes(b"")
            # This Python, so status() and build_in_background() look for
            # the key the build makes.
            out = (f"{sys.implementation.name} {sys.version_info[0]} "
                   f"{sys.version_info[1]}\n").encode() \
                if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        return run, ran

    def test_a_build_that_waited_for_the_lock_uses_what_the_other_built(self):
        # A waits for B's lock. B finishes and lets go between A's last look
        # at ready_env and A's taking the lock. A must not build the same
        # key again: that would rmtree the environment B's helpers now run.
        key = runtime.key_for(self.root)
        real_take = runtime._take_lock
        other = {}

        def take(root):
            if not other:
                other["env"] = self.fake_env()      # B, done
                (other["env"] / "in-use").write_text("")
            return real_take(root)

        run, ran = self.run_mock()
        with mock.patch.object(runtime, "_take_lock", side_effect=take), \
                mock.patch.object(runtime.subprocess, "run", side_effect=run):
            self.assertEqual(runtime.build(self.root, base=sys.executable),
                             runtime.env_base(self.root) / key)
        self.assertFalse([a for a in ran if "venv" in a])
        self.assertTrue((other["env"] / "in-use").exists())
        self.assertFalse((runtime.env_base(self.root) / runtime.LOCK).exists())
        self.assertEqual(runtime.pointed_key(self.root), key)

    def test_force_still_builds_after_taking_the_lock(self):
        self.fake_env()
        run, ran = self.run_mock()
        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            runtime.build(self.root, base=sys.executable, force=True)
        self.assertTrue([a for a in ran if "venv" in a])

    def test_an_unexpected_error_is_recorded_as_a_failure(self):
        # Not an EnvError: a full disk as the build writes its records, say.
        # Without a record of it, every start of the helper would start the
        # whole build again at once.
        run, _ = self.run_mock()
        full = OSError(28, "No space left on device")
        with mock.patch.object(runtime.subprocess, "run", side_effect=run), \
                mock.patch.object(runtime, "record_base", side_effect=full):
            with self.assertRaises(runtime.EnvError):
                runtime.build(self.root, base=sys.executable)
        st = runtime.status(self.root)
        self.assertEqual(st["state"], "failed", st)
        self.assertIn("No space left", st["reason"])
        self.assertFalse((runtime.env_base(self.root) / runtime.LOCK).exists())
        with mock.patch.dict(os.environ), \
                mock.patch.object(runtime.subprocess, "Popen") as popen:
            os.environ.pop("ABSH_ENV_BUILD", None)
            self.assertFalse(runtime.build_in_background(self.root))
        popen.assert_not_called()

    def test_one_built_but_not_ready_is_a_failure(self):
        # Built to the end, but with no python in it: the launcher would
        # not take it, and the helper would not count it as ready.
        run, _ = self.run_mock(make_python=False)
        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            with self.assertRaises(runtime.EnvError) as e:
                runtime.build(self.root, base=sys.executable)
        self.assertIn("not ready", str(e.exception))
        self.assertEqual(runtime.status(self.root)["state"], "failed")
        self.assertIsNone(runtime.pointed_key(self.root))


def dead_pid():
    """The pid of a process that has exited (and been reaped)."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class OldPip(RuntimeCase):
    """A Python whose own pip is too old for the pinned wheels' tags gets the
    pinned pip first; a copy without that pin is refused, not built with
    whatever pip there is."""

    def test_without_the_pip_pin_nothing_is_built(self):
        (self.root / "absh" / "requirements-pip.txt").unlink()
        ran = []
        with mock.patch.object(runtime.subprocess, "run",
                               side_effect=lambda argv, **kw: ran.append(argv) or
                               subprocess.CompletedProcess(argv, 0, stdout=b"cpython 3 12\n")):
            with self.assertRaises(runtime.EnvError) as e:
                runtime.build(self.root, base=sys.executable)
        self.assertIn("requirements-pip.txt", str(e.exception))
        self.assertFalse([a for a in ran if "venv" in map(str, a)])

    def test_the_shipped_pin_is_hashed_and_covers_every_supported_python(self):
        text = (ROOT / "absh" / "requirements-pip.txt").read_text()
        pins = [ln for ln in text.splitlines() if ln.startswith("pip==")]
        self.assertTrue(pins)
        self.assertIn("--hash=sha256:", text)
        # uv's --universal output: one pin for 3.9, one for later, or one for all.
        markers = sorted(ln.partition(";")[2].strip(" \\") for ln in pins)
        self.assertIn(markers, ([""], ["python_full_version < '3.10'",
                                       "python_full_version >= '3.10'"]))


class Lock(RuntimeCase):
    """A build holds absh-venv/build.lock, which names its pid. A lock whose
    builder has died is free at once, whatever its age; a live builder keeps
    its lock fresh for as long as it runs, however long that is."""

    def lock(self, pid, age=0):
        runtime.env_base(self.root).mkdir(exist_ok=True)
        lock = runtime.env_base(self.root) / runtime.LOCK
        lock.write_text(str(pid))
        if age:
            t = time.time() - age
            os.utime(lock, (t, t))
        return lock

    def test_this_process_is_alive_and_an_exited_one_is_not(self):
        self.assertTrue(runtime._alive(os.getpid()))
        self.assertFalse(runtime._alive(dead_pid()))
        self.assertFalse(runtime._alive(0))
        self.assertFalse(runtime._alive(-1))

    def test_a_killed_builders_fresh_lock_is_free(self):
        self.lock(dead_pid())
        self.assertFalse(runtime._building(self.root))
        self.assertNotEqual(runtime.status(self.root)["state"], "building")
        self.assertIsNotNone(runtime._take_lock(self.root))

    def test_two_takeovers_of_one_stale_lock_do_not_both_win(self):
        # B finds a dead builder's lock. Before B acts on that, A takes it
        # over and makes its own. B must not then remove A's fresh lock and
        # make a third: that would leave two builds each sure it holds it.
        lock = self.lock(dead_pid())
        real = runtime._lock_pid
        other = os.getppid()                    # alive, and not this process
        swapped = []

        def lock_pid(path):
            pid = real(path)
            if not swapped:
                swapped.append(True)
                lock.unlink()                   # A: takes the stale lock over
                fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(other).encode("ascii"))
                os.close(fd)
            return pid

        with mock.patch.object(runtime, "_lock_pid", side_effect=lock_pid):
            self.assertIsNone(runtime._take_lock(self.root))
        self.assertEqual(int(lock.read_text()), other)
        left = sorted(p.name for p in runtime.env_base(self.root).iterdir())
        self.assertEqual(left, [runtime.LOCK])

    def test_a_lock_made_while_one_is_put_back_is_kept(self):
        # B moves a lock aside to take it over, finds it is A's fresh one,
        # and puts it back. If C made a lock in between, putting A's back
        # must not overwrite C's: C would build sure it holds the lock while
        # it is gone. A's goes instead; A carries on, its lock no longer on
        # disk, rather than two locks claiming one name.
        lock = self.lock(dead_pid())
        real = runtime._lock_pid
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        a, c = os.getppid(), sleeper.pid
        calls = []

        def make(pid):
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(pid).encode("ascii"))
            os.close(fd)

        def lock_pid(path):
            pid = real(path)
            calls.append(path)
            if len(calls) == 1:
                lock.unlink()                   # A: takes the stale lock over
                make(a)
            elif len(calls) == 2:
                make(c)                         # C: the lock is free; takes it
            return pid

        with mock.patch.object(runtime, "_lock_pid", side_effect=lock_pid):
            self.assertIsNone(runtime._take_lock(self.root))
        self.assertEqual(int(lock.read_text()), c)
        left = sorted(p.name for p in runtime.env_base(self.root).iterdir())
        self.assertEqual(left, [runtime.LOCK])

    def test_a_stale_takeover_leaves_nothing_behind(self):
        self.lock(dead_pid(), age=runtime.STALE_LOCK + 1)
        lock = runtime._take_lock(self.root)
        self.assertEqual(int(lock.read_text()), os.getpid())
        left = sorted(p.name for p in runtime.env_base(self.root).iterdir())
        self.assertEqual(left, [runtime.LOCK])

    def test_a_live_builders_lock_is_held(self):
        self.lock(os.getpid())
        self.assertTrue(runtime._building(self.root))
        self.assertIsNone(runtime._take_lock(self.root))

    def test_the_lock_names_its_builder(self):
        lock = runtime._take_lock(self.root)
        self.assertEqual(int(lock.read_text()), os.getpid())

    def test_a_slow_build_keeps_its_lock(self):
        # pip taking longer than STALE_LOCK: the lock it started with would
        # have aged out, but the build refreshes it while it runs.
        seen = {}

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            if "pip" in argv:
                lock = runtime.env_base(self.root) / runtime.LOCK
                t = time.time() - runtime.STALE_LOCK - 60
                os.utime(lock, (t, t))          # as if it had run that long
                time.sleep(0.6)
                seen["age"] = time.time() - lock.stat().st_mtime
                seen["taken"] = runtime._take_lock(self.root)
            out = b"cpython 3 12\n" if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)

        with mock.patch.object(runtime, "HEARTBEAT", 0.1), \
                mock.patch.object(runtime.subprocess, "run", side_effect=run):
            runtime.build(self.root, base=sys.executable)
        self.assertLess(seen["age"], runtime.STALE_LOCK)
        self.assertIsNone(seen["taken"])
        self.assertFalse((runtime.env_base(self.root) / runtime.LOCK).exists())

    def test_a_dead_builders_leftovers_are_removed(self):
        base = runtime.env_base(self.root)
        base.mkdir()
        dead, live = dead_pid(), os.getpid()
        (base / f".abc.{dead}.tmp" / "lib").mkdir(parents=True)
        (base / f".current.{dead}.tmp").write_text("x")
        (base / f".abc.{live}.tmp").mkdir()
        (base / ".notours").mkdir()
        runtime._remove_orphans(self.root)
        left = sorted(p.name for p in base.iterdir())
        self.assertEqual(left, sorted([f".abc.{live}.tmp", ".notours"]))

    def test_a_build_clears_a_dead_builds_leftovers(self):
        base = runtime.env_base(self.root)
        base.mkdir()
        dead = dead_pid()
        (base / f".abc.{dead}.tmp").mkdir()
        self.lock(dead)

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            out = b"cpython 3 12\n" if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)

        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            # A short wait: before the fix, this waited out the lock.
            runtime.build(self.root, base=sys.executable, timeout=5)
        self.assertFalse((base / f".abc.{dead}.tmp").exists())


class Pointer(RuntimeCase):
    """`current` is read by the launcher: `read -r` in sh, `set /p` in the
    .bat. cmd's line is CR LF, so on Windows the file ends in one."""

    def test_current_ends_in_the_platforms_line_ending(self):
        runtime.env_base(self.root).mkdir()
        runtime._point(self.root, "0123456789abcdef")
        data = (runtime.env_base(self.root) / runtime.POINTER).read_bytes()
        end = b"\r\n" if os.name == "nt" else b"\n"
        self.assertEqual(data, b"0123456789abcdef" + end)

    def test_the_base_record_ends_in_the_platforms_line_ending(self):
        # The .bat reads it with set /p, like `current`.
        env = runtime.env_base(self.root) / "0123456789abcdef"
        env.mkdir(parents=True)
        runtime.record_base(env, "/base/py thon")
        end = b"\r\n" if os.name == "nt" else b"\n"
        self.assertEqual((env / runtime.BASE).read_bytes(), b"/base/py thon" + end)
        self.assertEqual(runtime.recorded_base(env), "/base/py thon")

    def test_the_windows_line_ending_is_crlf(self):
        self.assertEqual(runtime.pointer_newline("nt"), "\r\n")
        self.assertEqual(runtime.pointer_newline("posix"), "\n")


class Isolated(RuntimeCase):
    """Every step of a build runs isolated from where it was started and from
    the user's settings: Python's -I (no current folder or script folder on
    sys.path, no PYTHON* variables, no user site), pip's --isolated (no
    PIP_* variables or pip.conf, which could name another index or add
    options), and the environment's own folder as the working directory, so
    a planted file in whatever folder the helper was started from cannot
    run as part of the build."""

    def test_each_step_is_isolated_and_runs_in_the_environment_folder(self):
        calls = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            calls.append((argv, kw.get("cwd")))
            if "venv" in argv:
                made_venv(argv[-1])
            out = b"cpython 3 12\n" if "-c" in argv and "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)

        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            runtime.build(self.root, base=sys.executable)
        base = str(runtime.env_base(self.root))
        steps = {}
        for argv, cwd in calls:
            self.assertEqual(argv[1], "-I", argv)
            self.assertEqual(cwd, base, argv)
            if argv[2] == "-m":
                steps[argv[3]] = argv
            else:
                steps.setdefault("-c", []).append(argv)
        self.assertEqual(sorted(steps), ["-c", "pip", "venv"])
        self.assertEqual(steps["venv"][0], sys.executable)
        pips = [argv for argv, _ in calls if argv[2:4] == ["-m", "pip"]]
        # First the pinned pip itself, then the requirements with it.
        self.assertEqual([a[-1] for a in pips],
                         [str(self.root / "absh" / "requirements-pip.txt"),
                          str(self.root / "absh" / "requirements.txt")])
        for pip in pips:
            self.assertEqual(pip[4], "install")
            self.assertIn("--isolated", pip)
            for opt in ("--require-hashes", "--only-binary=:all:", "--no-deps"):
                self.assertIn(opt, pip)
        # The probe of the base Python and the import check in the new one.
        self.assertEqual(len(steps["-c"]), 2)
        self.assertIn("import nacl.signing, keyring", steps["-c"][1][-1])


@unittest.skipIf(os.name == "nt", "a shell script stands in for the environment's python")
class Activates(RuntimeCase):
    def run_activate(self, auto_build=False, extra_env=None):
        code = (f"import sys; sys.path.insert(0, {str(self.root / 'absh')!r}); "
                "import runtime; "
                f"runtime.activate({str(self.root)!r}, argv=['host.py', 'arg 1'], "
                f"auto_build={auto_build!r}); print('stayed')")
        env = dict(os.environ)
        env.pop(runtime._REEXEC, None)
        env.pop("ABSH_ENV_BUILD", None)
        env.update(extra_env or {})
        return subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, timeout=60, env=env)

    def test_moves_into_a_ready_environment_with_the_same_arguments(self):
        self.fake_env(python='#!/bin/sh\necho "in the environment: $*"\n')
        p = self.run_activate()
        self.assertEqual(p.stdout.strip(), "in the environment: host.py arg 1", p.stderr)

    def test_moves_into_the_environment_current_names_from_another_python(self):
        env = self.fake_env(version=(3, 99),
                            python='#!/bin/sh\necho "in the environment: $*"\n')
        runtime._point(self.root, env.name)
        p = self.run_activate()
        self.assertEqual(p.stdout.strip(), "in the environment: host.py arg 1", p.stderr)

    def test_carries_on_and_rebuilds_when_its_python_is_gone(self):
        # The environment's python still runs here (a script), as a Windows
        # redirector still exists; but what it redirects to is gone.
        env = self.fake_env(python='#!/bin/sh\necho "in the environment"\n')
        self.base_gone(env)
        (self.root / "absh" / "requirements.txt").write_text("this is not a requirement!\n")
        p = self.run_activate(auto_build=True)
        self.assertEqual(p.stdout.strip(), "stayed", p.stderr)
        deadline = time.time() + 120
        while time.time() < deadline:
            st = runtime.status(self.root)
            if st["state"] == "failed":
                break
            time.sleep(0.5)
        self.assertEqual(st["state"], "failed", st)     # it was tried

    def test_carries_on_where_it_is_without_one(self):
        with mock.patch.dict(os.environ, {}):
            p = self.run_activate()
        self.assertEqual(p.stdout.strip(), "stayed", p.stderr)

    def test_never_loops(self):
        self.fake_env(python='#!/bin/sh\necho "in the environment"\n')
        p = self.run_activate(extra_env={runtime._REEXEC: "1"})
        self.assertEqual(p.stdout.strip(), "stayed", p.stderr)

    def test_starts_a_build_for_next_time(self):
        # The build itself fails at once here: pip cannot parse the
        # requirements, so it fails before it would look for an index (and
        # PIP_* variables cannot stop it, as the build runs pip --isolated).
        # What matters is that it was started, apart from this process, and
        # that this process did not wait for it.
        (self.root / "absh" / "requirements.txt").write_text("this is not a requirement!\n")
        p = self.run_activate(auto_build=True)
        self.assertEqual(p.stdout.strip(), "stayed", p.stderr)
        deadline = time.time() + 120
        while time.time() < deadline:
            st = runtime.status(self.root)
            if st["state"] == "failed":
                break
            time.sleep(0.5)
        self.assertEqual(st["state"], "failed", st)
        self.assertTrue((runtime.env_base(self.root) / runtime.LOG).is_file())


if __name__ == "__main__":
    unittest.main()
