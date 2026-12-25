"""The launchers install.py writes must carry any path through unchanged.

The browser runs the launcher, and the launcher names two paths the user
chose without thinking about shells: where Python is, and the home folder the
helper was copied into. A $, a backtick, a quote or a % in either used to be
read by sh or cmd as syntax - at best the helper would not start, at worst part
of a folder name ran as a command.
"""
import importlib.util, json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


INSTALL = load(ROOT / "native" / "install.py", "absh_install_launchers")

# Every character the request named, plus the ones cmd treats as syntax.
# A double quote is allowed in a POSIX name but not a Windows one.
POSIX_NAME = "we ird 'q\" $HOME `touch PWNED` $(touch PWNED2) 100% \\x"
WINDOWS_NAME = "we ird 'q $HOME `tick` 100%PATH% & ^caret (Work) !bang"

HOST_SCRIPT = "import sys\nsys.stdout.write('ran:' + '|'.join(sys.argv[1:]))\n"


def tmpdir(test):
    d = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, ignore_errors=True)
    return d


@unittest.skipIf(os.name == "nt", "POSIX launcher")
class TestPosixLauncherRuns(unittest.TestCase):
    """Run the generated sh launcher for real, from paths full of sh syntax."""

    def setUp(self):
        self.base = tmpdir(self)
        self.weird = self.base / POSIX_NAME
        self.weird.mkdir()
        self.host = self.weird / "absh_host.py"
        self.host.write_text(HOST_SCRIPT)
        # The interpreter's own path gets the same treatment: a symlink to the
        # real one, inside the awkward folder.
        self.python = self.weird / "py thon$`'\""
        os.symlink(sys.executable, self.python)
        self.cwd = self.base / "cwd"
        self.cwd.mkdir()

    def run_launcher(self, *args):
        launcher = INSTALL.write_posix_launcher(self.base / "absh_host.sh",
                                                self.host, str(self.python))
        return subprocess.run([str(launcher), *args], cwd=self.cwd,
                              capture_output=True, text=True, timeout=60,
                              env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"})

    def test_paths_with_spaces_quotes_dollars_and_backticks_reach_python_intact(self):
        p = self.run_launcher("a b", "$x")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "ran:a b|$x")

    def test_nothing_in_a_path_is_run_as_a_command(self):
        self.run_launcher()
        self.assertEqual(sorted(os.listdir(self.cwd)), [])

    def test_the_paths_are_written_literally(self):
        launcher = INSTALL.write_posix_launcher(self.base / "l.sh",
                                                self.host, str(self.python))
        body = launcher.read_text()
        self.assertNotIn(f'"{self.host}"', body)
        # Single-quoted words: sh expands nothing inside them.
        self.assertIn("HOST='", body)
        self.assertIn("PY='", body)

    def test_a_missing_host_still_says_why(self):
        self.host.unlink()
        p = self.run_launcher()
        self.assertEqual(p.returncode, 1)
        self.assertIn("is gone", p.stderr)
        self.assertIn(POSIX_NAME, p.stderr)


class TestBatQuoting(unittest.TestCase):
    """The .bat text, checked on every OS; it runs only on Windows, below."""

    def write(self, host, python="C:\\Python 3\\python.exe"):
        return INSTALL.write_windows_launcher(
            tmpdir(self) / "l.bat", Path(host), python).read_bytes().decode("utf-8")

    def test_percent_is_doubled_in_both_paths(self):
        body = self.write("C:\\Users\\A 100%\\absh_host.py", "C:\\Py%PATH%\\python.exe")
        self.assertIn('"C:\\Users\\A 100%%\\absh_host.py"', body)
        self.assertIn('"C:\\Py%%PATH%%\\python.exe"', body)
        self.assertNotIn("A 100%\\", body)

    def test_every_path_is_double_quoted(self):
        host = "C:\\Users\\" + WINDOWS_NAME + "\\absh_host.py"
        quoted = INSTALL.bat_quote(host)
        body = self.write(host)
        lines = [l for l in body.split("\r\n") if "absh_host.py" in l]
        # exists check; run in the environment, with the recorded Python,
        # with py -3
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertIn(quoted, line)

    def test_the_helpers_environment_comes_first(self):
        # The folder absh-venv\current names, with %V% left for cmd to
        # expand and the percent in the path itself still doubled.
        body = self.write("C:\\Users\\A 100%\\absh_host.py")
        env_py = '"C:\\Users\\A 100%%\\absh-venv\\%V%\\Scripts\\python.exe"'
        self.assertIn('set /p V=<"C:\\Users\\A 100%%\\absh-venv\\current"', body)
        lines = body.split("\r\n")
        run_env = lines.index(f'{env_py} "C:\\Users\\A 100%%\\absh_host.py" %*')
        run_base = next(i for i, l in enumerate(lines) if l.startswith('"C:\\Python 3'))
        self.assertLess(run_env, run_base)

    def test_the_environment_is_taken_only_while_its_base_python_is_there(self):
        body = self.write("C:\\Users\\A 100%\\absh_host.py")
        rec = '"C:\\Users\\A 100%%\\absh-venv\\%V%\\absh-base"'
        lines = body.split("\r\n")
        read = lines.index(f"if exist {rec} set /p B=<{rec}")
        check = lines.index('if not exist "%B%" goto base')
        run_env = next(i for i, l in enumerate(lines) if l.startswith('"C:\\Users\\A 100%%\\absh-venv'))
        self.assertLess(lines.index('set "B="'), read)
        self.assertLess(read, lines.index("if not defined B goto base"))
        self.assertLess(check, run_env)

    def test_spaces_dollars_and_backticks_pass_through(self):
        body = self.write("C:\\a b\\$x `y`\\absh_host.py")
        self.assertIn('"C:\\a b\\$x `y`\\absh_host.py"', body)

    def test_a_double_quote_is_refused(self):
        with self.assertRaises(ValueError):
            self.write('C:\\a"b\\absh_host.py')
        with self.assertRaises(ValueError):
            self.write("C:\\ok\\absh_host.py", 'C:\\a"b\\python.exe')

    def test_delayed_expansion_is_off_before_any_path(self):
        # With it on (a per-user registry default), "!" in a path would expand.
        lines = self.write("C:\\a!b!\\absh_host.py").split("\r\n")
        off = lines.index("setlocal DisableDelayedExpansion")
        first_path = next(i for i, l in enumerate(lines) if "absh_host.py" in l)
        self.assertLess(off, first_path)

    def test_the_errorlevel_and_args_stay_single_percent(self):
        body = self.write("C:\\x\\absh_host.py")
        self.assertIn("exit /b %errorlevel%", body)
        self.assertIn(" %*", body)


@unittest.skipUnless(os.name == "nt", "cmd.exe only on Windows")
class TestBatLauncherRuns(unittest.TestCase):
    def setUp(self):
        self.base = tmpdir(self)
        weird = self.base / WINDOWS_NAME
        weird.mkdir()
        self.host = weird / "absh_host.py"
        self.host.write_text(HOST_SCRIPT)
        self.launcher = INSTALL.write_windows_launcher(self.base / "absh_host.bat",
                                                       self.host, sys.executable)

    def test_a_host_in_a_folder_full_of_cmd_syntax_runs(self):
        p = subprocess.run([str(self.launcher)], capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.decode("utf-8").strip(), "ran:")

    def test_a_missing_host_still_says_why(self):
        self.host.unlink()
        p = subprocess.run([str(self.launcher)], capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"files are gone", p.stderr)


class TestLauncherRunsTheEnvironment(unittest.TestCase):
    """The launcher's own branch for the helper's environment, run for real
    on each OS: a real venv, its folder named in `current` by the code that
    writes it for the helper (absh/runtime.py), and a host that reports the
    Python it runs in. On Windows this is the .bat's `set /p V=<current`,
    which is what has to read the file as runtime.py writes it."""

    def setUp(self):
        sys.path.insert(0, str(ROOT))
        self.addCleanup(sys.path.remove, str(ROOT))
        from absh import runtime
        self.runtime = runtime
        self.home = tmpdir(self) / "home (Work) dir"
        self.home.mkdir()
        self.host = self.home / "absh_host.py"
        self.host.write_text("import sys\nsys.stdout.write(sys.prefix)\n")
        self.key = "0123456789abcdef"
        self.env = runtime.env_base(self.home) / self.key
        subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(self.env)],
                       check=True, capture_output=True, timeout=120)
        runtime.record_base(self.env, sys.executable)
        runtime._point(self.home, self.key)

    def launch(self):
        if os.name == "nt":
            launcher = INSTALL.write_windows_launcher(
                self.home / "absh_host.bat", self.host, sys.executable,
                env=self.runtime.env_base(self.home))
        else:
            launcher = INSTALL.write_posix_launcher(
                self.home / "absh_host.sh", self.host, sys.executable,
                env=self.runtime.env_base(self.home))
        p = subprocess.run([str(launcher)], capture_output=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return Path(p.stdout.decode("utf-8").strip())

    def test_the_helper_runs_in_the_environment_current_names(self):
        self.assertEqual(os.path.normcase(self.launch().resolve()),
                         os.path.normcase(self.env.resolve()))

    def test_without_the_environment_the_installed_python_runs_it(self):
        shutil.rmtree(self.env)
        self.assertNotEqual(os.path.normcase(self.launch().resolve()),
                            os.path.normcase(self.env.resolve()))

    def test_once_the_python_it_came_from_is_gone_the_installed_python_runs_it(self):
        # A Windows venv's python.exe is a redirector that outlives the
        # Python it names and then exits 103, "No Python at ...". So the
        # launcher checks the recorded base, not only that python.exe is
        # there. A folder with cmd syntax in its name, as the path is
        # expanded inside the .bat.
        gone = self.home / "Python (old) 100% & !x" / Path(sys.executable).name
        self.runtime.record_base(self.env, str(gone))
        self.assertTrue(self.runtime.env_python(self.env).exists())
        self.assertNotEqual(os.path.normcase(self.launch().resolve()),
                            os.path.normcase(self.env.resolve()))

    def test_without_the_base_record_the_installed_python_runs_it(self):
        (self.env / self.runtime.BASE).unlink()
        self.assertNotEqual(os.path.normcase(self.launch().resolve()),
                            os.path.normcase(self.env.resolve()))

    def test_a_recorded_base_with_cmd_syntax_in_it_is_read_intact(self):
        # A base that exists, in a folder named with cmd and sh syntax. The
        # launchers only check that it is there (the environment's own
        # python runs the real one), so on Windows any file will do; sh
        # checks that it is executable, so there it is a link to Python.
        odd = self.home / "Py (Work) 100% & !x $y"
        odd.mkdir()
        base = odd / Path(sys.executable).name
        if os.name == "nt":
            base.write_bytes(b"")
        else:
            os.symlink(sys.executable, base)
        self.runtime.record_base(self.env, str(base))
        self.assertEqual(os.path.normcase(self.launch().resolve()),
                         os.path.normcase(self.env.resolve()))


class TestWindowsManifestPlace(unittest.TestCase):
    """Neither Chrome nor Firefox names a folder on Windows - the registry key
    points at the file wherever it is - so it goes with the rest of the
    per-machine install, in Local AppData."""

    def setUp(self):
        base = tmpdir(self)
        self.local = base / "Local"
        self.roaming = base / "Roaming"
        env = mock.patch.dict(os.environ, {"LOCALAPPDATA": str(self.local),
                                           "APPDATA": str(self.roaming)})
        env.start()
        self.addCleanup(env.stop)

    def test_manifests_go_under_localappdata(self):
        for b in ("firefox", "chrome"):
            self.assertEqual(INSTALL.manifest_dirs("Windows", b),
                             [self.local / "abs-helper" / b])

    def test_without_localappdata_appdata_is_used(self):
        with mock.patch.dict(os.environ):
            del os.environ["LOCALAPPDATA"]
            self.assertEqual(INSTALL.manifest_dirs("Windows", "firefox"),
                             [self.roaming / "abs-helper" / "firefox"])
            self.assertIsNone(INSTALL.legacy_windows_manifest_dir("firefox"))

    def test_not_inside_app_home_which_reinstall_replaces(self):
        home = INSTALL.app_home("Windows")
        for d in INSTALL.manifest_dirs("Windows", "chrome"):
            self.assertNotIn(home, d.parents)

    def test_registry_keys_are_unchanged(self):
        self.assertEqual(INSTALL.registry_key("firefox"),
                         "Software\\Mozilla\\NativeMessagingHosts\\" + INSTALL.HOST_NAME)
        self.assertEqual(INSTALL.registry_key("chrome"),
                         "Software\\Google\\Chrome\\NativeMessagingHosts\\" + INSTALL.HOST_NAME)

    def _old_files(self, browser):
        old = self.roaming / "abs-helper" / browser
        old.mkdir(parents=True)
        (old / f"{INSTALL.HOST_NAME}.json").write_text("{}")
        (old / INSTALL.LAUNCHER_NAME).write_text("old")
        return old

    def test_install_writes_the_new_place_and_clears_the_old(self):
        old = self._old_files("firefox")
        INSTALL.install("firefox", [], dry=False, remove=False, system="Windows",
                        host=Path("C:/x/absh_host.py"))
        new = self.local / "abs-helper" / "firefox"
        m = json.loads((new / f"{INSTALL.HOST_NAME}.json").read_text())
        self.assertEqual(Path(m["path"]), new / INSTALL.LAUNCHER_NAME)
        self.assertTrue((new / INSTALL.LAUNCHER_NAME).is_file())
        self.assertFalse(old.exists())

    def test_uninstall_clears_the_old_place_too(self):
        old = self._old_files("chrome")
        INSTALL.install("chrome", ["a" * 32], dry=False, remove=True, system="Windows")
        self.assertFalse(old.exists())

    def test_old_folder_with_other_files_is_kept(self):
        old = self._old_files("firefox")
        (old / "mine.txt").write_text("not ours")
        INSTALL.install("firefox", [], dry=False, remove=True, system="Windows")
        self.assertEqual(os.listdir(old), ["mine.txt"])

    def test_dry_run_removes_nothing(self):
        old = self._old_files("firefox")
        INSTALL.install("firefox", [], dry=True, remove=False, system="Windows")
        self.assertEqual(len(os.listdir(old)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
