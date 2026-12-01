import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from robert_agent.adapters.git.review_revision import clean_head, git
from robert_agent.foundation.commands import ControlDeadlineExceeded, ScopedDeadlineExceeded, limit_command_deadline


class CleanHeadTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        git(self.repo, "init", "-b", "main")
        (self.repo / "source.py").write_text("value = 1\n")
        git(self.repo, "add", "source.py")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
        self.head = git(self.repo, "rev-parse", "HEAD")

    def test_clean_head_supports_attached_and_detached_checkouts(self):
        self.assertEqual(clean_head(self.repo, "main"), self.head)
        git(self.repo, "checkout", "--detach", self.head)
        self.assertEqual(clean_head(self.repo), self.head)
        with self.assertRaises(subprocess.CalledProcessError):
            clean_head(self.repo, "main")

    def test_branch_check_precedes_rejection_of_dirty_paths(self):
        (self.repo / "local.txt").write_text("working input\n")
        with self.assertRaisesRegex(ValueError, "assigned branch changed"):
            clean_head(self.repo, "other")
        with self.assertRaisesRegex(ValueError, "requires a clean worktree"):
            clean_head(self.repo, "main")


class UpstreamFetchTests(unittest.TestCase):
    def test_fetch_backoff_respects_the_earliest_command_deadline(self):
        for owner_deadline, scoped_deadline, expected in (
            ("1", None, ControlDeadlineExceeded),
            ("10", 1, ScopedDeadlineExceeded),
        ):
            with self.subTest(deadline=expected.__name__):
                elapsed = 0.0

                def transport(command, **kwargs):
                    nonlocal elapsed
                    elapsed += 0.75
                    raise subprocess.CalledProcessError(128, command, stderr="fatal: connection reset")

                def sleep(seconds):
                    nonlocal elapsed
                    elapsed += seconds

                runner = Mock(side_effect=transport)
                with (
                    patch.dict(os.environ, {"_ROBERT_CONTROL_DEADLINE": owner_deadline}),
                    limit_command_deadline(scoped_deadline),
                    patch("time.monotonic", side_effect=lambda: elapsed),
                    patch("time.sleep", side_effect=sleep),
                    self.assertRaises(expected) as error,
                ):
                    git(".", "fetch", "upstream", "main", runner=runner)
                self.assertIs(type(error.exception), expected)
                self.assertLessEqual(elapsed, 1.0)
                runner.assert_called_once()

    def test_fetch_retries_timeout_and_transient_transport_failure(self):
        cmd = ["git", "fetch", "upstream", "main"]
        runner = Mock(
            side_effect=[
                subprocess.TimeoutExpired(cmd, 120),
                subprocess.CalledProcessError(128, cmd, stderr="fatal: Could not resolve host: example.invalid"),
                subprocess.CompletedProcess(cmd, 0, ""),
            ]
        )
        with patch("time.sleep") as sleep:
            self.assertEqual(git(".", "fetch", "upstream", "main", runner=runner), "")
        self.assertEqual([call.kwargs["timeout"] for call in runner.call_args_list], [120, 120, 120])
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

    def test_fetch_does_not_retry_missing_ref_and_preserves_diagnostic(self):
        cmd = ["git", "fetch", "upstream", "missing"]
        error = subprocess.CalledProcessError(128, cmd, stderr="fatal: couldn't find remote ref missing")
        runner = Mock(side_effect=error)
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            git(".", "fetch", "upstream", "missing", runner=runner)
        self.assertIs(caught.exception, error)
        self.assertEqual(runner.call_count, 1)

    def test_fetch_does_not_retry_exhausted_control_deadline(self):
        cmd = ["git", "fetch", "upstream", "main"]
        runner = Mock(side_effect=ControlDeadlineExceeded(cmd, 5))
        with self.assertRaises(ControlDeadlineExceeded):
            git(".", "fetch", "upstream", "main", runner=runner)
        self.assertEqual(runner.call_count, 1)

    def test_local_git_keeps_its_existing_timeout(self):
        runner = Mock(side_effect=subprocess.TimeoutExpired(["git", "status"], 60))
        with self.assertRaises(subprocess.TimeoutExpired):
            git(".", "status", runner=runner)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(runner.call_args.kwargs["timeout"], 60)
