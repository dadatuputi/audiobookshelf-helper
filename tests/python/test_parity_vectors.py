"""The fixtures that hold the Chromium folder backend to the helper's rules.

tests/fixtures/parity/*.json record what absh does - naming, the files a pull
writes, scan and classification, the built-in tag readers. The JavaScript
port in extension/src/folder.js is tested against the same files
(tests/js/folder.test.js, and in a real browser by tests/e2e/folder.spec.js).

This side regenerates them from the real code and compares. So changing a rule
in absh/ fails here until `python3 tools/parity_vectors.py --write` is run, and
that in turn fails the JavaScript tests until folder.js agrees. A change
cannot reach one implementation and not the other.
"""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("parity_vectors", ROOT / "tools" / "parity_vectors.py")
PV = importlib.util.module_from_spec(spec)
spec.loader.exec_module(PV)

FIX = ROOT / "tests" / "fixtures" / "parity"
HINT = "absh and the parity fixtures disagree - run: python3 tools/parity_vectors.py --write"


class TestParityVectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fresh = PV.generate()

    def committed(self, name):
        return json.loads((FIX / name).read_text(encoding="utf-8"))

    def compare(self, name, *sections):
        want = self.committed(name)
        got = json.loads(PV.dumps(self.fresh[name]))
        for s in sections:
            with self.subTest(section=s):
                self.assertEqual(got[s], want[s], f"{name} [{s}]: {HINT}")
        self.assertEqual(got, want, f"{name}: {HINT}")

    def test_naming(self):
        self.compare("naming.json", "clean", "targetName", "safeSubdir", "path", "outExt",
                     "sourceExt", "normKey", "normalizeItem", "pull", "push", "remove")

    def test_pulls_come_out_the_same_where_a_name_opens_in_either_form(self):
        """The fixtures are made on Linux, which tells "й" composed from
        decomposed; APFS, and Chrome's folder access on a Mac, open either
        by the other. A pull that looked a name up instead of reading the
        listing came out differently on the macOS runner, so each pull is
        run again here on a disk that folds them (tests/python/foldfs.py)."""
        from foldfs import normalization_blind
        for case in self.committed("naming.json")["pull"]:
            with self.subTest(case=case["name"]), normalization_blind():
                got = json.loads(PV.dumps(PV.run_pull(case)))
                self.assertEqual(got, case["expect"])

    def test_pulls_come_out_the_same_where_a_name_opens_in_any_case(self):
        """FAT and exFAT player cards, and a Mac's own disks, also open
        "Old A" on a file listed "old a". Each pull is run again on a disk
        that folds case as well (tests/python/foldfs.py), so a lookup by name
        that only works there, or only here, shows."""
        from foldfs import case_blind
        for case in self.committed("naming.json")["pull"]:
            with self.subTest(case=case["name"]), case_blind():
                got = json.loads(PV.dumps(PV.run_pull(case)))
                self.assertEqual(got, case["expect"])

    def test_device_scan_and_classification(self):
        self.compare("device.json", "server", "cases")

    def test_builtin_tag_readers(self):
        self.compare("tags.json", "files", "books")

    def test_the_files_on_disk_are_exactly_what_the_generator_writes(self):
        """Byte for byte, so a hand edit to a fixture is caught too."""
        self.assertEqual(PV.main(["--check"]), 0, HINT)

    def test_every_rule_has_cases(self):
        """An empty section would pass in both languages and prove nothing."""
        n = self.fresh["naming.json"]
        for k, v in n.items():
            self.assertTrue(v, f"naming.json has no {k} cases")
        self.assertGreaterEqual(len(self.fresh["device.json"]["cases"]), 5)
        self.assertGreaterEqual(len(self.fresh["tags.json"]["files"]), 20)

    def test_the_cases_cover_what_a_port_gets_wrong(self):
        """The rules a reimplementation is likeliest to miss, each pinned by
        at least one vector rather than left to chance."""
        n = self.fresh["naming.json"]
        clean = {c["in"]: c["out"] for c in n["clean"]}
        self.assertEqual(clean["x\x7fy"], "x\x7fy")           # DEL is not reserved
        self.assertEqual(clean["///"], "Untitled")             # nothing survives
        # Other scripts are kept; accents on Latin letters still fold.
        self.assertEqual(clean["日本語"], "日本語")
        self.assertEqual(clean["Crème - Война и мир"], "Creme - Война и мир")
        self.assertEqual(clean["😀日本😀"], "日本")
        # Windows device names, and dots ending a name, do not reach a card.
        self.assertEqual(clean["NUL.txt"], "NUL_.txt")
        self.assertEqual(clean["COM10"], "COM10")
        self.assertEqual(clean["Ends in dots..."], "Ends in dots")
        # A name is cut by UTF-8 bytes, which a port counting UTF-16 misses.
        fit = {(c["in"], c["n"]): c["out"] for c in n["fit"]}
        self.assertEqual(fit[("😀" * 30, 10)], "😀😀")
        # A title with nothing left is no key: it would match every other.
        keys = {(c["title"], c["author"]): c["out"] for c in n["normKey"]}
        self.assertIsNone(keys[("", "")])
        self.assertNotEqual(keys[("Анна Каренина", "Лев Толстой")],
                            keys[("Война и мир", "Лев Толстой")])
        two = next(c for c in self.fresh["device.json"]["cases"]
                   if c["name"] == "two books by one author in another script")["expect"]
        self.assertEqual(two["both"], [{"itemId": "li_ak", "matchedBy": "tags", "name": "rip2.m4a"}])
        # Templates substitute in order, so a placeholder inside a value is
        # itself replaced.
        tn = {(json.dumps(c["book"], sort_keys=True), c["template"]): c["out"]
              for c in n["targetName"]}
        self.assertEqual(tn[(json.dumps({"author": "{title}", "title": "Echo"},
                                        sort_keys=True), "{author} - {title}")], "Echo - Echo")
        # Two editions of one book share a template name. Both land on the
        # player, neither replacing nor merging into the other, and each is
        # recorded as the book it is.
        pulls = {c["name"]: c["expect"] for c in n["pull"]}
        stone = "J.K. Rowling - Philosopher's Stone"
        both = pulls["two editions of one book: neither replaces the other"]
        self.assertEqual({k: v["itemId"] for k, v in both["index"].items()},
                         {f"AUDIOBOOKS/{stone}.m4a": "hp_dale",
                          f"AUDIOBOOKS/{stone} (Full Cast).m4a": "hp_cast"})
        self.assertEqual(both["report"]["copied"], 2)
        parts = pulls["two editions, the second a folder of parts"]["index"]
        self.assertNotIn(f"AUDIOBOOKS/{stone}", parts)     # not merged into a folder
        self.assertEqual(parts[f"AUDIOBOOKS/{stone} (Full Cast)"]["kind"], "dir")
        self.assertEqual(parts[f"AUDIOBOOKS/{stone}.m4a"]["itemId"], "hp_dale")
        three = pulls["two editions with no narrator to tell them apart"]["index"]
        self.assertEqual(sorted(three), [f"AUDIOBOOKS/{stone} (2).m4a",
                                         f"AUDIOBOOKS/{stone} (3).m4a", f"AUDIOBOOKS/{stone}.m4a"])
        # A record made before records held their folder is kept as it was.
        before = pulls["the other edition was copied before"]["index"]
        self.assertEqual({k: v["itemId"] for k, v in before.items()},
                         {f"{stone}.m4a": "hp_dale", f"AUDIOBOOKS/{stone} (Full Cast).m4a": "hp_cast"})
        stale = pulls["a record of a book since deleted holds nothing"]["index"]
        self.assertEqual({k: v["itemId"] for k, v in stale.items()},
                         {f"AUDIOBOOKS/{stone}.m4a": "hp_cast"})
        # The index is keyed by books folder and name: a copy to a second
        # folder, or a removal from it, leaves the first folder's record of
        # the same name, and a look reads only its own folder's.
        second = pulls["into a second books folder: the first folder's record is kept"]["index"]
        self.assertEqual({k: v["itemId"] for k, v in second.items()},
                         {"AUDIOBOOKS/Brian Jacques - Redwall.m4a": "bk_r",
                          "Kids/Brian Jacques - Redwall.m4a": "bk_r"})
        removed = next(c for c in self.fresh["naming.json"]["remove"]
                       if c["name"] == "another folder's record of the same name is kept")
        self.assertEqual(sorted(removed["expect"]["index"]),
                         ["Kids/A - One.m4a", "Old/A - One.m4a"])
        cases = {c["name"]: c["expect"] for c in self.fresh["device.json"]["cases"]}
        for folder, want in (("two books folders each keep their record of one name", "li_a"),
                             ("the second books folder looked at reads its own record", "li_b")):
            self.assertEqual([(e["name"], e["itemId"]) for e in cases[folder]["scan"]],
                             [("Same.m4a", want)])
        self.assertEqual(sorted(cases["two books folders each keep their record of one name"]["index"]),
                         ["../Same.m4a", "AUDIOBOOKS/Same.m4a", "Kids/Gone.m4a", "Kids/Same.m4a"])
        self.assertEqual(
            [e["itemId"] for e in cases["a record keyed with its folder wins over one keyed by name alone"]["scan"]],
            ["li_new"])
        free = {(c["item"].get("narrator"), json.dumps(c["taken"], sort_keys=True)): c["out"]
                for c in n["freeName"]}
        self.assertEqual(free[("日本語", '{"A - B": "1"}')], "A - B (日本語)")
        self.assertEqual(free[("Full Cast", '{"a - b": "1"}')], "A - B (Full Cast)")
        # Paths sort part by part, not as strings: "Disc 1/01" before "Disc 1.m4a".
        mixed = self.fresh["device.json"]["cases"][0]["expect"]["scan"]
        parts = next(e for e in mixed if e["name"] == "Hobbit parts")["paths"]
        self.assertLess(parts.index("AUDIOBOOKS/Hobbit parts/Disc 1/01.m4a"),
                        parts.index("AUDIOBOOKS/Hobbit parts/Disc 1.m4a"))
        # ID3 encoding 0 is Latin-1, not the windows-1252 a browser means by it.
        files = {f["name"]: f["out"] for f in self.fresh["tags.json"]["files"]}
        self.assertEqual(files["latin1.mp3"]["author"], "\x80\x93\x9f\xe9\xff")
        # str.strip() keeps a BOM and drops \x1c, unlike String.trim().
        self.assertEqual(files["whitespace.m4a"]["title"], "﻿Title")


if __name__ == "__main__":
    unittest.main()
