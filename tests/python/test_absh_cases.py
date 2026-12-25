"""What absh does with tests/python/absh_cases.py's cases.

Every case is run through absh itself; these assert the outcomes that matter,
and that a pull comes out the same whatever the disk folds. They were the
parity vectors that held Chrome's folder mode to the helper, until that mode
went: the checks that only held the two alike went with it.
"""
import importlib.util
import json
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("absh_cases", HERE / "absh_cases.py")
CASES = importlib.util.module_from_spec(spec)
spec.loader.exec_module(CASES)


class TestAbshCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fresh = CASES.generate()
        cls.fresh = {k: CASES.plain(v) for k, v in fresh.items()}

    def test_outputs_match_the_committed_files(self):
        """The committed files are the expected outputs of the tag readers,
        naming, keys and device classification; nothing else states them.
        Each section is compared first so a failure names what changed, then
        the bytes, which is what --write would change."""
        hint = "absh's output changed - if meant, run: python3 tests/python/absh_cases.py --write"
        for name, blob in CASES.expected().items():
            path = CASES.OUT / name
            with self.subTest(file=name):
                self.assertTrue(path.exists(), f"{name} is missing: {hint}")
                want = path.read_bytes()
                got, have = json.loads(blob), json.loads(want)
                for section in sorted(set(got) | set(have)):
                    self.assertEqual(got.get(section), have.get(section),
                                     f"{name} [{section}]: {hint}")
                self.assertEqual(blob, want, f"{name}: {hint}")

    def test_regenerating_gives_the_same_bytes(self):
        """Two runs agree, so a file differs only when absh does: no temporary
        path, set order or platform line ending gets into the output."""
        self.assertEqual(CASES.expected(), CASES.expected())

    def pulls_alike_on(self, blind):
        """Each pull, run on a disk that folds names (tests/python/foldfs.py),
        comes out as it does on this one. On Linux, which tells both apart,
        that catches a lookup by name that only works on one kind of disk."""
        for case in CASES.pull_cases():
            want = CASES.plain(CASES.run_pull(case))
            with self.subTest(case=case["name"]), blind():
                self.assertEqual(CASES.plain(CASES.run_pull(case)), want)

    def test_pulls_come_out_the_same_where_a_name_opens_in_either_form(self):
        """APFS opens "й" composed by its decomposed name and back; a pull
        that looked a name up instead of reading the listing once came out
        differently on the macOS runner."""
        from foldfs import normalization_blind
        self.pulls_alike_on(normalization_blind)

    def test_pulls_come_out_the_same_where_a_name_opens_in_any_case(self):
        """FAT and exFAT player cards, and a Mac's own disks, also open
        "Old A" on a file listed "old a"."""
        from foldfs import case_blind
        self.pulls_alike_on(case_blind)

    def test_every_rule_has_cases(self):
        """An empty section would pass and prove nothing."""
        n = self.fresh["naming"]
        for k, v in n.items():
            self.assertTrue(v, f"naming has no {k} cases")
        self.assertGreaterEqual(len(self.fresh["device"]["cases"]), 5)
        self.assertGreaterEqual(len(self.fresh["tags"]["files"]), 20)

    def test_the_rules_easiest_to_get_wrong(self):
        """Each pinned by at least one case rather than left to chance."""
        n = self.fresh["naming"]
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
        two = next(c for c in self.fresh["device"]["cases"]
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
        removed = next(c for c in self.fresh["naming"]["remove"]
                       if c["name"] == "another folder's record of the same name is kept")
        self.assertEqual(sorted(removed["expect"]["index"]),
                         ["Kids/A - One.m4a", "Old/A - One.m4a"])
        cases = {c["name"]: c["expect"] for c in self.fresh["device"]["cases"]}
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
        mixed = self.fresh["device"]["cases"][0]["expect"]["scan"]
        parts = next(e for e in mixed if e["name"] == "Hobbit parts")["paths"]
        self.assertLess(parts.index("AUDIOBOOKS/Hobbit parts/Disc 1/01.m4a"),
                        parts.index("AUDIOBOOKS/Hobbit parts/Disc 1.m4a"))
        # ID3 encoding 0 is Latin-1, not the windows-1252 a browser means by it.
        files = {f["name"]: f["out"] for f in self.fresh["tags"]["files"]}
        self.assertEqual(files["latin1.mp3"]["author"], "\x80\x93\x9f\xe9\xff")
        # str.strip() keeps a BOM and drops \x1c, unlike String.trim().
        self.assertEqual(files["whitespace.m4a"]["title"], "﻿Title")


if __name__ == "__main__":
    unittest.main()
