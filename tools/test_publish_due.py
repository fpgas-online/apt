"""Tests for tools/publish_due.py.

Run with:  uv run --python 3.12 python -m unittest tools.test_publish_due
"""

import pathlib
import sys
import unittest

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
        answer, reason = publish_due.due(list(runs), "pool-2", POOLS.__getitem__)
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

    def test_nothing_ever_succeeded(self):
        self.check(True, "none of the last 1", run("new", "failure"))
        self.check(True, "none of the last 0")


if __name__ == "__main__":
    unittest.main()
