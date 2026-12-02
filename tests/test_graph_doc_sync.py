from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import wrap
import unittest
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from foreman.adapters import Outcome
from foreman.cli import main
from foreman.github import ForgeError
from foreman.graphs import load_graph
from foreman.graphs.doc_sync import DocSyncCommand, LiveDocSyncForge, Snapshot, command
from foreman.graphs.runtime import Invocation, SharedResult
from foreman.worker import run_worker_command


REPO = "Example/Engine"
SYSTEM = "docs/system.md"
SCREEN = "docs/screens/account/profile.md"
DECISIONS = "docs/decisions.md"
HEAD = "a" * 40
TREE = "b" * 40
PR = 42
FINDING = {"pr": PR, "path": SYSTEM, "detail": "Exports now return a download link."}
DRAFT = {
    "path": SYSTEM,
    "before": "Exports return a file.",
    "after": "Exports return a download link.",
}


class Forge:
    def __init__(self) -> None:
        self.reads: list[tuple[str, int]] = []
        self.writes: list[tuple[str, str, Snapshot, dict[str, str], list[int]]] = []
        self.snapshot: Snapshot = {
            "branch": "main",
            "head": HEAD,
            "pulls": [
                {
                    "number": PR,
                    "title": "Change export delivery",
                    "summary": "Use a signed download link.",
                    "diff": "- return report\n+ return download_link\n",
                }
            ],
            "docs": {
                SYSTEM: "# Architecture\n\nExports return a file.\n",
                SCREEN: "Open Settings to see your profile.\n",
                DECISIONS: "Keep jobs in a single queue.\n",
            },
        }

    def collect(self, repo: str, limit: int) -> Snapshot:
        self.reads.append((repo, limit))
        return self.snapshot

    def publish(
        self,
        repo: str,
        branch: str,
        snapshot: Snapshot,
        files: dict[str, str],
        prs: list[int],
    ) -> int:
        self.writes.append((repo, branch, snapshot, files, prs))
        return 43


class DocSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state_home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict("os.environ", {"XDG_STATE_HOME": str(self.state_home)})
        )
        self.forge = Forge()
        self.answers: list[dict[str, object]] = []
        self.prompts: list[tuple[str, str]] = []
        self.runner = DocSyncCommand(self.forge, self.worker)

    def worker(
        self, invocation: Invocation, directory: Path, prompt: str, schema: str
    ) -> Outcome:
        self.prompts.append((prompt, schema))
        return Outcome("ran", output=self.answers.pop(0))

    def run_graph(
        self, *, publish: bool = False, dry_run: bool = False
    ) -> SharedResult:
        invocation = Invocation(
            graph="doc-sync",
            repo=REPO,
            worker_runner=run_worker_command,
            publish=publish,
            dry_run=dry_run,
        )
        return self.runner.run({"limit": 2}, invocation)

    def test_no_drift_stops_without_drafting_or_publishing(self) -> None:
        self.answers = [{"findings": []}]
        result = self.run_graph(publish=True)
        self.assertEqual(result.status, "no_change")
        self.assertEqual(result.evidence, {"findings": [], "diff": ""})
        self.assertEqual(self.forge.reads, [(REPO, 2)])
        self.assertEqual(self.forge.writes, [])
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("findings", json.loads(self.prompts[0][1])["properties"])
        self.assertTrue(
            (
                self.state_home
                / "foreman"
                / "shared"
                / "doc-sync"
                / result.run_id
                / "checkpoint.sqlite3"
            ).is_file()
        )

    def test_drift_preview_then_publish_one_doc_only_pr(self) -> None:
        findings = [
            FINDING,
            {"pr": PR, "path": SCREEN, "detail": "The profile moved to Account."},
            {"pr": PR, "path": DECISIONS, "detail": "Exports now use their own queue."},
        ]
        edits = [
            DRAFT,
            {"path": SCREEN, "before": "Open Settings", "after": "Open Account"},
            {
                "path": DECISIONS,
                "before": "a single queue",
                "after": "a separate queue for exports",
            },
        ]
        self.answers = [{"findings": findings}, {"edits": edits}] * 2

        preview = self.run_graph()
        self.assertEqual(preview.status, "ok")
        self.assertEqual(self.forge.writes, [])
        self.assertEqual(preview.evidence["findings"], findings)
        diff = preview.evidence["diff"]
        for path in (SYSTEM, SCREEN, DECISIONS):
            self.assertIn(f"+++ b/{path}", diff)
            self.assertIn(path, self.prompts[0][0])
        self.assertIn("-Exports return a file.", diff)
        self.assertIn("+Exports return a download link.", diff)
        self.assertIn("+ return download_link", self.prompts[0][0])

        published = self.run_graph(publish=True)
        self.assertEqual(published.status, "ok")
        self.assertEqual(published.evidence, {**preview.evidence, "pr": 43})
        branch = "foreman/doc-sync-" + "-".join(wrap(published.run_id, 8))
        self.assertEqual(
            self.forge.writes,
            [
                (
                    REPO,
                    branch,
                    self.forge.snapshot,
                    {
                        SYSTEM: "# Architecture\n\nExports return a download link.\n",
                        SCREEN: "Open Account to see your profile.\n",
                        DECISIONS: "Keep jobs in a separate queue for exports.\n",
                    },
                    [PR],
                )
            ],
        )

    def test_rejects_out_of_scope_edits_before_any_write(self) -> None:
        for path in (
            "README.md",
            "docs/other.md",
            "docs/screens",
            "docs/screens-v2/profile.md",
            "docs/screens/../../src/worker.py",
            "/docs/system.md",
            "docs/screens//profile.md",
            "docs/screens/..\\worker.py",
        ):
            with self.subTest(path=path):
                self.answers = [
                    {"findings": [FINDING]},
                    {"edits": [DRAFT, {**DRAFT, "path": path}]},
                ]
                result = self.run_graph(publish=True)
                self.assertEqual(
                    (result.status, result.reason), ("blocked", "invalid_doc_patch")
                )
                self.assertFalse(self.forge.writes)

    def test_rejects_oversized_or_unmatched_edits(self) -> None:
        for edit in (
            {**DRAFT, "after": "A line.\n" * 101},
            {**DRAFT, "before": "This never appeared."},
            {**DRAFT, "after": DRAFT["before"]},
            {**DRAFT, "after": "x" * (16 * 1024)},
        ):
            with self.subTest(edit=tuple(edit)):
                self.answers = [{"findings": [FINDING]}, {"edits": [edit]}]
                self.assertEqual(self.run_graph(publish=True).status, "blocked")
                self.assertFalse(self.forge.writes)

    def test_rejects_finding_with_unobserved_pull_request(self) -> None:
        self.answers = [{"findings": [{**FINDING, "pr": 999}]}]
        self.assertEqual(self.run_graph(publish=True).status, "blocked")
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.forge.writes)

    def test_scrubs_pull_evidence_and_excludes_docs_with_credentials(self) -> None:
        credential = "ghp_" + "q" * 36
        self.forge.snapshot["pulls"][0]["diff"] += credential
        self.forge.snapshot["docs"][SCREEN] += credential
        self.answers = [{"findings": [FINDING]}, {"edits": [DRAFT]}]
        result = self.run_graph()
        self.assertEqual(result.status, "ok")
        for prompt, _ in self.prompts:
            self.assertNotIn(credential, prompt)
            self.assertNotIn(SCREEN, prompt)
            self.assertIn("[redacted:GitHub Token]", prompt)
        db = (
            self.state_home
            / "foreman"
            / "shared"
            / "doc-sync"
            / result.run_id
            / "checkpoint.sqlite3"
        )
        self.assertNotIn(credential.encode(), db.read_bytes())

    def test_registry_and_cli_dry_run_only_validate_input(self) -> None:
        self.assertIs(load_graph("doc-sync"), command)
        with patch.object(
            LiveDocSyncForge,
            "collect",
            side_effect=AssertionError("unexpected forge read"),
        ):
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                code = main(["run", "doc-sync", "--repo", REPO, "--dry-run"])
        self.assertEqual(
            (code, out.getvalue(), err.getvalue()),
            (0, f"dry run doc-sync {REPO}\n", ""),
        )
        invocation = Invocation(
            graph="doc-sync", repo=REPO, worker_runner=run_worker_command, dry_run=True
        )
        for raw in ({"limit": "5"}, {"limit": 11}, {"unknown": True}):
            with self.assertRaises(ValidationError):
                self.runner.run(raw, invocation)
        self.assertEqual(self.forge.reads, [])
        self.assertFalse((self.state_home / "foreman").exists())


class LiveForgeTest(unittest.TestCase):
    def test_collects_merged_pulls_and_pinned_regular_docs(self) -> None:
        forge = LiveDocSyncForge()
        base = {"sha": HEAD, "commit": {"tree": {"sha": TREE}}}
        docs = {
            "tree": [
                {"sha": HEAD, "mode": "100644", "path": SYSTEM},
                {"sha": HEAD, "mode": "120000", "path": SCREEN},
                {"sha": HEAD, "mode": "100644", "path": "src/main.py"},
            ],
            "truncated": False,
        }
        recent = "2026-12-02T12:00:00Z"
        pulls = [
            {
                "number": PR,
                "title": "Export links",
                "body": "Use links",
                "merged_at": recent,
            },
            {"number": 3, "title": "Closed", "body": None, "merged_at": None},
        ]
        routes = [
            {"default_branch": "main"},
            pulls,
            [
                {
                    "filename": "src/export.py",
                    "status": "modified",
                    "patch": "+ return download_link",
                }
            ],
            base,
            docs,
            {
                "encoding": "base64",
                "content": b64encode(b"Exports return a file.\n").decode(),
            },
        ]
        with (
            patch("foreman.graphs.doc_sync.datetime") as clock,
            patch.object(
                forge,
                "_send",
                side_effect=[httpx.Response(200, json=body) for body in routes],
            ) as send,
        ):
            clock.now.return_value = datetime.fromisoformat(recent)
            snapshot = forge.collect(REPO, 2)
        self.assertEqual(
            snapshot,
            {
                "branch": "main",
                "head": HEAD,
                "pulls": [
                    {
                        "number": PR,
                        "title": "Export links",
                        "summary": "Use links",
                        "diff": "modified src/export.py\n+ return download_link",
                    }
                ],
                "docs": {SYSTEM: "Exports return a file.\n"},
            },
        )
        self.assertEqual([call.args[1] for call in send.call_args_list], ["GET"] * 6)
        self.assertEqual(
            send.call_args_list[4].args[2], f"repos/{REPO}/git/trees/{TREE}?recursive=1"
        )
        self.assertEqual(send.call_count, 6)

    def test_publishes_an_atomic_doc_commit_then_opens_the_pr(self) -> None:
        forge = LiveDocSyncForge()
        branch = "foreman/doc-sync-3061603a-d9b8449b-81dea1b4-0e828446"
        files = {SYSTEM: DRAFT["after"]}
        snapshot = Forge().snapshot
        base = {"sha": HEAD, "commit": {"tree": {"sha": TREE}}}
        commit = {"data": {"createCommitOnBranch": {"commit": {"oid": "c" * 40}}}}
        pull = {
            "number": 43,
            "state": "OPEN",
            "headRefName": branch,
            "headRefOid": "c" * 40,
            "baseRefName": "main",
            "baseRefOid": HEAD,
            "autoMergeRequest": None,
            "body": "Updates documentation for #42.",
            "headRepositoryOwner": {"login": "Example"},
        }
        readback = {"data": {"repository": {"pullRequests": {"nodes": [pull]}}}}
        with patch.object(
            forge,
            "_send",
            side_effect=[
                httpx.Response(200, json=base),
                httpx.Response(201),
                httpx.Response(200, json=commit),
                httpx.Response(201),
                httpx.Response(200, json=readback),
            ],
        ) as send:
            self.assertEqual(forge.publish(REPO, branch, snapshot, files, [PR]), 43)
        self.assertEqual(
            send.call_args_list[1].kwargs["payload"],
            {"ref": f"refs/heads/{branch}", "sha": HEAD},
        )
        self.assertEqual(
            send.call_args_list[2].kwargs["payload"]["variables"]["input"],
            {
                "branch": {"repositoryNameWithOwner": REPO, "refName": branch},
                "expectedHeadOid": HEAD,
                "message": {"headline": "Sync documentation with merged pull requests"},
                "fileChanges": {
                    "additions": [
                        {
                            "path": SYSTEM,
                            "contents": b64encode(DRAFT["after"].encode()).decode(),
                        }
                    ]
                },
            },
        )
        self.assertEqual(
            send.call_args_list[3].args, (REPO, "POST", f"repos/{REPO}/pulls")
        )
        self.assertEqual(
            send.call_args_list[3].kwargs["payload"],
            {
                "head": branch,
                "base": "main",
                "title": "Sync documentation with merged pull requests",
                "body": "Updates documentation for #42.",
            },
        )
        self.assertEqual(send.call_count, 5)

    def test_stale_snapshot_prevents_publication(self) -> None:
        forge = LiveDocSyncForge()
        base = {"sha": "c" * 40, "commit": {"tree": {"sha": TREE}}}
        with patch.object(
            forge, "_send", return_value=httpx.Response(200, json=base)
        ) as send:
            with self.assertRaisesRegex(ForgeError, "default branch changed"):
                forge.publish(
                    REPO,
                    "foreman/doc-sync-123",
                    Forge().snapshot,
                    {SYSTEM: "new"},
                    [PR],
                )
        self.assertEqual([call.args[1] for call in send.call_args_list], ["GET"])
