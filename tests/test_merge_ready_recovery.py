import tests  # Install the suite's offline guards before replaying a saved run.

from contextlib import closing, redirect_stdout
import gzip
import io
import json
import os
from pathlib import Path
import shlex
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from foreman.cli import main
from foreman.contract import CONTRACT_PATH
from foreman.delivery import LiveRun
from foreman.github import ForgeError
from foreman.runner import issue_thread, saved_run
from foreman.state import RunState, checkpoint_serializer
from publication_fixture import BRANCH, REPO, contract_text
from skill_fixture import FixtureSkills, score_reply
from test_runner import HEAD, MERGE_COMMIT, FakeGitHub, FakeWorkspace, worker_reply


ISSUE = 8
THREAD = issue_thread(REPO, ISSUE)
FIXTURE = Path(__file__).with_name("fixtures") / "interrupted-merge-wake.sqlite3.gz"


def restore_checkpoint(destination, workspace):
    """Replay a synthetic wake captured on 5c8618fd0dbf57d99cd2724953c37f1e8c516e8e.

    The run was waiting on a required check. The wake's PR read failed like
    a terminated gh pr view, and the process stopped after committing the
    merge stage's pending writes but before the next top-level checkpoint.
    The raw checkpoint still holds review's stop="none".
    """
    destination.write_bytes(gzip.decompress(FIXTURE.read_bytes()))
    serde = checkpoint_serializer()
    with closing(sqlite3.connect(destination)) as db, db:
        # Bind the captured checkout address to this test's temporary checkout.
        # The address also appears in pending writes that repeat the run record.
        rows = db.execute("SELECT rowid, type, checkpoint FROM checkpoints").fetchall()
        for row_id, kind, encoded in rows:
            record = serde.loads_typed((kind, encoded))
            channels = record["channel_values"]
            if isinstance(run := channels.get("run"), RunState):
                channels["run"] = run.model_copy(update={"workspace": str(workspace)})
                encoding, blob = serde.dumps_typed(record)
                db.execute("UPDATE checkpoints SET type = ?, checkpoint = ? WHERE rowid = ?", (encoding, blob, row_id))
        for row_id, kind, encoded in db.execute("SELECT rowid, type, value FROM writes WHERE channel = 'run'").fetchall():
            run = serde.loads_typed((kind, encoded))
            encoding, blob = serde.dumps_typed(run.model_copy(update={"workspace": str(workspace)}))
            db.execute("UPDATE writes SET type = ?, value = ? WHERE rowid = ?", (encoding, blob, row_id))



class MergeReadyRecoveryTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.checkpoint = root / "runs.sqlite3"
        checkout = root / "checkout"
        restore_checkpoint(self.checkpoint, checkout)
        self.before = self.saved()
        self.assertEqual(self.before["stop"], "readiness_unavailable")
        self.assertTrue(self.before["attempts"])

        self.enterContext(patch.dict(os.environ, {
            "FOREMAN_APP_ID": "1",
            "XDG_RUNTIME_DIR": str(root / "runtime"),
            "XDG_STATE_HOME": str(root / "state"),
        }))
        self.enterContext(patch("foreman.cli.credentials.environment", return_value={"GH_TOKEN": "synthetic"}))

        self.production = root / "confirmed-commits"
        command = f"""printf '%s\n' "$1" >> {shlex.quote(str(self.production))}
test "$1" = {MERGE_COMMIT}"""
        self.workspace = FakeWorkspace(checkout)
        self.workspace.base_files[CONTRACT_PATH] = contract_text(production=json.dumps({
            "command": command, "not_deployed_exit": 3, "timeout_seconds": 10,
        }))
        self.skills = FixtureSkills()

        self.github = FakeGitHub()
        self.github.edited[ISSUE] = ["slice", "Doing"]
        self.github.open_pull_request(REPO, BRANCH, "main", "Fixture PR", f"Closes #{ISSUE}")
        opened = self.github.opened[BRANCH]
        self.github.opened[BRANCH] = opened.model_copy(update={"state": "MERGED"})
        observation = self.github.readiness(REPO, ISSUE, BRANCH, HEAD)
        observation.pr = observation.pr.model_copy(update={
            "state": "closed", "merged": True, "merge_commit_sha": MERGE_COMMIT,
        })

        self.reads = Mock()
        self.reads.attach_mock(self.enterContext(patch.object(
            self.github, "pull_request_for", wraps=self.github.pull_request_for)), "pr")
        self.reads.attach_mock(self.enterContext(patch.object(
            self.github, "issue_comment_records", wraps=self.github.issue_comment_records)), "stop")
        self.reads.attach_mock(self.enterContext(patch.object(
            self.github, "readiness", return_value=observation)), "readiness")
        self.arm = self.enterContext(patch.object(
            self.github, "arm_auto_merge", side_effect=AssertionError("Ready sent a new merge-arm request.")))

    def saved(self):
        saved = saved_run(self.checkpoint, THREAD)
        self.assertIsNotNone(saved)
        return saved.result

    def start(self):
        def worker(args, cwd, env):
            # Terminal scorers judge saved work outside the delivery stages.
            reply = score_reply(args)
            if reply is None:
                self.fail(f"Ready dispatched a delivery worker: {args[-1].splitlines()[0]}")
            return worker_reply(args, reply)

        results = []
        with redirect_stdout(io.StringIO()) as stdout:
            code = main(["start", "--repo", REPO, "--issue", str(ISSUE)], checkpoint=self.checkpoint,
                        live_run=LiveRun(self.github, self.workspace, skills=self.skills),
                        report=results.append, worker_runner=worker)
        self.assertEqual(len(results), 1, stdout.getvalue())
        return code, stdout.getvalue(), results[0]

    def assert_same_run(self, result):
        self.assertEqual(result["run"], self.before["run"])
        self.assertEqual(result["work"].branch, self.before["work"].branch)
        self.assertEqual(result["attempts"], self.before["attempts"])

    def assert_merged(self, code, output, result):
        self.assertEqual((code, result["stop"]), (0, "merged"), output)
        self.assertIn("done merged\n", output)
        self.assertEqual(result["merge"].merge_commit_sha, MERGE_COMMIT)
        self.assertEqual(result["merge"].production_check.exit_code, 0)
        self.assertEqual(self.production.read_text().splitlines(), [MERGE_COMMIT])
        self.assert_same_run(result)
        persisted = self.saved()
        self.assertEqual(persisted["stop"], "merged")
        self.assert_same_run(persisted)
        self.arm.assert_not_called()
        self.assertEqual(self.github.pr_closes, [])

    def test_ready_resumes_arm_and_confirms_the_already_merged_head(self):
        self.github.ready_again(ISSUE)
        self.github.ruling("foreman stop")

        code, output, result = self.start()

        self.assert_merged(code, output, result)
        reads = self.reads.mock_calls
        stop_read = reads.index(call.stop(REPO, ISSUE))
        self.assertLess(reads.index(call.pr(REPO, BRANCH)), stop_read, reads)
        self.assertLess(stop_read, reads.index(call.readiness(REPO, ISSUE, BRANCH, HEAD)), reads)

    def test_ready_reports_the_failed_pr_read_and_a_later_ready_recovers(self):
        self.github.ready_again(ISSUE)
        self.reads.pr.side_effect = ForgeError("GitHub did not answer the retried pull request read.")

        code, output, halted = self.start()

        self.assertEqual((code, halted["stop"]), (75, "readiness_unavailable"), output)
        self.assertIn("done readiness_unavailable\n", output)
        self.assertIn("GitHub did not answer the retried pull request read.", halted["halt_detail"])
        self.assertEqual(self.saved()["stop"], "readiness_unavailable")
        self.assert_same_run(halted)
        self.assertEqual(self.reads.mock_calls[0], call.pr(REPO, BRANCH))
        self.assertFalse(self.production.exists())
        self.arm.assert_not_called()

        self.reads.pr.side_effect = None
        self.github.ready_again(ISSUE)

        self.assert_merged(*self.start())
