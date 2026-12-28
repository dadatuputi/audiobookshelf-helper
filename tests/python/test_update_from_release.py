"""Update the helper people have installed to the one in this checkout.

The release that matters for an update is the one already installed: its
updater, not this checkout's, downloads, verifies and swaps in the next
version. Releases up to v1.0.0-beta.8 know nothing of the helper's own Python
environment (absh/runtime.py), the keychain or PyNaCl; later ones build it
when installed. So this installs the
newest published release into a throwaway home, exactly as a person would
(its own install.py), gives it a config, an API key and a player with an
index, and then has it update itself - through the Update button's own
command - to a release built from this checkout by tools/package.py and
signed by tools/sign_release.py, with a test key pinned in the installed
copy the way a maintainer pins one. Then:

- the update succeeded, and the new helper answers ping through the launcher
  the old install.py wrote;
- the new helper built its environment by itself, and runs in it;
- the config, the API key (moved into a stand-in keychain - no real one is
  touched) and the player's index are all still there;
- and the new helper can update itself again, with its own updater.

It downloads the release from GitHub and the helper's dependencies from
PyPI, so it runs only when asked: ABSH_UPGRADE_TEST=1. ABSH_UPGRADE_FROM
names a release tag to start from instead of the newest one.
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
from absh import releases, signing  # noqa: E402
import test_update as TU  # noqa: E402  (its feed; a module, so its tests are not collected here)

REPO = "dadatuputi/audiobookshelf-helper"
API = "https://api.github.com"
APP = "audiobookshelf-helper-app-"
TEST_KEY = bytes(range(100, 132))       # a throwaway signing key, pinned below
API_KEY = "test-api-key-0123456789"
ENV_TIMEOUT = 15 * 60


def _get(url, binary=True):
    headers = {"User-Agent": "absh-update-test", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith(API):
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
        data = r.read()
    return data if binary else json.loads(data.decode("utf-8"))


def published_release():
    """The release to start from: named, or the newest published one."""
    tag = os.environ.get("ABSH_UPGRADE_FROM")
    if tag:
        return _get(f"{API}/repos/{REPO}/releases/tags/{tag}", binary=False)
    listing = _get(f"{API}/repos/{REPO}/releases?per_page=30", binary=False)
    best = None
    for rel in listing:
        if rel.get("draft") or releases.parse(rel.get("tag_name")) is None:
            continue
        if best is None or releases.compare(rel["tag_name"], best["tag_name"]) == 1:
            best = rel
    return best


def frames(*msgs):
    out = b""
    for m in msgs:
        body = json.dumps(m).encode("utf-8")
        out += struct.pack("<I", len(body)) + body
    return out


def replies(out):
    got = []
    while len(out) >= 4:
        n = struct.unpack("<I", out[:4])[0]
        got.append(json.loads(out[4:4 + n].decode("utf-8")))
        out = out[4 + n:]
    return got


KEYRING_BACKEND = textwrap.dedent('''\
    """A stand-in keychain: a JSON file, so the test touches no real one."""
    import json, os
    from keyring.backend import KeyringBackend


    class FileKeyring(KeyringBackend):
        priority = 1

        def _items(self):
            try:
                with open(os.environ["ABSH_TEST_KEYRING"]) as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        def get_password(self, service, username):
            return self._items().get(service + "/" + username)

        def set_password(self, service, username, password):
            items = self._items()
            items[service + "/" + username] = password
            with open(os.environ["ABSH_TEST_KEYRING"], "w") as f:
                json.dump(items, f)

        def delete_password(self, service, username):
            items = self._items()
            items.pop(service + "/" + username, None)
            with open(os.environ["ABSH_TEST_KEYRING"], "w") as f:
                json.dump(items, f)
''')


@unittest.skipUnless(os.environ.get("ABSH_UPGRADE_TEST") == "1",
                     "downloads a release and PyPI packages; set ABSH_UPGRADE_TEST=1")
class UpdateFromPublishedRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="absh-upgrade-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        kr = self.tmp / "keyring-backend"
        kr.mkdir()
        (kr / "abshtestkeyring.py").write_text(KEYRING_BACKEND)
        self.keyring_file = self.tmp / "keychain.json"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ABSH_") and k not in ("PYTHONPATH", "PYTHONHOME")}
        no_proxy = ",".join(filter(None, [os.environ.get("NO_PROXY"), "127.0.0.1", "localhost"]))
        env.update({
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "LOCALAPPDATA": str(self.home / "AppData" / "Local"),
            "APPDATA": str(self.home / "AppData" / "Roaming"),
            "NO_PROXY": no_proxy, "no_proxy": no_proxy,
            # The stand-in keychain, for every Python that loads keyring.
            "PYTHONPATH": str(kr),
            "PYTHON_KEYRING_BACKEND": "abshtestkeyring.FileKeyring",
            "ABSH_TEST_KEYRING": str(self.keyring_file),
            "PYTHONIOENCODING": "utf-8",
        })
        self.env = env
        self.feeds = []
        self.addCleanup(lambda: [f.close() for f in self.feeds])

    # ------------------------------------------------------------- helpers
    def download_published(self):
        rel = published_release()
        self.assertIsNotNone(rel, "no published release to start from")
        assets = {a["name"]: a["browser_download_url"] for a in rel["assets"]}
        name = next(n for n in assets if n.startswith(APP) and n.endswith(".zip"))
        blob = _get(assets[name])
        manifest = _get(assets[signing.MANIFEST_NAME])
        sig = _get(assets[signing.SIGNATURE_NAME])
        # What people have installed is the genuine article - and this
        # checkout's verifier (PyNaCl) accepts what the old signer made.
        signing.verify(manifest, sig, signing.read_pinned(ROOT / "absh" / "release_keys.py"))
        tag, digests = signing.parse_manifest(manifest)
        self.assertEqual(tag, rel["tag_name"])
        self.assertEqual(signing.hashlib.sha256(blob).hexdigest(), digests[name])
        where = self.tmp / "download"
        where.mkdir()
        (where / name).write_bytes(blob)
        with zipfile.ZipFile(where / name) as z:
            z.extractall(where / "unzipped")
        return rel["tag_name"], where / "unzipped"

    def install_published(self, unzipped):
        """As a person would: install.py from the unzipped download."""
        if os.name == "nt":
            # Not main(): that writes HKCU registry keys, which on a developer's
            # machine are their real Firefox's. place() and the launcher are
            # everything the update touches.
            # A release with its own environment (absh/runtime.py, from
            # v1.0.0-beta.9) builds it here too, as its main() would.
            script = ("import sys, install; from pathlib import Path; "
                      "host = install.place(False); "
                      "build = getattr(install, 'build_env', None); "
                      "ok = build(host, False) if build else True; "
                      "install.write_windows_launcher(Path(sys.argv[1]), host); "
                      "print(host); sys.exit(0 if ok else 1)")
            launcher = self.home / "absh_host.bat"
            p = subprocess.run([sys.executable, "-c", script,
                                str(launcher)], cwd=unzipped, env=self.env,
                               capture_output=True, text=True, timeout=300)
        else:
            p = subprocess.run([sys.executable, "install.py", "--browser", "firefox"],
                               cwd=unzipped, env=self.env, capture_output=True,
                               text=True, timeout=300)
            found = sorted(self.home.rglob("absh_host.sh"))
            self.assertEqual(len(found), 1, p.stdout + p.stderr)
            launcher = found[0]
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        homes = [d for d in (self.home / ".local" / "share" / "audiobookshelf-helper",
                             self.home / "Library" / "Application Support" / "Audiobookshelf Helper",
                             self.home / "AppData" / "Local" / "Audiobookshelf Helper")
                 if (d / "absh_host.py").is_file()]
        self.assertEqual(len(homes), 1, p.stdout + p.stderr)
        return homes[0], launcher

    def talk(self, launcher, *msgs, timeout=300):
        p = subprocess.run([str(launcher)], input=frames(*msgs), env=self.env,
                           capture_output=True, timeout=timeout, cwd=str(self.tmp))
        got = {r.get("rid"): r for r in replies(p.stdout) if r.get("event") != "step"}
        return got, p

    def release_from_checkout(self, tag):
        """tools/package.py's helper archive and manifest, signed by
        tools/sign_release.py ci-sign with the test key."""
        sys.path.insert(0, str(ROOT / "tools"))
        out = self.tmp / f"release-{tag}"
        import importlib.util
        spec = importlib.util.spec_from_file_location("pkg_for_test", ROOT / "tools" / "package.py")
        PK = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(PK)
        native = PK.build_native(out, tag.lstrip("v"))
        (out / signing.MANIFEST_NAME).write_bytes(signing.manifest_for(tag, [native]))
        keys = self.tmp / "test_keys.py"
        keys.write_text(f'KEYS = ["{signing.format_key(signing.public_key(TEST_KEY))}"]\n')
        env = dict(os.environ, RELEASE_SIGNING_KEY=signing.format_key(TEST_KEY))
        # SHA256SUMS.sshsig too where the release signer can make it (Linux,
        # as in the release workflow), so the second update - this commit's
        # updater - checks it with ssh-keygen there.
        sshsig = (signing.ssh_keygen() is not None
                  and importlib.util.find_spec("cryptography") is not None)
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "sign_release.py"), "ci-sign",
                            "--tag", tag, "--manifest", str(out / signing.MANIFEST_NAME),
                            "--out", str(out / signing.SIGNATURE_NAME),
                            "--keys-file", str(keys)] + ([] if sshsig else ["--no-sshsig"]),
                           env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        assets = {native.name: native.read_bytes()}
        for n in (signing.MANIFEST_NAME, signing.SIGNATURE_NAME) + (
                (signing.SSHSIG_NAME,) if sshsig else ()):
            assets[n] = (out / n).read_bytes()
        feed = TU.Feed(tag, assets)
        self.feeds.append(feed)
        self.env["ABSH_UPDATE_API"] = feed.api
        return tag

    def next_tag(self, after, step):
        major, minor, patch, pre = releases.parse(after)
        if pre:
            *head, n = pre
            n = n + step if isinstance(n, int) else step
            tag = f"v{major}.{minor}.{patch}-" + ".".join(map(str, [*head, n]))
        else:
            tag = f"v{major}.{minor}.{patch + step}"
        self.assertTrue(releases.newer(tag, after))
        return tag

    def wait_for_env(self, app):
        deadline = time.time() + ENV_TIMEOUT
        while time.time() < deadline:
            p = subprocess.run([sys.executable, "-I", str(app / "absh" / "runtime.py"),
                                "status", str(app)], capture_output=True, text=True,
                               env=self.env, timeout=60)
            st = json.loads(p.stdout)
            if st["state"] in ("ready", "failed"):
                return st
            time.sleep(3)
        log = app / "absh-venv" / "build.log"
        self.fail("the environment was not built in time:\n"
                  + (log.read_text(errors="replace")[-3000:] if log.exists() else "no log"))

    # --------------------------------------------------------------- tests
    def test_a_fresh_install_builds_the_environment_and_runs_in_it(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pkg_fresh", ROOT / "tools" / "package.py")
        PK = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(PK)
        native = PK.build_native(self.tmp / "release", "1.2.3-beta.4")
        unzipped = self.tmp / "download"
        with zipfile.ZipFile(native) as z:
            z.extractall(unzipped)
        if os.name == "nt":
            script = ("import sys, install; from pathlib import Path; "
                      "host = install.place(False); "
                      "ok = install.build_env(host, False); "
                      "install.write_windows_launcher(Path(sys.argv[1]), host); "
                      "sys.exit(0 if ok else 1)")
            launcher = self.home / "absh_host.bat"
            p = subprocess.run([sys.executable, "-c", script, str(launcher)], cwd=unzipped,
                               env=self.env, capture_output=True, text=True, timeout=ENV_TIMEOUT)
        else:
            p = subprocess.run([sys.executable, "install.py", "--browser", "firefox"],
                               cwd=unzipped, env=self.env, capture_output=True, text=True,
                               timeout=ENV_TIMEOUT)
            launcher = next(self.home.rglob("absh_host.sh"), None)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("environment ready", p.stdout)
        got, p = self.talk(launcher, {"cmd": "ping", "rid": 1})
        self.assertEqual(got[1]["release"], "1.2.3-beta.4", p.stderr)
        self.assertEqual(got[1]["env"]["state"], "ready")
        self.assertTrue(got[1]["env"]["active"], got[1])

    def test_the_published_release_updates_to_this_checkout_and_beyond(self):
        old_tag, unzipped = self.download_published()
        app, launcher = self.install_published(unzipped)
        old = old_tag.lstrip("v")

        # What the person has: settings with a key, a player with an index.
        player = self.tmp / "PLAYER"
        (player / "AUDIOBOOKS" / "Author - Title").mkdir(parents=True)
        (player / ".absh").mkdir()
        index = json.dumps({"version": 1, "entries": {"Author - Title": {
            "id": "li_1", "title": "Title", "size": 1}}}).encode()
        (player / ".absh" / "index.json").write_bytes(index)
        conf = self.home / ".config" / "absh" / "config.json"
        conf.parent.mkdir(parents=True)
        settings = {"absUrl": "http://abs.example:13378", "apiKey": API_KEY,
                    "devicePath": str(player), "subdir": "AUDIOBOOKS"}
        conf.write_text(json.dumps(settings))
        # The maintainer's key for this test, pinned the way release_keys.py
        # pins the real one.
        (app / "absh" / "release_keys.py").write_text(
            f'KEYS = ["{signing.format_key(signing.public_key(TEST_KEY))}"]\n')

        got, p = self.talk(launcher, {"cmd": "ping", "rid": 1})
        self.assertEqual(got[1]["release"], old, p.stderr)
        if (unzipped / "absh" / "runtime.py").is_file():
            # v1.0.0-beta.9 on: its install.py built the environment.
            self.assertEqual(got[1]["env"]["state"], "ready", got[1])
            self.assertTrue(got[1]["env"]["active"], got[1])
        else:
            self.assertNotIn("env", got[1])

        # 1. The old helper's Update button installs this checkout.
        new = self.release_from_checkout(self.next_tag(old_tag, 1))
        got, p = self.talk(launcher, {"cmd": "update", "rid": 1, "progress": True})
        self.assertTrue(got[1].get("ok") and got[1].get("updated"),
                        f"{got}\n{p.stderr.decode(errors='replace')}")
        self.assertEqual(got[1]["to"], new)
        self.assertTrue((app / "absh" / "runtime.py").is_file())
        self.assertTrue((app / "absh" / "requirements.txt").is_file())

        # 2. Its first start began building the environment; it finishes.
        st = self.wait_for_env(app)
        self.assertEqual(st["state"], "ready", st)
        self.assertTrue(Path(st["env"]).is_dir())

        # 3. Through the launcher the old install.py wrote, the new helper
        #    answers from its environment, with everything kept.
        got, p = self.talk(launcher, {"cmd": "ping", "rid": 1})
        ping = got[1]
        self.assertTrue(ping["ok"], p.stderr)
        self.assertEqual(ping["release"], new.lstrip("v"))
        self.assertEqual(ping["env"]["state"], "ready")
        self.assertTrue(ping["env"]["active"], ping)
        self.assertTrue(ping["configured"], ping)
        self.assertIsNone(ping["updateRefused"], ping)
        self.assertEqual((player / ".absh" / "index.json").read_bytes(), index)
        kept = json.loads(conf.read_text())
        for k in ("absUrl", "devicePath", "subdir"):
            self.assertEqual(kept[k], settings[k])
        # The browser's requests leave the key where it is: moving it would
        # write to the keychain, which can prompt (absh/config.py).
        self.assertEqual(kept["apiKey"], API_KEY)
        # The command line, started as the README says, moves it to the
        # keychain, and only after it read back.
        p = subprocess.run([sys.executable, "-m", "absh.cli", "config"], cwd=app,
                           env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("system keychain", p.stdout)
        kept = json.loads(conf.read_text())
        self.assertNotIn("apiKey", kept)
        self.assertEqual(kept["apiKeyStore"], "keychain")
        self.assertEqual(json.loads(self.keyring_file.read_text()),
                         {"audiobookshelf-helper/apiKey": API_KEY})
        # And the helper still counts it as set, without reading it.
        got, p = self.talk(launcher, {"cmd": "ping", "rid": 1})
        self.assertTrue(got[1]["configured"], got[1])

        # 4. And the new updater - PyNaCl, the environment step - works too.
        #    The update brought this checkout's trust list; pin the test key
        #    again, as the maintainer's would already be there.
        (app / "absh" / "release_keys.py").write_text(
            f'KEYS = ["{signing.format_key(signing.public_key(TEST_KEY))}"]\n')
        newer = self.release_from_checkout(self.next_tag(new, 1))
        got, p = self.talk(launcher, {"cmd": "update", "rid": 1, "progress": True})
        self.assertTrue(got[1].get("ok") and got[1].get("updated"),
                        f"{got}\n{p.stderr.decode(errors='replace')}")
        got, p = self.talk(launcher, {"cmd": "ping", "rid": 1})
        self.assertEqual(got[1]["release"], newer.lstrip("v"), p.stderr)
        self.assertTrue(got[1]["env"]["active"])
        self.assertTrue(got[1]["configured"])


@unittest.skipUnless(os.environ.get("ABSH_UPGRADE_TEST") == "1",
                     "downloads PyPI packages; set ABSH_UPGRADE_TEST=1")
@unittest.skipUnless(sys.platform == "darwin", "macOS quarantine")
class BuiltByTheBrowser(unittest.TestCase):
    """The helper builds its own environment when the browser starts it after
    an update. On macOS everything that build writes is then quarantined, as
    the browser's child, and Gatekeeper refuses to load a quarantined wheel's
    compiled module (PyNaCl's _sodium.abi3.so: "Not Opened"). Here the build
    runs in a process marked the way the browser's are (quarantined.py), and
    the environment it leaves must carry no quarantine flag and import."""

    def test_an_environment_built_under_quarantine_is_usable(self):
        tmp = Path(tempfile.mkdtemp(prefix="absh-qtn-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        root = tmp / "install"
        shutil.copytree(ROOT / "absh", root / "absh",
                        ignore=shutil.ignore_patterns("__pycache__"))
        probe = tmp / "written-under-quarantine"
        script = (f"import pathlib, subprocess, sys; "
                  f"pathlib.Path({str(probe)!r}).write_text('x'); "
                  f"sys.exit(subprocess.run([sys.executable, '-I', "
                  f"{str(root / 'absh' / 'runtime.py')!r}, 'build', {str(root)!r}]).returncode)")
        p = subprocess.run([sys.executable, str(HERE / "quarantined.py"),
                            sys.executable, "-c", script],
                           capture_output=True, text=True, timeout=ENV_TIMEOUT)
        self.assertNotEqual(p.returncode, 97, p.stderr)       # simulated, or say why not

        def flagged(path):
            return "com.apple.quarantine" in subprocess.run(
                ["xattr", str(path)], stdout=subprocess.PIPE, text=True).stdout

        # The simulation took: what that process wrote outside the build is marked.
        self.assertTrue(flagged(probe), "the process was not quarantining")
        log = root / "absh-venv" / "build.log"
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr +
                         (log.read_text() if log.exists() else ""))
        env = root / "absh-venv" / (root / "absh-venv" / "current").read_text().strip()
        left = [str(f) for f in env.rglob("*") if not f.is_symlink() and flagged(f)]
        self.assertEqual(left, [], "files of the environment still quarantined")
        sodium = list(env.rglob("_sodium*.so"))
        self.assertTrue(sodium, "no compiled PyNaCl module to check")
        # And it imports, from a process that is quarantining too, as the
        # helper is when the browser starts it.
        py = env / "bin" / "python"
        p = subprocess.run([sys.executable, str(HERE / "quarantined.py"), str(py), "-I", "-c",
                            "import nacl.signing, keyring"],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)


if __name__ == "__main__":
    unittest.main()
