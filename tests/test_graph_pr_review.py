from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import httpx
from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import ValidationError

from foreman.adapters import Outcome
from foreman.cli import main
from foreman.config import DEFAULT_PATH, load_config
from foreman.github import ForgeError, PullRequest, ReviewMoved
from foreman.graphs import load_graph
from foreman.graphs.pr_review import command
from foreman.graphs.runtime import Invocation, SharedResult
from foreman.scanners import (
    ScannerFinding,
    ScannerName,
    ScannerResult,
    ScannerStatus,
    ScanStepResult,
)


REPO = "other-owner/other-repo"
SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
CODEX = "gpt-6.2-sol-high"
CLAUDE = "claude-opus-5-5-high"


def finding(
    path="Reading a repository with an empty index skips the update.",
    *,
    cost="wrong merge",
):
    return {
        "kind": "correctness",
        "summary": "The update can be skipped.",
        "location": {"side": "head", "path": "note.txt", "line": 2},
        "weight": {"path": path, "likelihood": "some runs", "cost": cost},
        "impact": "The old value stays in place.",
        "evidence": f"The empty-index branch returns early. Example credential {SECRET}",
    }


def response(*findings):
    return {
        "findings": list(findings),
        "merge_risk": {
            "level": "medium",
            "rationale": "Existing data may be affected.",
        },
    }


class PrReviewTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.state_home = root / "state"
        self.enterContext(
            patch.dict("os.environ", {"XDG_STATE_HOME": str(self.state_home)})
        )
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        self.git("init", "--quiet", "--template=")
        self.commit("before\n")
        self.base = self.git("rev-parse", "HEAD")
        self.commit(f"after\ncredential={SECRET}\n")
        self.head = self.git("rev-parse", "HEAD")
        self.target = PullRequest(
            number=7,
            state="OPEN",
            headRefName="topic",
            headRefOid=self.head,
            baseRefName="main",
            baseRefOid=self.base,
            autoMergeRequest=None,
            isCrossRepository=True,
        )
        self.raw = {
            "pr": 7,
            "head_sha": self.head,
            "base_sha": self.base,
            "checkout": str(self.checkout),
            "author_model": CODEX,
        }
        self.forge = Mock(spec=type(command.forge))
        self.forge.pull.return_value = self.target
        self.forge.post_review.return_value = {
            "id": 25,
            "state": "COMMENTED",
            "commit_id": self.head,
        }
        self.scanner = Mock(
            return_value=ScanStepResult(
                (
                    ScannerResult(
                        ScannerName.gitleaks,
                        "8.30.1",
                        "8.30.1",
                        ScannerStatus.findings,
                        (
                            ScannerFinding(
                                ScannerName.gitleaks,
                                "token",
                                "high",
                                "note.txt",
                                2,
                                f"Found token {SECRET}",
                            ),
                        ),
                    ),
                )
            )
        )
        self.reviewer = Mock(
            return_value=Outcome(
                "ran", response(finding(), finding(None), finding(cost="wasted spend"))
            )
        )
        self.config = Mock(
            return_value=load_config(
                model_orders=dict.fromkeys(
                    load_config(DEFAULT_PATH).nodes,
                    (CODEX, CLAUDE),
                )
            )
        )
        self.command = replace(
            command,
            forge=self.forge,
            scanner=self.scanner,
            reviewer=self.reviewer,
            config=self.config,
        )
        self.worker_runner = Mock(
            side_effect=AssertionError("Unexpected real review worker")
        )

    def git(self, *args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Offline test",
                "-c",
                "user.email=offline@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=self.checkout,
            text=True,
        ).strip()

    def commit(self, text):
        (self.checkout / "note.txt").write_text(text, encoding="utf-8")
        self.git("add", "note.txt")
        self.git("commit", "--quiet", "-m", "fixture")

    def invocation(self, **flags):
        return Invocation(
            graph="pr-review", repo=REPO, worker_runner=self.worker_runner, **flags
        )

    def run_graph(self, **flags):
        return self.command.run(self.raw, self.invocation(**flags))

    def test_registry_loads_and_cli_validates_only_during_dry_run(self):
        self.assertIs(load_graph("pr-review"), command)
        path = self.checkout.parent / "input.json"
        path.write_text(
            json.dumps(self.raw | {"checkout": "/nonexistent/checkout"}),
            encoding="utf-8",
        )
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(
                ["run", "pr-review", "--repo", REPO, "--input", str(path), "--dry-run"]
            )
        self.assertEqual(
            (code, out.getvalue().strip(), err.getvalue()),
            (0, f"dry run pr-review {REPO}", ""),
        )
        self.assertFalse(self.state_home.exists())

    def test_strict_input_rejects_invalid_or_ambiguous_requests_before_io(self):
        for changes in (
            {"pr": "7"},
            {"pr": True},
            {"pr": 0},
            {"head_sha": "short"},
            {"base_sha": "g" * 40},
            {"checkout": ""},
            {"checkout": "root\0dir"},
            {"author_model": "unrecognized-model"},
            {"author_family": "gpt"},
            {"author_model": None, "author_family": "gpt-6.2"},
            {"scanners": "gitleaks"},
            {"scanners": ["gitleaks", "gitleaks"]},
            {"scanners": [True]},
            {"scanners": ["osv-scanner"]},
            {"scanners": []},
            {"publish": True},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.command.run(self.raw | changes, self.invocation())
        self.assertEqual(self.run_graph(dry_run=True).status, "ok")
        self.forge.pull.assert_not_called()
        self.forge.post_review.assert_not_called()
        self.scanner.assert_not_called()
        self.reviewer.assert_not_called()
        self.assertFalse(self.state_home.exists())

    def test_review_reports_the_local_diff_scanners_and_weighted_findings_without_posting(
        self,
    ):
        result = self.run_graph()
        evidence = result.evidence
        self.assertEqual(result.status, "ok")
        self.assertEqual(
            (evidence["head_sha"], evidence["base_sha"]), (self.head, self.base)
        )
        self.assertEqual(
            evidence["diff"], {"files_changed": 1, "additions": 2, "deletions": 1}
        )
        self.assertEqual(
            (evidence["reviewer"], evidence["cross_family"]), (CLAUDE, True)
        )
        self.assertEqual(evidence["merge_risk"], response()["merge_risk"])
        self.assertEqual(
            [row["disposition"] for row in evidence["findings"]],
            ["blocking", "note", "note"],
        )
        self.assertEqual(evidence["scanners"][0]["status"], "findings")
        self.assertEqual(evidence["scanners"][0]["findings"][0]["path"], "note.txt")
        self.assertIn(
            "[redacted:GitHub Token]", evidence["scanners"][0]["findings"][0]["message"]
        )
        self.scanner.assert_called_once_with(self.checkout, [ScannerName.gitleaks])
        self.forge.post_review.assert_not_called()
        self.assertNotIn(SECRET, result.model_dump_json())
        prompt = self.reviewer.call_args.args[3]
        self.assertIn("-before\n+after", prompt)
        self.assertIn("[redacted:GitHub Token]", prompt)
        self.assertNotIn(SECRET, prompt)

        db = (
            self.state_home
            / "foreman"
            / "shared"
            / "pr-review"
            / result.run_id
            / "checkpoint.sqlite3"
        )
        with SqliteSaver.from_conn_string(str(db)) as saver:
            stored = saver.get_tuple({"configurable": {"thread_id": result.run_id}})
        snapshot = stored.checkpoint["channel_values"]
        self.assertIn("[redacted:GitHub Token]", snapshot["patch"])
        self.assertNotIn(SECRET, repr(snapshot))
        self.assertEqual(snapshot["attempts"][0]["model"], CLAUDE)

    def test_diff_compares_merge_base_and_head_when_base_branch_has_advanced(self):
        self.git("switch", "--quiet", "--detach", self.base)
        (self.checkout / "base-only.txt").write_text("Base-only change.\n")
        self.git("add", "base-only.txt")
        self.git("commit", "--quiet", "-m", "advance base")
        base = self.git("rev-parse", "HEAD")
        self.git("switch", "--quiet", "--detach", self.head)
        self.raw["base_sha"] = base.upper()
        self.forge.pull.return_value = self.target.model_copy(
            update={"baseRefOid": base}
        )
        result = self.run_graph()
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.evidence["base_sha"], base)
        self.assertEqual(result.evidence["diff"]["files_changed"], 1)
        self.assertNotIn("base-only.txt", self.reviewer.call_args.args[3])

    def test_remote_revision_mismatch_stops_before_scan_or_review(self):
        for key in ("headRefOid", "baseRefOid", "number"):
            with self.subTest(key=key):
                self.forge.pull.return_value = self.target.model_copy(
                    update={key: 8 if key == "number" else "f" * 40}
                )
                self.assertEqual(
                    self.run_graph(publish=True).reason, "revision_mismatch"
                )
        self.scanner.assert_not_called()
        self.reviewer.assert_not_called()
        self.forge.post_review.assert_not_called()

    def test_github_read_error_stops_with_redacted_reason(self):
        self.forge.pull.side_effect = ForgeError(
            f"GitHub did not return a pull request. {SECRET}"
        )
        result = self.run_graph(publish=True)
        self.assertEqual((result.status, result.reason), ("stopped", "pull_unreadable"))
        self.assertNotIn(SECRET, result.model_dump_json())
        self.scanner.assert_not_called()
        self.forge.post_review.assert_not_called()

    def test_wrong_checkout_head_stops_before_scan(self):
        self.git("switch", "--quiet", "--detach", self.base)
        result = self.run_graph()
        self.assertEqual((result.status, result.reason), ("stopped", "head_mismatch"))
        self.scanner.assert_not_called()

    def test_unreadable_diff_stops_before_scan(self):
        self.raw["base_sha"] = "f" * 40
        self.forge.pull.return_value = self.target.model_copy(
            update={"baseRefOid": "f" * 40}
        )
        result = self.run_graph()
        self.assertEqual((result.status, result.reason), ("stopped", "diff_unreadable"))
        self.assertIn("Cannot read the PR diff", result.detail)
        self.scanner.assert_not_called()

    def test_checkout_must_be_clean_and_point_to_the_worktree_root(self):
        subdir = self.checkout / "elsewhere"
        subdir.mkdir()
        self.raw["checkout"] = str(subdir)
        self.assertIn("worktree root", self.run_graph().detail)
        self.raw["checkout"] = str(self.checkout)
        (self.checkout / "note.txt").write_text("Edited outside the PR.\n")
        self.assertIn("clean checkout", self.run_graph().detail)
        self.scanner.assert_not_called()

    def test_selected_scanners_are_required_and_operational_failures_preserve_evidence(
        self,
    ):
        self.raw["scanners"] = ["semgrep", "knip"]
        for status in (
            ScannerStatus.missing,
            ScannerStatus.version_mismatch,
            ScannerStatus.failed,
        ):
            with self.subTest(status=status):
                detail = f"semgrep {status.value} {SECRET}"
                self.scanner.return_value = ScanStepResult(
                    (
                        ScannerResult(
                            ScannerName.semgrep, "1.187.0", None, status, detail=detail
                        ),
                    ),
                    detail if status != ScannerStatus.failed else None,
                )
                result = self.run_graph(publish=True)
                self.assertEqual(
                    (result.status, result.reason), ("stopped", "scanner_unavailable")
                )
                self.assertEqual(result.evidence["scanners"][0]["status"], status.value)
                self.assertIn(f"semgrep {status.value}", result.detail)
                self.assertNotIn(SECRET, result.model_dump_json())
        self.scanner.assert_called_with(
            self.checkout, [ScannerName.semgrep, ScannerName.knip]
        )
        self.reviewer.assert_not_called()
        self.forge.post_review.assert_not_called()

    def test_unspecified_author_uses_configured_review_order(self):
        self.raw.pop("author_model")
        self.reviewer.side_effect = [Outcome("quota"), Outcome("ran", response())]

        result = self.run_graph()

        self.assertEqual(result.status, "ok")
        self.assertEqual(
            [call.args[2].name for call in self.reviewer.call_args_list],
            [CODEX, CLAUDE],
        )
        evidence = SharedResult.model_validate_json(result.model_dump_json()).evidence
        self.assertEqual(evidence["reviewer"], CLAUDE)
        self.assertIsNone(evidence["cross_family"])

    def test_other_family_has_priority_and_unavailable_models_can_fall_back(self):
        self.raw.pop("author_model")
        self.raw["author_family"] = "gpt"
        for unavailable in ("quota", "cli_missing"):
            with self.subTest(unavailable=unavailable):
                self.reviewer.reset_mock()
                self.reviewer.side_effect = [
                    Outcome(unavailable),
                    Outcome("ran", response()),
                ]
                result = self.run_graph()
                self.assertEqual(result.status, "ok")
                self.assertEqual(
                    [call.args[2].name for call in self.reviewer.call_args_list],
                    [CLAUDE, CODEX],
                )
                self.assertEqual(
                    (result.evidence["reviewer"], result.evidence["cross_family"]),
                    (CODEX, False),
                )

    def test_a_single_same_family_model_can_review(self):
        self.config.return_value = load_config(
            model_orders=dict.fromkeys(self.config.return_value.nodes, (CODEX,))
        )
        result = self.run_graph()
        self.assertEqual(result.status, "ok")
        self.assertEqual(
            (result.evidence["reviewer"], result.evidence["cross_family"]),
            (CODEX, False),
        )
        self.reviewer.assert_called_once()

    def test_all_models_unavailable_stops_cleanly(self):
        self.reviewer.return_value = Outcome("cli_missing")
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("stopped", "reviewer_unavailable")
        )
        self.forge.post_review.assert_not_called()

    def test_invalid_output_and_worker_failure_stop_without_publishing(self):
        for outcome, reason in (
            (
                Outcome(
                    "ran",
                    {
                        "findings": [finding(cost="unrecognized")],
                        "merge_risk": response()["merge_risk"],
                    },
                ),
                "invalid_review",
            ),
            (Outcome("ran", {"findings": []}), "invalid_review"),
            (Outcome("failed", detail=SECRET), "review_failed"),
        ):
            with self.subTest(reason=reason):
                self.reviewer.return_value = outcome
                result = self.run_graph(publish=True)
                self.assertEqual((result.status, result.reason), ("stopped", reason))
                self.assertNotIn(SECRET, result.model_dump_json())
        self.forge.post_review.assert_not_called()

    def test_large_context_stops_before_sending_partial_review_input(self):
        self.commit("wide\n" * (25 * 1024))
        head = self.git("rev-parse", "HEAD")
        self.raw["head_sha"] = head
        self.forge.pull.return_value = self.target.model_copy(
            update={"headRefOid": head}
        )
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("stopped", "review_context_too_large")
        )
        self.reviewer.assert_not_called()
        self.forge.post_review.assert_not_called()

    def test_publish_posts_one_redacted_review_bound_to_the_requested_head(self):
        result = self.run_graph(publish=True)
        self.assertEqual((result.status, result.evidence["review_id"]), ("ok", 25))
        self.forge.post_review.assert_called_once()
        repo, pull, body, inline = self.forge.post_review.call_args.args
        self.assertEqual((repo, pull, inline), (REPO, self.target, []))
        self.assertNotIn(SECRET, body)
        self.assertIn("merge_risk", body)
        self.assertEqual(
            self.forge.post_review.call_args.kwargs["marker"], result.run_id
        )

    def test_publish_rechecks_revision_and_retains_report_if_pr_moved(self):
        self.forge.pull.side_effect = [
            self.target,
            self.target.model_copy(update={"headRefOid": "f" * 40}),
        ]
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("stopped", "revision_mismatch")
        )
        self.assertEqual(result.evidence["merge_risk"]["level"], "medium")
        self.forge.post_review.assert_not_called()

    def test_publish_handles_movement_during_write_and_failed_or_wrong_receipt(self):
        for response_or_error, reason in (
            (ReviewMoved("f" * 40), "revision_mismatch"),
            (ForgeError(f"GitHub rejected publication. {SECRET}"), "review_not_posted"),
            (
                {"id": 25, "state": "COMMENTED", "commit_id": "f" * 40},
                "review_not_posted",
            ),
        ):
            with self.subTest(reason=reason):
                self.forge.post_review.side_effect = [response_or_error]
                result = self.run_graph(publish=True)
                self.assertEqual((result.status, result.reason), ("stopped", reason))
                self.assertNotIn("review_id", result.evidence)
                self.assertNotIn(SECRET, result.model_dump_json())

    def test_live_forge_posts_a_commit_bound_comment_for_a_fork(self):
        def github(method, endpoint, *, payload, **kwargs):
            calls.append((method, endpoint, payload))
            target = self.target
            if endpoint.endswith("/pulls/7"):
                data = {
                    "number": 7,
                    "state": "open",
                    "merged": False,
                    "head": {"sha": self.head, "ref": "topic", "repo": {"fork": True}},
                    "base": {"sha": self.base, "ref": "main", "repo": {"fork": False}},
                    "title": "Example",
                }
            elif endpoint == "graphql":
                data = {"data": {"repository": {"pullRequest": target.model_dump()}}}
            elif method == "GET":
                data = []
            else:
                data = {
                    "id": 25,
                    "state": "COMMENTED",
                    "commit_id": self.head,
                    "body": payload["body"],
                }
            return httpx.Response(
                200,
                json=data,
                request=httpx.Request(method, f"https://api.github.com/{endpoint}"),
            )

        calls = []
        self.command = replace(self.command, forge=command.forge)
        with (
            patch("foreman.github.credentials.token", return_value=None),
            patch("foreman.github.request", side_effect=github),
        ):
            result = self.run_graph(publish=True)
        self.assertEqual((result.status, result.evidence.get("review_id")), ("ok", 25))
        posts = [
            (method, path, payload)
            for method, path, payload in calls
            if path.endswith("/reviews") and method == "POST"
        ]
        self.assertEqual(len(posts), 1)
        _, endpoint, payload = posts[0]
        self.assertEqual(
            (endpoint, payload["event"], payload["commit_id"]),
            (f"repos/{REPO}/pulls/7/reviews", "COMMENT", self.head),
        )
        self.assertNotIn(SECRET, payload["body"])

    def test_live_worker_uses_invocation_runner_and_cli_prints_the_structured_result(
        self,
    ):
        def runner(args, cwd, env):
            self.assertEqual(
                (args[0], args[args.index("--model") + 1]),
                ("claude", "claude-opus-5-5"),
            )
            self.assertNotEqual(cwd, self.checkout)
            self.assertIn("+after", args[-1])
            self.assertIn("merge_risk", args[args.index("--json-schema") + 1])
            envelope = {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "structured_output": response(),
                "session_id": "fixture",
                "usage": {"input_tokens": 12, "output_tokens": 18},
                "modelUsage": {"claude-opus-5-5": {}},
            }
            return subprocess.CompletedProcess(args, 0, json.dumps(envelope), "")

        path = self.checkout.parent / "input.json"
        path.write_text(json.dumps(self.raw), encoding="utf-8")
        graph = replace(self.command, reviewer=command.reviewer)
        with (
            patch("foreman.graphs.pr_review.command", graph),
            redirect_stdout(StringIO()) as out,
            redirect_stderr(StringIO()) as err,
        ):
            code = main(
                ["run", "pr-review", "--repo", REPO, "--input", str(path)],
                worker_runner=runner,
            )
        self.assertEqual((code, err.getvalue()), (0, ""))
        result = SharedResult.model_validate_json(out.getvalue())
        self.assertEqual(
            (result.repo, result.status, result.evidence["reviewer"]),
            (REPO, "ok", CLAUDE),
        )
        self.forge.post_review.assert_not_called()
