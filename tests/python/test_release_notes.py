"""Hand-written notes for one release, put at the top of its generated notes.

The publish step is lifted out of release.yml and run with a stub `gh` that
keeps the notes file it is given.
"""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import workflow_steps as W  # noqa: E402

NOTES_DIR = ROOT / "docs" / "release-notes"


@unittest.skipUnless(W.CAN_RUN, "needs bash")
class ReleaseNotes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="absh-notes-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "release").mkdir()
        (self.tmp / "extension").mkdir()
        shutil.copy(ROOT / "extension" / "abs-versions.json", self.tmp / "extension")
        self.notes = self.tmp / "notes.md"
        self.stub = self.tmp / "bin"
        self.stub.mkdir()
        gh = self.stub / "gh"
        gh.write_text(f'''#!/usr/bin/env bash
[ "$1 $2" = "release view" ] && exit 1
while [ $# -gt 0 ]; do
  if [ "$1" = "--notes-file" ]; then cp "$2" "{self.notes}"; fi
  shift
done
exit 0
''')
        gh.chmod(0o755)

    def publish(self, tag):
        ran = W.run_step("github-release", "Publish the release",
                         {"GH_TOKEN": "x", "TAG": tag, "PRERELEASE": "true",
                          "SEMVER": tag[1:]},
                         self.tmp, path_prepend=[self.stub])
        self.assertEqual(ran.code, 0, ran.log)
        return self.notes.read_text(encoding="utf-8")

    def write(self, name, text):
        d = self.tmp / "docs" / "release-notes"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text, encoding="utf-8")

    def test_the_tags_notes_come_first(self):
        self.write("v9.9.9-beta.1.md", "## What's new\n\n- a thing\n")
        text = self.publish("v9.9.9-beta.1")
        self.assertTrue(text.startswith("## What's new\n\n- a thing\n\nWorks with"), text[:200])
        self.assertIn("## Which file do I need?", text)

    def test_no_file_means_only_the_generated_notes(self):
        self.write("v9.9.9-beta.1.md", "## What's new\n")
        text = self.publish("v9.9.9-beta.2")
        self.assertTrue(text.startswith("Works with"), text[:200])
        self.assertNotIn("What's new", text)

    def test_a_tag_with_a_slash_names_no_file(self):
        self.write("x.md", "## not this one\n")
        # With v1/ there, docs/release-notes/v1/../x.md would resolve: only
        # the guard keeps it out.
        (self.tmp / "docs" / "release-notes" / "v1").mkdir()
        text = self.publish("v1/../x")
        self.assertNotIn("not this one", text)

    def test_every_notes_file_names_a_release_tag(self):
        """A misnamed file would be silently left out of its release."""
        sys.path.insert(0, str(ROOT / "tools"))
        import release_version
        for f in NOTES_DIR.glob("*"):
            self.assertEqual(f.suffix, ".md", f.name)
            release_version.parse_tag(f.stem)   # raises on a name that is not a tag
            # An emptied file publishes nothing and nothing else notices.
            self.assertTrue(f.read_text(encoding="utf-8").strip(), f"{f.name} is empty")


if __name__ == "__main__":
    unittest.main()
