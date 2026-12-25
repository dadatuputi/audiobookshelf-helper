"""The API key in the system keychain (absh/config.py), against a stand-in.

The stand-in is a `keyring` module put in sys.modules, so config.py's own
handling - the probe, the timeout, the read-back - is what runs. No test
here touches a real keychain.

What matters most is the one promise: the key is never lost. It leaves the
file only after the keychain has taken it and given the same key back, and
any failure on the way leaves the file as it was.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from absh import config  # noqa: E402

KEY = "abs-api-key-1234"


class Backend:
    priority = 5

    def __init__(self):
        self.items = {}
        self.calls = []
        self.fail_set = False
        self.lie = False
        self.hang = None

    def get_password(self, service, user):
        self.calls.append("get")
        if self.hang:
            self.hang.wait(5)
        v = self.items.get((service, user))
        return v[::-1] if (self.lie and v) else v

    def set_password(self, service, user, value):
        self.calls.append("set")
        if self.fail_set:
            raise RuntimeError("the keychain is locked")
        self.items[(service, user)] = value

    def delete_password(self, service, user):
        self.calls.append("delete")
        self.items.pop((service, user), None)


class KeychainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="absh-kc-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = {k: v for k, v in os.environ.items()
               if k not in ("ABSH_CONFIG", "ABSH_API_KEY", "ABSH_KEYRING")}
        env["XDG_CONFIG_HOME"] = str(self.tmp)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.backend = Backend()
        self.use(self.backend)
        self.path = self.tmp / "absh" / "config.json"

    def use(self, backend):
        mod = types.ModuleType("keyring")
        mod.get_keyring = lambda: backend
        p = mock.patch.dict(sys.modules, {"keyring": mod})
        p.start()
        self.addCleanup(p.stop)
        k = mock.patch.object(config, "keychain", config._Keychain())
        k.start()
        self.addCleanup(k.stop)

    def write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data))

    def file(self):
        return json.loads(self.path.read_text())

    @property
    def stored(self):
        return self.backend.items.get((config.KEYRING_SERVICE, config.KEYRING_USER))


class Migrates(KeychainCase):
    def test_a_key_in_the_file_moves_to_the_keychain(self):
        self.write({"absUrl": "http://abs", "apiKey": KEY})
        self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.stored, KEY)
        self.assertNotIn("apiKey", self.file())
        self.assertEqual(self.file()[config.STORE_FIELD], "keychain")
        self.assertEqual(self.file()["absUrl"], "http://abs")
        # And it is read back from there next time.
        self.assertEqual(config.load()["apiKey"], KEY)

    def test_only_when_asked(self):
        # The command line asks (absh/cli.py); the browser's requests do
        # not, so a ping never sets off a keychain prompt.
        self.write({"absUrl": "http://abs", "apiKey": KEY})
        self.assertEqual(config.load()["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)
        self.assertEqual(self.backend.calls, [])

    def test_stays_in_the_file_when_the_keychain_refuses_it(self):
        self.backend.fail_set = True
        self.write({"apiKey": KEY})
        self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)
        self.assertNotIn(config.STORE_FIELD, self.file())

    def test_stays_in_the_file_when_the_keychain_gives_back_another_key(self):
        self.backend.lie = True
        self.write({"apiKey": KEY})
        self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)

    def test_stays_in_the_file_with_no_keychain(self):
        self.use(type("Fail", (), {"priority": 0})())
        self.write({"apiKey": KEY})
        self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)
        where, why = config.key_storage()
        self.assertEqual(where, "file")
        self.assertIn("no system keychain", why)

    def test_stays_in_the_file_without_keyring_installed(self):
        with mock.patch.dict(sys.modules, {"keyring": None}):
            config.keychain = config._Keychain()
            self.write({"apiKey": KEY})
            self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)
        self.assertIn("not installed", config.keychain.problem)

    def test_stays_in_the_file_when_the_keychain_never_answers(self):
        # A locked collection waiting on an unlock prompt nobody sees.
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.backend.hang = gate
        self.write({"apiKey": KEY})
        with mock.patch.object(config, "KEYRING_TIMEOUT", 0.2):
            self.assertEqual(config.load(migrate=True)["apiKey"], KEY)
        self.assertEqual(self.file()["apiKey"], KEY)

    def test_can_be_turned_off(self):
        os.environ["ABSH_KEYRING"] = "off"
        self.write({"apiKey": KEY})
        config.load(migrate=True)
        self.assertEqual(self.file()["apiKey"], KEY)
        self.assertEqual(self.backend.calls, [])

    def test_a_chosen_file_keeps_its_own_key(self):
        chosen = self.tmp / "elsewhere.json"
        chosen.write_text(json.dumps({"apiKey": KEY}))
        self.assertEqual(config.load(path=chosen)["apiKey"], KEY)
        config.update({"apiKey": "new"}, path=chosen)
        self.assertEqual(json.loads(chosen.read_text())["apiKey"], "new")
        os.environ["ABSH_CONFIG"] = str(chosen)
        config.load(migrate=True)
        self.assertEqual(self.backend.calls, [])


class Reads(KeychainCase):
    def test_a_key_in_the_file_wins_over_the_keychain(self):
        self.backend.fail_set = True
        self.backend.items[(config.KEYRING_SERVICE, config.KEYRING_USER)] = "old"
        self.write({"apiKey": KEY, config.STORE_FIELD: "keychain"})
        self.assertEqual(config.load()["apiKey"], KEY)

    def test_the_keychain_is_not_asked_when_the_key_is_given(self):
        self.write({config.STORE_FIELD: "keychain"})
        self.assertEqual(config.load({"apiKey": "from-the-request"})["apiKey"],
                         "from-the-request")
        os.environ["ABSH_API_KEY"] = "from-env"
        self.assertEqual(config.load()["apiKey"], "from-env")
        self.assertEqual(config.load(secret=False)["absUrl"], "")
        self.assertNotIn("get", self.backend.calls)

    def test_an_unreadable_keychain_says_so(self):
        self.write({config.STORE_FIELD: "keychain"})
        self.use(type("Fail", (), {"priority": 0})())
        cfg = config.load()
        self.assertEqual(cfg["apiKey"], "")
        gap = " ".join(config.missing(cfg))
        self.assertIn("system keychain", gap)
        self.assertIn("absh config --key", gap)


class HostRequests(KeychainCase):
    """The browser's requests read the key from the keychain only for the
    commands that send it to the server. Anything else - ping, which the
    extension sends every time a page opens, above all - must not set off a
    keychain prompt or wait on a locked one."""

    SERVER = ("libraries", "folders", "group", "status", "pull", "push")

    def setUp(self):
        super().setUp()
        from absh import host
        self.host = host
        self.backend.items[(config.KEYRING_SERVICE, config.KEYRING_USER)] = KEY
        self.write({"absUrl": "http://abs", config.STORE_FIELD: "keychain",
                    "devicePath": str(self.tmp)})

    def test_the_server_commands_are_the_extensions(self):
        lib = (ROOT / "extension" / "src" / "lib.js").read_text(encoding="utf-8")
        line = next(ln for ln in lib.splitlines() if "SERVER_COMMANDS = new Set" in ln)
        self.assertEqual(sorted(self.host.SERVER_COMMANDS),
                         sorted(w.strip('" ') for w in
                                line.split("[", 1)[1].split("]", 1)[0].split(",")))
        self.assertEqual(sorted(self.host.SERVER_COMMANDS), sorted(self.SERVER))

    def test_ping_does_not_read_the_keychain(self):
        with mock.patch.object(config.keychain, "get",
                               side_effect=AssertionError("keychain read")) as get:
            out = self.host.handle({"cmd": "ping"})
        get.assert_not_called()
        self.assertTrue(out["ok"], out)
        # A key kept in the keychain counts as set.
        self.assertTrue(out["configured"], out)
        self.assertEqual(out["missing"], [])

    def test_but_not_for_another_server(self):
        # The key belongs to the server it was stored with (host.settings).
        out = self.host.handle({"cmd": "ping", "absUrl": "http://elsewhere"})
        self.assertFalse(out["configured"], out)
        out = self.host.handle({"cmd": "config", "absUrl": "http://elsewhere"})
        self.assertEqual(out["config"]["apiKey"], "")

    def test_nor_do_devices_config_or_remove(self):
        for msg in ({"cmd": "devices"}, {"cmd": "config"},
                    {"cmd": "remove", "names": ["x"]}):
            self.backend.calls.clear()
            self.host.handle(msg)
            self.assertNotIn("get", self.backend.calls, msg)

    def test_config_still_says_a_key_is_kept(self):
        out = self.host.handle({"cmd": "config"})
        self.assertEqual(out["config"]["apiKey"], "***")
        self.assertNotIn(KEY, json.dumps(out))

    def test_the_server_commands_read_it(self):
        for cmd in self.SERVER:
            self.assertEqual(self.host.settings({"cmd": cmd})["apiKey"], KEY, cmd)

    def test_a_key_the_keychain_cannot_give_is_still_missing_for_them(self):
        self.backend.items.clear()
        cfg = self.host.settings({"cmd": "libraries"})
        self.assertTrue(config.missing(cfg, need_device=False))

    def test_no_request_moves_a_key_from_the_file(self):
        self.write({"absUrl": "http://abs", "apiKey": KEY})
        for cmd in ("ping", "libraries"):
            self.backend.calls.clear()
            self.host.settings({"cmd": cmd})
            self.assertNotIn("set", self.backend.calls)
        self.assertEqual(self.file()["apiKey"], KEY)


class Writes(KeychainCase):
    def test_a_new_key_goes_to_the_keychain_not_the_file(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.assertEqual(self.stored, KEY)
        self.assertNotIn("apiKey", self.file())
        self.assertNotIn(KEY, self.path.read_text())
        self.assertEqual(config.key_storage(), ("keychain", None))

    def test_a_new_key_goes_to_the_file_when_the_keychain_fails(self):
        self.backend.fail_set = True
        config.update({"apiKey": KEY})
        self.assertEqual(self.file()["apiKey"], KEY)

    def test_clearing_the_key_clears_the_keychain_too(self):
        config.update({"apiKey": KEY})
        config.update({"apiKey": ""})
        self.assertIsNone(self.stored)
        self.assertEqual(config.load()["apiKey"], "")
        self.assertNotIn(config.STORE_FIELD, self.file())

    def test_other_settings_leave_the_key_alone(self):
        config.update({"apiKey": KEY})
        config.update({"devicePath": "/media/PLAYER"})
        self.assertEqual(config.load()["apiKey"], KEY)
        self.assertEqual(self.file()[config.STORE_FIELD], "keychain")

    def test_export_puts_the_key_back_in_the_file(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.assertTrue(config.export_key_to_file())
        self.assertEqual(self.file()["apiKey"], KEY)
        self.assertNotIn(config.STORE_FIELD, self.file())
        self.assertFalse(config.export_key_to_file())     # nothing left to move


    def test_export_refuses_when_the_keychain_does_not_give_the_key(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.use(None)                          # the store stops answering
        with self.assertRaises(config.KeyUnavailable) as e:
            config.export_key_to_file()
        self.assertIn("keychain", str(e.exception))
        # The file is as it was: still saying where the key is.
        self.assertEqual(self.file()[config.STORE_FIELD], "keychain")
        self.assertNotIn("apiKey", self.file())

    def test_export_refuses_when_the_keychain_has_lost_the_key(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.backend.items.clear()
        with self.assertRaises(config.KeyUnavailable) as e:
            config.export_key_to_file()
        self.assertIn("holds no", str(e.exception))


class Forgets(KeychainCase):
    """Uninstall takes the key out of the keychain (native/install.py)."""

    def test_removes_the_entry_and_the_files_mention_of_it(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.assertIsNone(config.forget_keychain_key())
        self.assertIsNone(self.stored)
        self.assertNotIn(config.STORE_FIELD, self.file())
        self.assertEqual(self.file()["absUrl"], "http://abs")

    def test_nothing_there_is_not_a_failure(self):
        self.assertIsNone(config.forget_keychain_key())
        self.assertFalse(self.path.exists())     # no file made for it

    def test_a_store_that_does_not_answer_says_so_and_changes_nothing(self):
        config.update({"apiKey": KEY, "absUrl": "http://abs"})
        self.use(None)
        why = config.forget_keychain_key()
        self.assertTrue(why)
        self.assertEqual(self.stored, KEY)
        self.assertEqual(self.file()[config.STORE_FIELD], "keychain")

    def test_a_store_that_hangs_is_given_up_on(self):
        import threading
        config.update({"apiKey": KEY})
        self.backend.hang = threading.Event()
        self.addCleanup(self.backend.hang.set)
        self.backend.delete_password = lambda s, u: self.backend.hang.wait(5)
        with mock.patch.object(config, "KEYRING_TIMEOUT", 0.2):
            self.use(self.backend)
            self.assertIn("did not answer", config.forget_keychain_key())

if __name__ == "__main__":
    unittest.main()
