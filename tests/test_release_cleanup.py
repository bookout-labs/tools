"""Finished wakes release real managed worktrees and report scratch cleanup failures."""

import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from uuid import UUID

from foreman.cli import main
from foreman.runner import issue_thread, saved_run
from foreman.workspace import LiveWorkspace
from publication_fixture import REPO, PublicationFixture
from test_runner import FakeGitHub, checker_reply, worker_reply


@unittest.skipIf(
    os.geteuid() == 0, "Scratch permissions must be enforced for the test user."
)
class ReleaseCleanupTest(PublicationFixture):
    def setUp(self):
        super().setUp()
        self.doctor_passed()
        self.github = FakeGitHub(["Ready"])
        self.state_home = self.checkpoint.parent / "test-state"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FOREMAN_APP_ID": "1",
                    "XDG_STATE_HOME": str(self.state_home),
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"url.{self.remote}.insteadOf",
                    "GIT_CONFIG_VALUE_0": f"https://github.com/{REPO}",
                },
            )
        )
        self.enterContext(patch("foreman.cli.LiveForge", return_value=self.github))
        self.enterContext(
            patch(
                "foreman.cli.credentials.environment",
                return_value={**os.environ, "GH_TOKEN": "synthetic"},
            )
        )
        self.enterContext(patch("foreman.workspace.validate_remote", return_value=[]))
        # Keep the synthetic checkout path readable in Foreman's redacted log.
        self.enterContext(patch("foreman.workspace.uuid4", return_value=UUID(int=0)))

    def command(self, command, issue, *replies):
        answers = iter(replies)
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = main(
                [command, "--repo", REPO, "--issue", str(issue)],
                checkpoint=self.checkpoint,
                worker_runner=lambda args, cwd, env: worker_reply(
                    args, checker_reply(args) or next(answers)
                ),
            )
        return code, out.getvalue(), err.getvalue()

    def saved_result(self, issue):
        saved = saved_run(self.checkpoint, issue_thread(REPO, issue))
        self.assertIsNotNone(saved)
        return saved.result

    def start_waiting(self, issue):
        code, out, err = self.command(
            "start",
            issue,
            {"triage": "question"},
            {"research": None, "human_question": "Did you mean the item list?"},
        )
        self.assertEqual(code, 3, out + err)
        self.assertEqual(
            self.github.load_issue(REPO, issue)["labels"], ["Needs answer"]
        )
        root = self.saved_result(issue)["run"].workspace
        workspace = LiveWorkspace.for_run(self.state_home, REPO, issue, saved=root)
        self.assertTrue(workspace.root.is_dir())
        self.assertTrue(workspace.scratch.is_dir())
        return workspace

    def wake_with_denied_scratch_removal(self, workspace, issue, *replies):
        # The worktree's parent stays writable. Only the separate scratch parent denies removal.
        parent = self.checkpoint.parent / "read-only-parent"
        scratch = parent / "run-scratch"
        parent.mkdir()
        workspace.scratch.rename(scratch)
        self.addCleanup(parent.chmod, 0o700)
        parent.chmod(0o555)
        with self.assertRaises(PermissionError) as denied:
            scratch.rmdir()

        with patch.object(
            LiveWorkspace,
            "for_run",
            return_value=LiveWorkspace(
                workspace.root,
                REPO,
                clone=workspace.clone,
                clones=workspace.clones,
                related=workspace.related,
                scratch=scratch,
            ),
        ):
            code, out, err = self.command("wake", issue, *replies)

        self.assertFalse(workspace.root.exists(), out + err)
        self.assertTrue(scratch.is_dir(), out + err)
        return code, out, err, denied.exception

    def assert_cleanup_logged(self, stderr, denied):
        cleanup = next(
            (
                line
                for line in stderr.splitlines()
                if line.startswith("checkout kept: ")
            ),
            "",
        )
        self.assertIn(denied.strerror, cleanup, stderr)
        self.assertIn("run-scratch", cleanup, stderr)

    def test_stop_releases_worktree_and_nested_read_only_scratch(self):
        workspace = self.start_waiting(8)
        outer = workspace.scratch / "attempt"
        inner = outer / "skills"
        inner.mkdir(parents=True)
        capture = inner / "capture.txt"
        capture.write_text("Partial check output\n")
        capture.chmod(0o444)
        outer.chmod(0o555)
        inner.chmod(0o555)

        self.github.ruling("foreman stop")
        _, out, err = self.command("wake", 8)

        self.assertFalse(workspace.root.exists(), out + err)
        self.assertFalse(workspace.scratch.exists(), out + err)
        self.assertIn(f"released {workspace.root}", err.splitlines())

    def test_stop_reports_and_mirrors_cancellation_when_scratch_removal_is_denied(self):
        workspace = self.start_waiting(8)
        previous_status = self.github.status[REPO, 8]
        self.github.ruling("foreman stop")

        code, out, err, denied = self.wake_with_denied_scratch_removal(workspace, 8)

        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.saved_result(8)["stop"], "cancelled")
        self.assert_cleanup_logged(err, denied)
        self.assertIn("done cancelled", out)
        self.assertEqual(self.github.load_issue(REPO, 8)["labels"], ["Done"])
        status = self.github.status[REPO, 8]
        self.assertTrue(
            status.startswith("The run was cancelled.\n\nRun report\n"), status
        )
        self.assertIn("Issue: #8", status)
        self.assertNotEqual(
            status.partition("\nRun report\n")[2],
            previous_status.partition("\nRun report\n")[2],
        )

    def test_answer_wake_returns_success_when_scratch_removal_is_denied(self):
        reply = "Yes, the item list."
        answer = {"research": "The item list is sorted."}
        removable = self.start_waiting(8)
        self.github.answer(self.github.status[REPO, 8], reply)
        normal_code, out, err = self.command("wake", 8, answer)
        self.assertEqual(normal_code, 0, out + err)
        self.assertEqual(self.saved_result(8)["stop"], "answered")
        self.assertFalse(removable.scratch.exists(), out + err)

        denied_workspace = self.start_waiting(9)
        self.github.answer(self.github.status[REPO, 9], reply)
        denied_code, out, err, denied = self.wake_with_denied_scratch_removal(
            denied_workspace, 9, answer
        )

        result = self.saved_result(9)
        self.assertEqual(
            (result["stop"], result["human_answers"]), ("answered", [reply])
        )
        self.assertEqual(denied_code, normal_code, out + err)
        self.assert_cleanup_logged(err, denied)
