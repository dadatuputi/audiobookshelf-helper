"""Tests for the per-browser build and the native-host installer."""
import importlib.util, json, os, platform, shutil, struct, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


BUILD = load(ROOT / "extension" / "build.py", "absh_build")
INSTALL = load(ROOT / "native" / "install.py", "absh_install")


class TestManifests(unittest.TestCase):
    def test_firefox_uses_background_scripts(self):
        m = BUILD.manifest_for("firefox")
        self.assertIn("scripts", m["background"])
        self.assertNotIn("service_worker", m["background"])

    def test_firefox_declares_gecko_id(self):
        m = BUILD.manifest_for("firefox")
        self.assertEqual(m["browser_specific_settings"]["gecko"]["id"], BUILD.GECKO_ID)

    def test_chrome_uses_service_worker_module(self):
        m = BUILD.manifest_for("chrome")
        self.assertEqual(m["background"]["service_worker"], "background.js")
        self.assertEqual(m["background"]["type"], "module")
        self.assertNotIn("scripts", m["background"])

    def test_firefox_declares_no_data_collection(self):
        """AMO is making this key mandatory; the add-on genuinely collects
        nothing, so saying so avoids a consent prompt on the listing."""
        g = BUILD.manifest_for("firefox")["browser_specific_settings"]["gecko"]
        self.assertEqual(g["data_collection_permissions"], {"required": ["none"]})

    def test_firefox_min_version_supports_optional_host_permissions(self):
        """optional_host_permissions landed in 128; an earlier floor lets the
        add-on install into a Firefox where its permission model cannot work."""
        g = BUILD.manifest_for("firefox")["browser_specific_settings"]["gecko"]
        self.assertGreaterEqual(int(g["strict_min_version"].split(".")[0]), 128)

    def test_firefox_min_versions_read_data_collection_permissions(self):
        """data_collection_permissions is read from Firefox 140 on desktop and
        142 on Android; an older floor is a warning in AMO's review."""
        s = BUILD.manifest_for("firefox")["browser_specific_settings"]
        self.assertGreaterEqual(int(s["gecko"]["strict_min_version"].split(".")[0]), 140)
        self.assertGreaterEqual(int(s["gecko_android"]["strict_min_version"].split(".")[0]), 142)

    def test_chrome_omits_gecko_settings(self):
        self.assertNotIn("browser_specific_settings", BUILD.manifest_for("chrome"))

    def test_both_are_manifest_v3(self):
        for t in ("firefox", "chrome"):
            self.assertEqual(BUILD.manifest_for(t)["manifest_version"], 3)

    def test_shared_keys_survive(self):
        for t in ("firefox", "chrome"):
            m = BUILD.manifest_for(t)
            self.assertIn("nativeMessaging", m["permissions"])
            self.assertIn("storage", m["permissions"])
            # scripting replaces the declared content_scripts block: the
            # toolbar button is registered at runtime for the user's own
            # server rather than matching every site in the manifest.
            self.assertIn("scripting", m["permissions"])
            self.assertNotIn("content_scripts", m)

    def test_no_host_permissions_are_requested_up_front(self):
        for t in ("firefox", "chrome"):
            m = BUILD.manifest_for(t)
            self.assertNotIn("host_permissions", m)
            self.assertEqual(m["optional_host_permissions"], ["*://*/*"])

    def test_icons_are_declared_and_present(self):
        for t in ("firefox", "chrome"):
            out = BUILD.build(t)
            m = json.loads((out / "manifest.json").read_text())
            for size in ("16", "48", "128"):
                self.assertTrue((out / m["icons"][size]).exists(), f"{t}: icon {size}")

    def test_version_can_be_stamped_from_a_tag(self):
        self.assertEqual(BUILD.manifest_for("firefox", "2.3.4")["version"], "2.3.4")
        self.assertEqual(BUILD.manifest_for("chrome", "2.3.4")["version"], "2.3.4")

    def test_chrome_pins_its_id_with_a_key(self):
        """Without a pinned key an unpacked load gets a fresh id every time,
        which the native host's allowed_origins cannot name in advance."""
        m = BUILD.manifest_for("chrome")
        self.assertTrue(m.get("key"))
        self.assertRegex(BUILD.CHROME_ID, r"^[a-p]{32}$")

    def test_unknown_target_rejected(self):
        with self.assertRaises(SystemExit):
            BUILD.manifest_for("safari")


class TestBuildOutput(unittest.TestCase):
    def test_builds_produce_all_files(self):
        for t in ("firefox", "chrome"):
            out = BUILD.build(t)
            self.assertTrue((out / "manifest.json").exists())
            for f in BUILD.SHARED_FILES:
                self.assertTrue((out / f).exists(), f"{t}: missing {f}")

    def test_chrome_background_imports_shim(self):
        out = BUILD.build("chrome")
        self.assertTrue((out / "background.js").read_text()
                        .startswith('import "./browser-polyfill.js";'))

    def test_firefox_background_not_rewritten(self):
        out = BUILD.build("firefox")
        self.assertFalse((out / "background.js").read_text().startswith("import "))

    def test_manifest_is_valid_json(self):
        for t in ("firefox", "chrome"):
            json.loads((BUILD.build(t) / "manifest.json").read_text())


class TestNoFolderMode(unittest.TestCase):
    """Chrome's folder mode - copying to a folder picked with
    showDirectoryPicker, without the helper - is gone: both browsers go
    through the helper. Neither bundle may carry any of it, the pages are
    the sources as they are, and no permission is held for it."""

    @classmethod
    def setUpClass(cls):
        cls.ff = BUILD.build("firefox")
        cls.cr = BUILD.build("chrome")

    def test_neither_bundle_carries_it(self):
        for out in (self.ff, self.cr):
            for f in ("folder.js", "folder-options.js"):
                self.assertFalse((out / f).exists(), f"{out.name} bundle has {f}")
            for f in list(out.rglob("*.js")) + list(out.rglob("*.html")):
                text = f.read_text(encoding="utf-8")
                for call in ("showDirectoryPicker({", "ABSH_FOLDER", "folder.js",
                             "folder-options.js", "requestPermission("):
                    self.assertFalse(call in text, f"{out.name} {f.name} contains {call!r}")

    def test_the_pages_are_the_sources_untouched(self):
        for out in (self.ff, self.cr):
            for f in BUILD.SHARED_FILES:
                if out is self.cr and f == "background.js":
                    continue                # gains its imports; see below
                self.assertEqual((out / f).read_bytes(), (BUILD.SRC / f).read_bytes(), f)
        bg = (self.cr / "background.js").read_text(encoding="utf-8")
        self.assertEqual(bg, 'import "./browser-polyfill.js";\nimport "./config.js";\n'
                             'import "./lib.js";\n' +
                         (BUILD.SRC / "background.js").read_text(encoding="utf-8"))

    def test_no_permission_is_held_for_it(self):
        for t in ("firefox", "chrome"):
            m = BUILD.manifest_for(t)
            # notifications: saying a copy finished (maintainer's decision 3a,
            # 2026-10-13). Nothing else, and still no host.
            self.assertEqual(m["permissions"],
                             ["storage", "nativeMessaging", "scripting", "notifications"], t)
            self.assertNotIn("host_permissions", m)
            self.assertEqual(m["optional_host_permissions"], ["*://*/*"])


class TestPathReporting(unittest.TestCase):
    """The build used to print a path relative to extension/, so running it
    from the repo root reported "dist/firefox" for extension/dist/firefox -
    and the obvious next command, `cd dist`, failed."""

    def test_path_is_relative_to_where_you_ran_it(self):
        cwd = Path.cwd()
        shown = BUILD.show(cwd / "extension" / "dist" / "firefox")
        self.assertEqual(Path(shown), Path("extension/dist/firefox"))
        self.assertFalse(Path(shown).is_absolute())

    def test_path_outside_the_cwd_is_printed_absolute(self):
        # Built from the current anchor ("/" or "D:\\") so it is genuinely
        # absolute on this OS: a bare "/somewhere" has a root but no drive on
        # Windows, and is_absolute() is False for it.
        outside = Path(Path.cwd().anchor) / "somewhere" / "else" / "dist"
        shown = BUILD.show(outside)
        self.assertTrue(Path(shown).is_absolute())

    def test_the_shown_path_actually_resolves_to_the_build(self):
        out = BUILD.build("firefox")
        self.assertTrue((Path(BUILD.show(out)) / "manifest.json").exists())


class TestInstallerPaths(unittest.TestCase):
    def test_each_os_browser_combination_resolves(self):
        for system in ("Darwin", "Linux"):
            for browser in ("firefox", "chrome"):
                dirs = INSTALL.manifest_dirs(system, browser)
                self.assertTrue(dirs, f"{system}/{browser}")
                for d in dirs:
                    self.assertTrue(d.is_absolute())

    def test_windows_returns_a_directory(self):
        dirs = INSTALL.manifest_dirs("Windows", "firefox")
        self.assertEqual(len(dirs), 1)

    def test_windows_paths_differ_per_browser(self):
        """Sharing one path meant installing both browsers clobbered Firefox."""
        f = INSTALL.manifest_dirs("Windows", "firefox")
        c = INSTALL.manifest_dirs("Windows", "chrome")
        self.assertFalse(set(f) & set(c))

    def test_unsupported_os_raises(self):
        with self.assertRaises(SystemExit):
            INSTALL.manifest_dirs("Plan9", "firefox")

    def test_firefox_and_chrome_paths_differ(self):
        for system in ("Darwin", "Linux"):
            f = INSTALL.manifest_dirs(system, "firefox")
            c = INSTALL.manifest_dirs(system, "chrome")
            self.assertFalse(set(f) & set(c), system)


class TestInstallerManifest(unittest.TestCase):
    def test_firefox_uses_allowed_extensions(self):
        m = INSTALL.build_manifest("firefox", [])
        self.assertEqual(m["allowed_extensions"], [INSTALL.GECKO_ID])
        self.assertNotIn("allowed_origins", m)

    def test_chrome_uses_allowed_origins(self):
        m = INSTALL.build_manifest("chrome", ["aaaabbbbccccddddeeeeffffgggghhhh"])
        self.assertEqual(m["allowed_origins"],
                         ["chrome-extension://aaaabbbbccccddddeeeeffffgggghhhh/"])
        self.assertNotIn("allowed_extensions", m)

    def test_type_is_stdio_and_path_absolute(self):
        for b in ("firefox", "chrome"):
            m = INSTALL.build_manifest(b, ["x" * 32])
            self.assertEqual(m["type"], "stdio")
            self.assertTrue(Path(m["path"]).is_absolute())

    def test_registry_keys_differ_per_browser(self):
        self.assertNotEqual(INSTALL.registry_key("firefox"),
                            INSTALL.registry_key("chrome"))
        self.assertIn("Mozilla", INSTALL.registry_key("firefox"))
        self.assertIn("Chrome", INSTALL.registry_key("chrome"))


class TestWindowsLauncher(unittest.TestCase):
    """Windows browsers cannot exec a .py directly; the manifest needs a .bat."""

    def test_manifest_points_at_a_bat_on_windows(self):
        d = Path("C:/x") if os.name == "nt" else Path("/x")
        self.assertEqual(INSTALL.host_command_path("Windows", d).name,
                         INSTALL.LAUNCHER_NAME)

    def test_manifest_points_at_a_launcher_on_mac_and_linux_too(self):
        """It used to point straight at the .py and rely on its shebang, which
        is how a working install still reported "native helper not reachable":
        the browser's PATH is not the shell's, and env python3 found nothing."""
        for system in ("Darwin", "Linux"):
            self.assertEqual(INSTALL.host_command_path(system, Path("/x")).name,
                             INSTALL.POSIX_LAUNCHER_NAME)

    def test_launcher_invokes_the_interpreter_with_the_host(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            body = INSTALL.write_windows_launcher(tmp / "l.bat").read_text()
            self.assertIn(sys.executable, body)
            self.assertIn("absh_host.py", body)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_launcher_is_crlf_exactly_and_utf8(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            raw = INSTALL.write_windows_launcher(
                tmp / "l.bat", Path("C:/Users/Zoë (Work)/AppData/absh_host.py")).read_bytes()
            self.assertNotIn(b"\r\r\n", raw)
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))
            self.assertIn("Zoë".encode("utf-8"), raw)
            self.assertIn(b"chcp 65001", raw.split(b"\r\n")[1])
            # No ( ) blocks: the ")" in that path would end one early.
            self.assertFalse([l for l in raw.split(b"\r\n") if l.rstrip().endswith(b"(")])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_windows_install_writes_manifest_and_launcher(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(INSTALL, "manifest_dirs", return_value=[tmp]):
                INSTALL.install("firefox", [], dry=False, remove=False, system="Windows")
            self.assertTrue((tmp / f"{INSTALL.HOST_NAME}.json").exists())
            self.assertTrue((tmp / INSTALL.LAUNCHER_NAME).exists())
            m = json.loads((tmp / f"{INSTALL.HOST_NAME}.json").read_text())
            self.assertTrue(m["path"].endswith(INSTALL.LAUNCHER_NAME))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestIdentity(unittest.TestCase):
    """build.py and install.py must never disagree about who the add-on is."""

    def test_gecko_id_is_shared(self):
        self.assertEqual(BUILD.GECKO_ID, INSTALL.GECKO_ID)

    def test_gecko_id_looks_like_an_amo_id(self):
        self.assertRegex(BUILD.GECKO_ID, r"^[^@\s]+@[^@\s]+$")

    def test_firefox_manifest_id_matches_allowed_extensions(self):
        built = BUILD.manifest_for("firefox")["browser_specific_settings"]["gecko"]["id"]
        self.assertEqual(INSTALL.build_manifest("firefox", [])["allowed_extensions"], [built])


class TestSandboxedBrowsers(unittest.TestCase):
    """Snap and Flatpak browsers on Linux reach the helper differently, or
    not at all; install.py says which, from what is on disk."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home" / "u"
        self.home.mkdir(parents=True)

    def have(self, path):
        p = self.home / path[2:] if path.startswith("~/") else self.root / path.lstrip("/")
        p.mkdir(parents=True)

    def found(self):
        return INSTALL.sandboxed_browsers(self.root, self.home)

    def test_nothing_sandboxed_says_nothing(self):
        self.assertEqual(self.found(), [])
        self.assertEqual(INSTALL.sandbox_advice([]), "")

    def test_each_package_is_recognised(self):
        for path, want in [("/snap/firefox/current", ("firefox", "snap")),
                           ("~/.var/app/org.mozilla.firefox", ("firefox", "flatpak")),
                           ("/var/lib/flatpak/app/org.mozilla.firefox", ("firefox", "flatpak")),
                           ("/snap/chromium/current", ("chrome", "snap")),
                           ("~/.var/app/com.google.Chrome", ("chrome", "flatpak"))]:
            with self.subTest(path=path):
                shutil.rmtree(self.root / "snap", ignore_errors=True)
                shutil.rmtree(self.root / "var", ignore_errors=True)
                shutil.rmtree(self.home / ".var", ignore_errors=True)
                self.have(path)
                self.assertEqual(self.found(), [want])

    def test_snap_firefox_is_told_to_allow_and_how_to_undo_a_no(self):
        text = INSTALL.sandbox_advice([("firefox", "snap")], portal=True)
        self.assertIn("choose Allow", text)
        self.assertIn(f"webextensions true {INSTALL.HOST_NAME} snap.firefox", text)
        self.assertNotIn("no WebExtensions support", text)

    def test_snap_firefox_without_the_portal_is_told_it_cannot_work(self):
        self.assertIn("no WebExtensions support",
                      INSTALL.sandbox_advice([("firefox", "snap")], portal=False))
        # Not knowing is not the same as knowing it is missing.
        self.assertNotIn("no WebExtensions support",
                         INSTALL.sandbox_advice([("firefox", "snap")], portal=None))

    def test_flatpak_firefox_with_the_portal_is_told_to_allow_with_its_own_id(self):
        text = INSTALL.sandbox_advice([("firefox", "flatpak")], portal=True)
        self.assertIn("choose Allow", text)
        # Flathub's Firefox leaves the portal off; without this it never asks.
        self.assertIn("widget.use-xdg-desktop-portal.native-messaging = 1", text)
        self.assertIn(f"{INSTALL.HOST_NAME} org.mozilla.firefox", text)
        self.assertNotIn("snap.firefox", text)

    def test_flatpak_firefox_without_a_known_portal_gets_the_honest_story(self):
        for portal in (False, None):
            text = INSTALL.sandbox_advice([("firefox", "flatpak")], portal=portal)
            self.assertIn("most systems do not have yet", text)
            self.assertNotIn("choose Allow", text)

    def test_flatpak_firefox_is_not_given_a_sandbox_escape(self):
        text = INSTALL.sandbox_advice([("firefox", "flatpak")])
        self.assertIn("Sandboxed browsers on Linux", text)
        self.assertNotIn("flatpak override", text)
        self.assertNotIn("flatpak-spawn", text)

    def test_sandboxed_chromium_is_pointed_at_a_browser_that_can_start_it(self):
        """Chrome's folder mode, which needed no helper, is gone: a Snap or
        Flatpak Chromium is told to use a browser that can start one."""
        for kind in ("snap", "flatpak"):
            text = INSTALL.sandbox_advice([("chrome", kind)])
            self.assertIn("cannot start the helper", text)
            self.assertIn("Chrome from Google", text)
            self.assertNotIn("folder mode", text)

    def test_sandboxed_chromium_is_not_sent_to_another_snap(self):
        """On Ubuntu, apt's chromium-browser is the Snap itself, so "Chromium
        from your distribution" leads straight back to it. Google's .deb or
        .rpm is the way out; Firefox's Snap only where the portal is."""
        for kind in ("snap", "flatpak"):
            text = INSTALL.sandbox_advice([("chrome", kind)], portal=True)
            self.assertNotIn("Chromium from your distribution", text)
            self.assertIn(".deb", text)
            self.assertIn(".rpm", text)
            self.assertIn("chromium-browser", text)
            self.assertIn("Ubuntu 22.04", text)
            self.assertIn("desktop portal", text)
            # With no portal here, a Firefox Snap could not start it either.
            text = INSTALL.sandbox_advice([("chrome", kind)], portal=False)
            self.assertNotIn("Firefox", text)
            self.assertIn(".deb", text)

    def test_the_portal_check(self):
        Ok = type("R", (), {})
        def ran(code, out):
            r = Ok(); r.returncode = code; r.stdout = out
            return lambda argv: r
        iface = "interface org.freedesktop.portal.WebExtensions {"
        self.assertIs(INSTALL.portal_has_webextensions(ran(0, iface)), True)
        self.assertIs(INSTALL.portal_has_webextensions(ran(0, "interface x.y {")), False)
        self.assertIsNone(INSTALL.portal_has_webextensions(ran(1, "")))
        def missing(argv):
            raise FileNotFoundError("gdbus")
        self.assertIsNone(INSTALL.portal_has_webextensions(missing))


class TestWhereTheSnapPortalLooks(unittest.TestCase):
    """The portal reads the manifest from the real home's ~/.mozilla, and
    wants the manifest and the helper out of the confined browser's reach.
    A Snap's home access stops at hidden folders, so the helper must live in
    one - never in Downloads, where it used to."""

    def test_the_manifest_is_where_the_portal_reads(self):
        d = INSTALL.manifest_dirs("Linux", "firefox")[0]
        self.assertEqual(d, Path.home() / ".mozilla" / "native-messaging-hosts")

    def test_the_helper_lives_in_a_hidden_folder(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XDG_DATA_HOME", None)
            home = INSTALL.app_home("Linux")
        rel = home.relative_to(Path.home())
        self.assertTrue(rel.parts[0].startswith("."), home)


class TestInstallDryRun(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(INSTALL, "manifest_dirs", return_value=[tmp]):
                INSTALL.install("firefox", [], dry=True, remove=False)
            self.assertEqual(list(tmp.iterdir()), [])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_real_install_then_uninstall(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(INSTALL, "manifest_dirs", return_value=[tmp]), \
                 mock.patch.object(INSTALL.platform, "system", return_value="Linux"):
                INSTALL.install("firefox", [], dry=False, remove=False)
                target = tmp / f"{INSTALL.HOST_NAME}.json"
                self.assertTrue(target.exists())
                data = json.loads(target.read_text())
                self.assertEqual(data["name"], INSTALL.HOST_NAME)
                INSTALL.install("firefox", [], dry=False, remove=True)
                self.assertFalse(target.exists())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

class TestLauncherIsInterpreterPinned(unittest.TestCase):
    """The browser starts a native host with its own environment, not your
    shell's. Pointing the manifest at absh_host.py and trusting its
    "env python3" shebang broke a real install: a conda user's python3 was on
    their PATH and not on Firefox's, so the port opened and disconnected and
    the only symptom was "native helper not reachable"."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

    def _install(self):
        """Install into a throwaway HOME and find what landed.

        The manifest directory differs per OS - ~/.mozilla on Linux,
        ~/Library/Application Support/Mozilla on macOS - so search for it
        rather than naming one and failing everywhere else.
        """
        # ABSH_ENV_BUILD=off: what is tested is the manifest and launcher;
        # building the environment would download from PyPI and put an
        # absh-venv/ into this checkout.
        env = dict(os.environ, HOME=str(self.home), ABSH_ENV_BUILD="off")
        p = subprocess.run([sys.executable, str(ROOT / "native" / "install.py"),
                            "--browser", "firefox"],
                           env=env, check=True, capture_output=True, text=True)
        self.assertIn("not building the helper's Python environment", p.stdout)
        found = list(self.home.rglob("io.github.abshelper.json"))
        self.assertEqual(len(found), 1, f"expected one manifest, got {found}")
        return json.loads(found[0].read_text()), found[0].parent

    @unittest.skipIf(sys.platform.startswith("win"), "POSIX launcher")
    def test_the_manifest_points_at_a_launcher_not_the_py(self):
        manifest, _ = self._install()
        self.assertTrue(manifest["path"].endswith(".sh"),
                        f"manifest points at {manifest['path']!r}")

    @unittest.skipIf(sys.platform.startswith("win"), "POSIX launcher")
    def test_the_launcher_names_an_absolute_interpreter(self):
        manifest, _ = self._install()
        body = Path(manifest["path"]).read_text()
        self.assertIn(sys.executable, body)
        self.assertNotIn("env python", body, "must not depend on PATH")
        self.assertTrue(os.access(manifest["path"], os.X_OK), "must be executable")

    @unittest.skipIf(sys.platform.startswith("win"), "POSIX launcher")
    def test_it_answers_a_ping_with_no_python_on_PATH(self):
        """The actual regression: a stripped PATH is what the browser gives."""
        manifest, _ = self._install()
        body = json.dumps({"cmd": "ping"}).encode()
        p = subprocess.run([manifest["path"]],
                           input=struct.pack("<I", len(body)) + body,
                           capture_output=True, timeout=60,
                           env={"PATH": "/nonexistent", "HOME": str(self.home)})
        self.assertEqual(p.returncode, 0, p.stderr.decode()[:400])
        n = struct.unpack("<I", p.stdout[:4])[0]
        self.assertTrue(json.loads(p.stdout[4:4 + n])["ok"])
