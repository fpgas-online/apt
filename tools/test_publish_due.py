"""Tests for tools/publish_due.py.

Run with:  uv run --python 3.12 python -m unittest tools.test_publish_due
"""

import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import publish_due  # noqa: E402

POOLS = {"old": "pool-1", "new": "pool-2", "docs": "pool-2"}  # commit: its pool/


def run(commit, conclusion):
    """A publish run as gh prints it; conclusion "" is one still running."""
    return {"status": "completed" if conclusion else "in_progress", "conclusion": conclusion, "headSha": commit,
            "url": f"https://example.test/{commit}-{conclusion or 'running'}"}


class Due(unittest.TestCase):
    def check(self, expected, word, *runs):
        """runs: the one that started last comes first."""
        runs = [dict(r, startedAt=f"2026-11-27T{20 - i}:00:00Z") for i, r in enumerate(runs)]
        for listed in (runs, runs[::-1]):  # whatever order gh lists them in
            answer, reason = publish_due.due(listed, "pool-2", POOLS.__getitem__)
            self.assertEqual(answer, expected, reason)
            self.assertIn(word, reason)

    def test_everything_is_published(self):
        self.check(False, "new-success", run("new", "success"), run("old", "success"))

    def test_a_commit_that_left_the_pool_alone_needs_no_publish(self):
        self.check(False, "docs-success", run("docs", "success"))

    def test_new_packages(self):
        self.check(True, "old-success", run("old", "success"))

    def test_the_publish_of_the_newest_packages_failed(self):
        """27 November 2026."""
        for conclusion in ("failure", "cancelled", "timed_out"):
            with self.subTest(conclusion):
                self.check(True, "old-success", run("new", conclusion), run("old", "success"))

    def test_a_later_failure_takes_nothing_back(self):
        self.check(False, "new-success", run("new", "failure"), run("new", "success"))

    def test_a_publish_that_is_still_running_is_not_started_twice(self):
        self.check(False, "new-running", run("new", ""), run("old", "success"))

    def test_a_running_publish_of_older_packages_is_not_enough(self):
        self.check(True, "old-success", run("old", ""), run("old", "success"))

    def test_an_old_publish_started_again_by_hand(self):
        self.check(True, "old-success", run("old", "success"), run("new", "success"))

    def test_nothing_ever_succeeded(self):
        self.check(True, "none of the last 1", run("new", "failure"))
        self.check(True, "none of the last 0")


class Main(unittest.TestCase):
    """main() with stand-ins for git and for what gh printed on 12 December 2026, cut to one run."""

    RUNS = ('[{"conclusion":"success","headSha":"0c061cc","startedAt":"2026-12-12T05:54:28Z","status":"completed",'
            '"url":"https://example.test/48938703487"}]')
    TREE = '{"sha":"0c061cc","tree":[{"path":"README.md","sha":"aaa"},{"path":"pool","sha":"bbb","type":"tree"}]}'

    def main(self, pool_now, gh_errors=0):
        errors = iter([True] * gh_errors)

        def output(*command):
            if command[0] == "git":
                return pool_now + "\n"
            if next(errors, False):
                raise subprocess.CalledProcessError(1, command)
            return self.RUNS if command[1] == "run" else self.TREE

        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp, "output")
            with (unittest.mock.patch.dict(os.environ, GITHUB_REPOSITORY="fpgas-online/apt", GITHUB_OUTPUT=str(path)),
                  unittest.mock.patch.object(publish_due, "output", output),
                  unittest.mock.patch.object(publish_due.time, "sleep") as sleep,
                  contextlib.redirect_stdout(io.StringIO())):
                publish_due.main()
            return path.read_text(), sleep.call_count

    def test_the_workflow_gets_the_answer(self):
        self.assertEqual(self.main("bbb"), ("due=false\n", 0))
        self.assertEqual(self.main("ccc"), ("due=true\n", 0))

    def test_gh_is_asked_again_after_an_error(self):
        self.assertEqual(self.main("ccc", gh_errors=4), ("due=true\n", 4))

    def test_a_gh_that_keeps_failing_fails_the_run(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.main("ccc", gh_errors=5)


if __name__ == "__main__":
    unittest.main()
