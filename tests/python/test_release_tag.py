"""The guard on a dispatched tag, run as release.yml has it.

A `workflow_dispatch` builds the commit it was dispatched on, so a tag that
already exists must be that commit. The step is lifted out of release.yml and
run in a real checkout with a local repository as `origin`.

The cases come from cschanhniem's review of pull request #29.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import workflow_steps as W  # noqa: E402

JOB = "package"
STEP = "An existing tag is the commit being built"
TAG = "v1.2.3"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=str(cwd), check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(W.CAN_RUN, "needs bash")
class TagGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        origin = self.tmp / "origin.git"
        git(self.tmp, "init", "-q", "--bare", str(origin))
        self.work = self.tmp / "work"
        git(self.tmp, "init", "-q", str(self.work))
        git(self.work, "remote", "add", "origin", str(origin))
        git(self.work, "commit", "-q", "--allow-empty", "-m", "a")
        self.a = git(self.work, "rev-parse", "HEAD")
        git(self.work, "commit", "-q", "--allow-empty", "-m", "b")
        self.b = git(self.work, "rev-parse", "HEAD")
        git(self.work, "push", "-q", "origin", "HEAD:refs/heads/main")
        (self.work / "tools").mkdir()
        shutil.copy(ROOT / "tools" / "release_version.py", self.work / "tools")

    def tag_on_origin(self, commit, *flags):
        git(self.work, "tag", *flags, TAG, commit)
        git(self.work, "push", "-q", "origin", f"refs/tags/{TAG}")
        git(self.work, "tag", "-d", TAG)   # a runner does not have it yet

    def guard(self, tag, sha):
        # The step calls `python3`; give it this interpreter's directory.
        return W.run_step(JOB, STEP, {"TAG": tag, "GITHUB_SHA": sha}, self.work,
                          path_prepend=[os.path.dirname(sys.executable)],
                          allow=("GITHUB_SHA",))

    def test_tag_at_another_commit_stops(self):
        self.tag_on_origin(self.a)
        ran = self.guard(TAG, self.b)
        self.assertEqual(ran.code, 1, ran.log)
        self.assertIn("Run the workflow from the tag", ran.log)

    def test_tag_at_the_commit_built_passes(self):
        self.tag_on_origin(self.b)
        ran = self.guard(TAG, self.b)
        self.assertEqual(ran.code, 0, ran.log)
        self.assertIn("the commit being built", ran.log)

    def test_annotated_tag_is_compared_by_its_commit(self):
        self.tag_on_origin(self.b, "-a", "-m", "release")
        ran = self.guard(TAG, self.b)
        self.assertEqual(ran.code, 0, ran.log)

    def test_new_tag_passes(self):
        ran = self.guard(TAG, self.b)
        self.assertEqual(ran.code, 0, ran.log)
        self.assertIn("does not exist yet", ran.log)

    def test_failed_lookup_stops(self):
        git(self.work, "remote", "set-url", "origin", str(self.tmp / "missing.git"))
        ran = self.guard(TAG, self.b)
        self.assertEqual(ran.code, 1, ran.log)
        self.assertIn("could not look up", ran.log)

    def test_unclean_input_stops_before_the_lookup(self):
        git(self.work, "remote", "set-url", "origin", str(self.tmp / "missing.git"))
        for tag in ("v1.2.3 ", "v1.2.3\u00a0", "", "-h", "1.2.3"):
            with self.subTest(tag=tag):
                ran = self.guard(tag, self.b)
                self.assertEqual(ran.code, 1, ran.log)
                self.assertIn("the tag input must start with v", ran.log)


if __name__ == "__main__":
    unittest.main()
