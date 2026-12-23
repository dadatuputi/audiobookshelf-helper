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
                     "sourceExt", "normKey", "normalizeItem", "cue", "pull", "push", "remove")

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
        self.assertEqual(clean["日本語"], "Untitled")          # nothing ASCII survives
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
                         {f"{stone}.m4a": "hp_dale", f"{stone} (Full Cast).m4a": "hp_cast"})
        self.assertEqual(both["report"]["copied"], 2)
        parts = pulls["two editions, the second a folder of parts"]["index"]
        self.assertNotIn(stone, parts)                     # not merged into a folder
        self.assertEqual(parts[f"{stone} (Full Cast)"]["kind"], "dir")
        self.assertEqual(parts[f"{stone}.m4a"]["itemId"], "hp_dale")
        three = pulls["two editions with no narrator to tell them apart"]["index"]
        self.assertEqual(sorted(three), [f"{stone} (2).m4a", f"{stone} (3).m4a", f"{stone}.m4a"])
        before = pulls["the other edition was copied before"]["index"]
        self.assertEqual({k: v["itemId"] for k, v in before.items()},
                         {f"{stone}.m4a": "hp_dale", f"{stone} (Full Cast).m4a": "hp_cast"})
        stale = pulls["a record of a book since deleted holds nothing"]["index"]
        self.assertEqual({k: v["itemId"] for k, v in stale.items()}, {f"{stone}.m4a": "hp_cast"})
        free = {(c["item"].get("narrator"), json.dumps(c["taken"], sort_keys=True)): c["out"]
                for c in n["freeName"]}
        self.assertEqual(free[("日本語", '{"A - B": "1"}')], "A - B (2)")
        self.assertEqual(free[("Full Cast", '{"a - b": "1"}')], "A - B (Full Cast)")
        # Paths sort part by part, not as strings: "Disc 1/01" before "Disc 1.m4a".
        mixed = self.fresh["device.json"]["cases"][0]["expect"]["scan"]
        parts = next(e for e in mixed if e["name"] == "Hobbit parts")["paths"]
        self.assertLess(parts.index("AUDIOBOOKS/Hobbit parts/Disc 1/01.m4a"),
                        parts.index("AUDIOBOOKS/Hobbit parts/Disc 1.m4a"))
        # ID3 encoding 0 is Latin-1, not the windows-1252 a browser means by it.
        files = {f["name"]: f["out"] for f in self.fresh["tags.json"]["files"]}
        self.assertEqual(files["latin1.mp3"]["author"], "\x80\x93\x9f\xe9\xff")
        # A cue sheet is UTF-8 with a BOM and CRLFs; a port that writes the
        # text another way gives Rockbox a different file.
        cue = {c["name"]: c for c in n["cue"]}
        one = cue["one file, all its chapters"]["out"]["A - Book.cue"]
        self.assertTrue(one.startswith("\ufeffREM made by audiobookshelf-helper\r\n"))
        self.assertIn("INDEX 01 62:05:38", one)
        self.assertIn("INDEX 01 116:40:00", one)
        # Half a frame rounds up, which Python's round() does not do.
        self.assertIn('TITLE "0.03333333333333333"\r\n    INDEX 01 00:00:03',
                      cue["frames round half up"]["out"]["A - Book.cue"])
        # 80 characters are code points: an emoji is one, not two.
        titles = cue["titles: quotes, controls, spaces, 80 code points"]["out"]["A - Book.cue"]
        self.assertIn('TITLE "' + "x" * 79 + "\U0001f600" + '"', titles)
        # A chapter carried across a join starts the next file at 0.
        join = cue["two files, a chapter across the join"]["out"]["002 - 01.cue"]
        self.assertIn('TITLE "Chapter 3: \'2\'"\r\n    INDEX 01 00:00:00', join)
        # str.strip() keeps a BOM and drops \x1c, unlike String.trim().
        self.assertEqual(files["whitespace.m4a"]["title"], "﻿Title")


if __name__ == "__main__":
    unittest.main()
