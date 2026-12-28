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


@unittest.skipIf(os.name == "nt", "Windows Pythons live in folders named by version")
class VersionedBase(RuntimeCase):
    """An environment is made from the interpreter's versioned name
    (python3.13), not the python3 link a package manager moves to the next
    minor version: the environment then stays usable for as long as that
    Python stays installed, and its pinned wheels keep fitting it."""

    def links(self, sibling_is_same=True):
        real = os.path.realpath(sys.executable)
        bin_ = self.root / "bin"
        bin_.mkdir()
        (bin_ / "python3").symlink_to(real)
        versioned = bin_ / f"python{sys.version_info[0]}.{sys.version_info[1]}"
        if sibling_is_same:
            versioned.symlink_to(real)
        else:
            versioned.write_text("#!/bin/sh\n")
            versioned.chmod(0o755)
        return bin_ / "python3", versioned

    def build(self, base):
        ran = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            ran.append(argv)
            if "venv" in argv:
                made_venv(argv[-1])
            out = (f"{sys.implementation.name} {sys.version_info[0]} "
                   f"{sys.version_info[1]}\n").encode() \
                if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            env = runtime.build(self.root, base=str(base))
        return env, ran

    def test_a_build_records_the_versioned_name_of_the_python_it_is_given(self):
        link, versioned = self.links()
        env, ran = self.build(link)
        self.assertEqual(runtime.recorded_base(env), str(versioned))
        self.assertEqual(json.loads((env / runtime.STAMP).read_text())["base"], str(versioned))
        venv = [a for a in ran if "venv" in a]
        self.assertEqual(venv[0][0], str(versioned))

    def test_a_versioned_name_that_is_another_python_is_not_taken(self):
        link, _ = self.links(sibling_is_same=False)
        env, _ = self.build(link)
        self.assertEqual(runtime.recorded_base(env), str(link))

    def test_a_versioned_base_is_kept(self):
        _, versioned = self.links()
        env, _ = self.build(versioned)
        self.assertEqual(runtime.recorded_base(env), str(versioned))

    def test_an_older_environment_is_rebuilt_from_the_version_it_was_built_for(self):
        # One built before this, from python3, which has since moved to the
        # next minor version: its rebuild uses python3.X beside it, the
        # version whose wheels this copy pins, while that is installed.
        link, versioned = self.links()
        stamp = {"base": str(link), "python": f"{sys.version_info[0]}.{sys.version_info[1]}"}
        self.assertEqual(runtime._stamp_base(stamp), str(versioned))
        versioned.unlink()
        self.assertEqual(runtime._stamp_base(stamp), str(link))
        self.assertIsNone(runtime._stamp_base({"base": str(self.root / "gone")}))

    def test_a_failed_build_for_a_new_python_leaves_the_working_one(self):
        # python3 moved to a version the pins have no wheels for. Building
        # for it fails; the environment the launcher runs stays as it was.
        env = self.fake_env()
        runtime._point(self.root, env.name)

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            if "pip" in argv and "requirements.txt" in argv[-1]:
                return subprocess.CompletedProcess(
                    argv, 1, stdout=b"ERROR: No matching distribution found for cffi==2.1.1\n")
            out = b"cpython 3 99\n" if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            with self.assertRaises(runtime.EnvError) as e:
                runtime.build(self.root, base=sys.executable)
        self.assertIn("No matching distribution", str(e.exception))
        self.assertEqual(runtime.pointed_key(self.root), env.name)
        self.assertEqual(runtime.ready_env(self.root, env.name), env)
        self.assertEqual(runtime.current_env(self.root), (env, None))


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


@unittest.skipIf(os.name == "nt", "the environment's python is a link on POSIX only")
@unittest.skipUnless(_two_pythons(), "needs two Python versions")
class VersionedBaseForReal(RuntimeCase):
    """The same move of python3, with an environment made as a build now
    makes it: from python3.X, the versioned name beside the link."""

    def test_the_environment_outlives_the_link_moving(self):
        old, new = _two_pythons()
        bin_ = self.root / "bin"
        bin_.mkdir()
        link = bin_ / "python3"
        link.symlink_to(old)
        probe = "import sys; print(sys.implementation.name, *sys.version_info[:2])"
        impl, major, minor = subprocess.run(
            [str(link), "-c", probe], capture_output=True, text=True,
            check=True).stdout.split()
        (bin_ / f"python{major}.{minor}").symlink_to(old)
        base = runtime._versioned(str(link), (int(major), int(minor)))
        self.assertEqual(base, str(bin_ / f"python{major}.{minor}"))
        key = runtime.key_for(self.root, (int(major), int(minor)), impl)
        env = runtime.env_base(self.root) / key
        subprocess.run([base, "-m", "venv", "--without-pip", str(env)], check=True)
        runtime.record_base(env, base)
        (env / runtime.STAMP).write_text(json.dumps({
            "key": key, "base": base, "python": f"{major}.{minor}",
            "implementation": impl}))
        runtime._point(self.root, key)
        self.assertEqual(runtime.ready_env(self.root, key), env)

        link.unlink()
        link.symlink_to(new)                    # brew upgrade
        self.assertEqual(runtime.ready_env(self.root, key), env)
        self.assertEqual(runtime.current_env(self.root), (env, None))
        out = subprocess.run([str(runtime.env_python(env)), "-c", probe],
                             capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(out[1:], [major, minor])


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
        # Nothing half-built is left for a launcher to pick up, and the
        # lock is free. Its file stays: removing a file someone may be
        # about to lock would let two builds lock two files of one name.
        left = sorted(p.name for p in runtime.env_base(self.root).iterdir())
        self.assertEqual(left, sorted([runtime.LOCK, runtime.LOG, runtime.FAILURE]))
        self.assertFalse(runtime._building(self.root))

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
        holder = LockHolder(self.root)
        self.addCleanup(holder.kill)
        self.assertEqual(runtime.status(self.root)["state"], "building")
        with mock.patch.object(runtime.subprocess, "Popen") as popen:
            self.assertFalse(runtime.build_in_background(self.root))
        popen.assert_not_called()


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
        real_take = runtime._lock
        other = {}

        def take(root):
            if not other:
                other["env"] = self.fake_env()      # B, done
                (other["env"] / "in-use").write_text("")
            return real_take(root)

        run, ran = self.run_mock()
        with mock.patch.object(runtime, "_lock", side_effect=take), \
                mock.patch.object(runtime.subprocess, "run", side_effect=run):
            self.assertEqual(runtime.build(self.root, base=sys.executable),
                             runtime.env_base(self.root) / key)
        self.assertFalse([a for a in ran if "venv" in a])
        self.assertTrue((other["env"] / "in-use").exists())
        self.assertFalse(runtime._building(self.root))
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
        self.assertFalse(runtime._building(self.root))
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


class LockHolder:
    """Another process holding the build lock, as a build does, until it is
    killed."""

    def __init__(self, root):
        code = (f"import sys, time; sys.path.insert(0, {str(Path(root) / 'absh')!r}); "
                "import runtime; "
                f"lock = runtime._lock({str(root)!r}); "
                "print('held' if lock else 'busy', flush=True); "
                "time.sleep(120)")
        self.proc = subprocess.Popen([sys.executable, "-c", code],
                                     stdout=subprocess.PIPE, text=True)
        self.said = self.proc.stdout.readline().strip()
        assert self.said == "held", self.said

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()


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
    """A build holds an OS lock on absh-venv/build.flock (flock on POSIX,
    msvcrt.locking on Windows) for as long as it runs. The OS lets go of it
    when the builder exits or is killed, so a live build is never taken over
    and a dead one never holds anything up."""

    def run_mock(self):
        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            out = b"cpython 3 12\n" if "sys.implementation" in argv[-1] else b""
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        return run

    def test_one_holder_at_a_time(self):
        first = runtime._lock(self.root)
        self.assertIsNotNone(first)
        try:
            self.assertIsNone(runtime._lock(self.root))
            self.assertTrue(runtime._building(self.root))
        finally:
            runtime._unlock(first)
        self.assertFalse(runtime._building(self.root))
        again = runtime._lock(self.root)
        self.assertIsNotNone(again)
        runtime._unlock(again)

    def test_another_process_holding_it_is_building(self):
        holder = LockHolder(self.root)
        self.addCleanup(holder.kill)
        self.assertIsNone(runtime._lock(self.root))
        self.assertEqual(runtime.status(self.root)["state"], "building")

    def test_a_second_build_waits_and_then_gives_up(self):
        holder = LockHolder(self.root)
        self.addCleanup(holder.kill)
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()), \
                mock.patch.object(runtime.time, "sleep"):
            with self.assertRaises(runtime.EnvError) as e:
                runtime.build(self.root, base=sys.executable, timeout=0)
        self.assertIn("another build", str(e.exception))
        self.assertIsNone(runtime.pointed_key(self.root))

    def test_a_killed_builders_lock_is_free_at_once(self):
        holder = LockHolder(self.root)
        self.addCleanup(holder.kill)
        self.assertTrue(runtime._building(self.root))
        holder.kill()
        lock = runtime._lock(self.root)
        if lock is None and os.name == "nt":
            # Windows releases a dead process's locks as it tears it down,
            # which Microsoft documents as soon but not instant.
            for _ in range(50):
                time.sleep(0.1)
                lock = runtime._lock(self.root)
                if lock:
                    break
        self.assertIsNotNone(lock)
        runtime._unlock(lock)
        self.assertNotEqual(runtime.status(self.root)["state"], "building")

    def test_a_build_lets_go_of_the_lock(self):
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()):
            runtime.build(self.root, base=sys.executable)
        self.assertFalse(runtime._building(self.root))

    def test_a_failed_build_lets_go_of_the_lock(self):
        def run(argv, **kw):
            if "venv" in map(str, argv):
                return subprocess.CompletedProcess(argv, 1, stdout=b"no venv\n")
            return self.run_mock()(argv, **kw)
        with mock.patch.object(runtime.subprocess, "run", side_effect=run):
            with self.assertRaises(runtime.EnvError):
                runtime.build(self.root, base=sys.executable)
        self.assertFalse(runtime._building(self.root))

    def test_leftovers_are_removed_by_the_next_lock_holder(self):
        # A killed build's work folder, and a file an atomic write left.
        base = runtime.env_base(self.root)
        base.mkdir()
        (base / ".abc.12345.tmp" / "lib").mkdir(parents=True)
        (base / ".current.12345.tmp").write_text("x")
        (base / ".notours").mkdir()
        lock = runtime._lock(self.root)
        try:
            runtime._remove_orphans(self.root)
        finally:
            runtime._unlock(lock)
        left = sorted(p.name for p in base.iterdir())
        self.assertEqual(left, sorted([".notours", runtime.LOCK]))

    def test_a_build_clears_a_killed_builds_leftovers(self):
        base = runtime.env_base(self.root)
        holder = LockHolder(self.root)
        self.addCleanup(holder.kill)
        work = base / f".abc.{holder.proc.pid}.tmp"
        work.mkdir()
        holder.kill()
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()):
            runtime.build(self.root, base=sys.executable, timeout=5)
        self.assertFalse(work.exists())


class Records(RuntimeCase):
    """A build that installs something says so in absh.log, the helper's
    record of what it changed: when it started, and that it ended built or
    failed and in a word why. The last few builds' pip output is kept."""

    def run_mock(self, fail=None):
        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            if fail and "pip" in argv and "requirements.txt" in argv[-1]:
                return subprocess.CompletedProcess(argv, 1, stdout=fail.encode())
            out = b"cpython 3 12\n" if "sys.implementation" in argv[-1] else b"pip said\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out)
        return run

    def test_a_build_records_its_start_and_end(self):
        seen = []
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()):
            env = runtime.build(self.root, base=sys.executable,
                                record=lambda a, **d: seen.append((a, d)))
        self.assertEqual([a for a, _ in seen],
                         ["environment build started", "environment built"])
        for _, d in seen:
            self.assertEqual(d["key"], env.name)
            self.assertEqual(d["python"], "3.12")
            # Names, never paths (absh/actionlog.py).
            self.assertFalse(any(os.sep in str(v) for v in d.values()), d)

    def test_a_failure_is_recorded_with_a_word_for_why(self):
        seen = []
        why = "ERROR: No matching distribution found for cffi==2.1.1\n"
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock(fail=why)):
            with self.assertRaises(runtime.EnvError):
                runtime.build(self.root, base=sys.executable,
                              record=lambda a, **d: seen.append((a, d)))
        self.assertEqual([a for a, _ in seen],
                         ["environment build started", "environment build failed"])
        self.assertEqual(seen[-1][1]["why"], "no wheel")

    def test_a_ready_environment_records_nothing(self):
        self.fake_env(version=(3, 12))
        seen = []
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()):
            runtime.build(self.root, base=sys.executable,
                          record=lambda a, **d: seen.append((a, d)))
        self.assertEqual(seen, [])

    def test_reason_words(self):
        for text, word in [
                ("ERROR: Could not find a version that satisfies the requirement x", "no wheel"),
                ("ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE.", "hash"),
                ("WARNING: Retrying ... NewConnectionError ... Max retries exceeded", "network"),
                ("python -m pip took longer than 15 minutes", "timeout"),
                ("Python could not create a virtual environment (x)", "venv"),
                ("OSError: [Errno 28] No space left on device", "error")]:
            self.assertEqual(runtime._why_word(text), word, text)

    def test_the_last_few_build_logs_are_kept(self):
        base = runtime.env_base(self.root)
        with mock.patch.object(runtime.subprocess, "run", side_effect=self.run_mock()):
            for _ in range(runtime.LOGS_KEPT + 2):
                runtime.build(self.root, base=sys.executable, force=True)
        logs = sorted(p.name for p in base.iterdir() if p.name.startswith(runtime.LOG))
        self.assertEqual(logs, [runtime.LOG] + [f"{runtime.LOG}.{i}"
                                                for i in range(1, runtime.LOGS_KEPT + 1)])
        self.assertIn("pip said", (base / runtime.LOG).read_text())

    def test_the_command_writes_to_absh_log(self):
        # The detached build the helper starts runs this; it writes to the
        # absh.log beside the config, as the helper does.
        (self.root / "absh" / "__init__.py").write_text("")
        for name in ("actionlog.py", "config.py", "atomic.py"):
            shutil.copy2(ROOT / "absh" / name, self.root / "absh" / name)
        conf = self.root / "conf" / "config.json"
        with mock.patch.dict(os.environ, {"ABSH_CONFIG": str(conf)}), \
                mock.patch.object(runtime.subprocess, "run",
                                  side_effect=self.run_mock(fail="Max retries exceeded\n")):
            self.assertEqual(runtime.main(["build", str(self.root)]), 1)
        text = (conf.parent / "absh.log").read_text(encoding="utf-8")
        self.assertIn("environment build started", text)
        self.assertIn('environment build failed', text)
        self.assertIn('why="network"', text)
        self.assertNotIn(str(self.root), text)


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



class Quarantine(RuntimeCase):
    """macOS marks what a browser's child writes as quarantined, and a wheel's
    compiled module with that mark is refused by Gatekeeper on import. A
    build clears it from the new environment, and from nothing else."""

    def tree(self):
        env = self.root / "env"
        (env / "lib" / "nacl").mkdir(parents=True)
        (env / "lib" / "nacl" / "_sodium.abi3.so").write_bytes(b"")
        (env / "pyvenv.cfg").write_text("")
        outside = self.root / "outside"
        outside.write_text("")
        if os.name != "nt":
            os.symlink(outside, env / "link")
        return env, outside

    def test_nothing_happens_off_macos(self):
        env, _ = self.tree()
        remove = mock.Mock()
        self.assertEqual(runtime.clear_quarantine(env, platform="linux", remove=remove), 0)
        remove.assert_not_called()

    def test_every_path_in_the_environment_and_none_outside(self):
        env, outside = self.tree()
        seen = []
        n = runtime.clear_quarantine(env, platform="darwin",
                                     remove=lambda p: seen.append(p) or True)
        self.assertEqual(n, len(seen))
        self.assertIn(str(env / "lib" / "nacl" / "_sodium.abi3.so"), seen)
        self.assertIn(str(env), seen)
        for p in seen:
            self.assertTrue(Path(p) == env or env in Path(p).parents, p)
        self.assertNotIn(str(outside), seen)

    def test_a_path_it_cannot_clear_is_logged_not_raised(self):
        env, _ = self.tree()

        def remove(p):
            if p.endswith(".so"):
                raise OSError(1, "Operation not permitted", p)
            return False
        log = mock.Mock()
        self.assertEqual(runtime.clear_quarantine(env, log, platform="darwin", remove=remove), 0)
        self.assertIn("_sodium.abi3.so", "".join(c.args[0] for c in log.write.call_args_list))

    def test_a_build_clears_it_after_installing_and_before_importing(self):
        steps = []

        def run(argv, **kw):
            argv = [str(a) for a in argv]
            if "venv" in argv:
                made_venv(argv[-1])
            steps.append("import" if "import nacl.signing, keyring" in argv else
                         "pip" if "pip" in argv else "other")
            out = (f"cpython {sys.version_info[0]} {sys.version_info[1]}\n".encode()
                   if "sys.implementation" in argv[-1] else b"")
            return subprocess.CompletedProcess(argv, 0, stdout=out)

        def clear(env, log=None, **kw):
            steps.append(("clear", Path(env).parent == runtime.env_base(self.root)
                          and Path(env).name.endswith(".tmp")))
            return 0

        with mock.patch.object(runtime.subprocess, "run", side_effect=run), \
                mock.patch.object(runtime, "clear_quarantine", side_effect=clear):
            runtime.build(self.root, base=sys.executable)
        cleared = [i for i, s in enumerate(steps) if isinstance(s, tuple)]
        # Once between the installs and the import check, and once more
        # after the build's last writes (the stamp), both in the work folder.
        self.assertEqual(len(cleared), 2)
        self.assertTrue(all(steps[i] == ("clear", True) for i in cleared))
        self.assertEqual(steps[cleared[0] - 1], "pip")
        self.assertEqual(steps[cleared[0] + 1], "import")
        self.assertEqual(cleared[1], len(steps) - 1)

    @unittest.skipUnless(sys.platform == "darwin", "macOS extended attributes")
    def test_the_real_attribute_comes_off_on_macos(self):
        env, outside = self.tree()
        so = env / "lib" / "nacl" / "_sodium.abi3.so"
        for p in (so, outside):
            subprocess.run(["xattr", "-w", runtime.QUARANTINE, "0081;00000000;Firefox;", str(p)],
                           check=True)
        self.assertGreaterEqual(runtime.clear_quarantine(env), 1)

        def has(p):
            return runtime.QUARANTINE in subprocess.run(
                ["xattr", str(p)], stdout=subprocess.PIPE, check=True).stdout.decode()
        self.assertFalse(has(so))
        self.assertTrue(has(outside))            # through the link: left alone


if __name__ == "__main__":
    unittest.main()
