from base64 import b64decode
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from pydantic import ValidationError

from foreman.graphs import load_graph
from foreman.graphs.janitor import JanitorCommand, LiveJanitorForge
from foreman.graphs.runtime import Invocation
from foreman.github import ForgeError
from foreman.scanners import (
    ScanStepResult,
    ScannerFinding,
    ScannerName,
    ScannerResult,
    ScannerStatus,
)
from foreman.worker import run_worker_command

SCANNERS = (
    ScannerName.knip,
    ScannerName.osv_scanner,
    ScannerName.semgrep,
    ScannerName.gitleaks,
)
SECRET = "ghp_123456789012345678901234567890123456"
KNIP = ScannerFinding(
    ScannerName.knip, "devDependencies", "warning", "package.json", 5, "unused-helper"
)
OSV = ScannerFinding(
    ScannerName.osv_scanner, "CVE-2026-10000", "high", "uv.lock", None, SECRET
)
SEMGREP = ScannerFinding(
    ScannerName.semgrep, "unsafe-rule", "warning", "src/main.ts", 4, SECRET
)
LEAK = ScannerFinding(
    ScannerName.gitleaks, "api-key", "high", f"src/{SECRET}.ts", 18, SECRET
)


def report(*findings, scanners=SCANNERS):
    results = []
    for scanner in scanners:
        matches = tuple(finding for finding in findings if finding.scanner == scanner)
        status = ScannerStatus.findings if matches else ScannerStatus.passed
        results.append(ScannerResult(scanner, "1.0.0", "1.0.0", status, matches))
    return ScanStepResult(tuple(results))


class RecordingForge:
    def __init__(self):
        self.calls = []
        self.error = None

    def publish(self, repo, base, head, branch, files):
        self.calls.append((repo, base, head, branch, files.copy()))
        if self.error:
            raise self.error
        return 17


class JanitorTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.checkout = self.root / "source"
        self.checkout.mkdir()
        self.state = self.root / "state"
        self.enterContext(patch.dict("os.environ", {"XDG_STATE_HOME": str(self.state)}))
        self.forge = RecordingForge()
        self.scan = self.enterContext(
            patch("foreman.graphs.janitor.run_scanners", return_value=report())
        )
        self.commands = []
        self.check_exit = 0
        self.check_mutates = False
        self.npm_exit = 0
        self.npm_rewrites_kept_dep = False
        self.npm_verify_exit = 0
        self.git("init", "--quiet", "-b", "main")
        self.manifest = {
            "name": "sample",
            "version": "1.0.0",
            "devDependencies": {"unused-helper": "1.0.0", "kept-helper": "3.0.0"},
        }
        self.lock = {
            "name": "sample",
            "version": "1.0.0",
            "lockfileVersion": 3,
            "requires": True,
            "packages": {
                "": self.manifest,
                "node_modules/unused-helper": {"version": "1.0.0", "dev": True},
                "node_modules/kept-helper": {"version": "3.0.0", "dev": True},
            },
        }
        self.write_json(self.checkout / "package.json", self.manifest)
        self.write_json(self.checkout / "package-lock.json", self.lock)
        self.git("add", "--all")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--quiet",
            "-m",
            "Initial",
        )
        self.head = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.checkout,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    @staticmethod
    def write_json(path, data):
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def runner(self, args, cwd, env):
        self.commands.append((args, cwd))
        if args[0] == "git":
            return run_worker_command(args, cwd, env)
        if args[:2] == ["npm", "uninstall"]:
            self.assertNotEqual(cwd, self.checkout)
            self.assertIn("--offline", args)
            self.assertIn("--ignore-scripts", args)
            self.assertEqual(args[args.index("--") + 1 :], ["unused-helper"])
            manifest, lock = cwd / "package.json", cwd / "package-lock.json"
            updated = json.loads(manifest.read_text())
            updated["devDependencies"].pop("unused-helper")
            locked = json.loads(lock.read_text())
            locked["packages"][""] = updated
            locked["packages"].pop("node_modules/unused-helper")
            if self.npm_rewrites_kept_dep:
                locked["packages"]["node_modules/kept-helper"]["version"] = "4.0.0"
            self.write_json(manifest, updated)
            self.write_json(lock, locked)
            return subprocess.CompletedProcess(args, self.npm_exit, SECRET, SECRET)
        if args[:2] == ["npm", "ci"]:
            self.assertIn("--dry-run", args)
            return subprocess.CompletedProcess(
                args, self.npm_verify_exit, SECRET, SECRET
            )
        if args == ["repo-check"]:
            self.assertNotEqual(cwd, self.checkout)
            self.assertNotIn(
                "unused-helper",
                json.loads((cwd / "package.json").read_text())["devDependencies"],
            )
            if self.check_mutates:
                (cwd / "package.json").write_text('{"changed": true}\n')
            return subprocess.CompletedProcess(args, self.check_exit, SECRET, SECRET)
        self.fail("unexpected command")

    def invoke(self, *, dry_run=False, publish=False, **request):
        invocation = Invocation(
            graph="janitor",
            repo="example/project",
            worker_runner=self.runner,
            dry_run=dry_run,
            publish=publish,
        )
        return JanitorCommand(self.forge).run(
            {"checkout": str(self.checkout), **request}, invocation
        )

    def assert_unmodified(self):
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.head)

    def test_load_and_dry_run_open_no_services(self):
        command = load_graph("janitor")
        self.assertIsInstance(command, JanitorCommand)
        invocation = Invocation(
            graph="janitor",
            repo="example/project",
            worker_runner=self.runner,
            dry_run=True,
        )
        result = command.run({"checkout": "/missing"}, invocation)
        self.assertEqual(result.status, "ok")
        self.assertEqual(self.commands, [])
        self.scan.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_rejects_invalid_json_inputs_before_opening_services(self):
        for request in (
            {"checkout": ""},
            {"checkout": 5},
            {"checkout": "\0"},
            {"base_branch": "main..head"},
            {"base_branch": "feature/hidden.lock"},
            {"max_cleanup_lines": True},
            {"max_cleanup_lines": 401},
            {"max_cleanup_files": "2"},
            {"max_cleanup_files": 0},
            {"scanners": []},
            {"scanners": ["squawk"]},
            {"scanners": ["knip", "knip"]},
            {"check_command": "npm test"},
            {"check_command": []},
            {"check_command": [""]},
            {"check_command": ["echo", "\0"]},
            {"surprise": 3},
        ):
            with self.subTest(request=request), self.assertRaises(ValidationError):
                self.invoke(**request)
        self.assertEqual(self.commands, [])
        self.scan.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_clean_scan_completes_without_edits(self):
        result = self.invoke(publish=True)
        self.scan.assert_called_once_with(self.checkout, SCANNERS)
        self.assertEqual(result.status, "no_change")
        self.assertEqual(
            [row["scanner"] for row in result.evidence["scanners"]],
            [name.value for name in SCANNERS],
        )
        self.assertEqual(result.evidence["findings"], [])
        self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])
        self.assertTrue(
            (
                self.state
                / "foreman"
                / "shared"
                / "janitor"
                / result.run_id
                / "checkpoint.sqlite3"
            ).is_file()
        )

    def test_scanner_subset_is_forwarded(self):
        subset = (ScannerName.gitleaks, ScannerName.knip)
        self.scan.return_value = report(scanners=subset)
        self.assertEqual(
            self.invoke(scanners=[name.value for name in subset]).status, "no_change"
        )
        self.scan.assert_called_once_with(self.checkout, subset)

    def test_scanner_errors_stop_even_with_safe_findings(self):
        for status in (
            ScannerStatus.missing,
            ScannerStatus.version_mismatch,
            ScannerStatus.failed,
        ):
            with self.subTest(status=status):
                failing = ScannerResult(
                    ScannerName.gitleaks, "1.0.0", None, status, detail=SECRET
                )
                self.scan.return_value = ScanStepResult(
                    (*report(KNIP, scanners=SCANNERS[:-1]).results, failing), SECRET
                )
                result = self.invoke(publish=True)
                self.assertEqual(result.status, "stopped")
                self.assertIn(f"gitleaks returned {status.value}", result.detail)
                self.assertNotIn(SECRET, result.model_dump_json())
        self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])
        self.assertFalse(any(args[0] == "npm" for args, _ in self.commands))

    def test_findings_requiring_human_review_are_scrubbed_and_never_edited(self):
        unsupported = ScannerFinding(
            ScannerName.knip, "exports", "warning", "src/module.ts", 3, "public_export"
        )
        self.scan.return_value = report(LEAK, OSV, SEMGREP, unsupported)
        result = self.invoke(publish=True)
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.reason, "human_review")
        self.assertEqual(len(result.evidence["findings"]), 4)
        self.assertTrue(
            all(
                row["disposition"] == "human_review"
                for row in result.evidence["findings"]
            )
        )
        self.assertNotIn(SECRET, result.model_dump_json())
        checkpoint = (
            self.state
            / "foreman"
            / "shared"
            / "janitor"
            / result.run_id
            / "checkpoint.sqlite3"
        )
        self.assertNotIn(SECRET.encode(), checkpoint.read_bytes())
        self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])

    def test_secret_in_manifest_blocks_cleanup_of_same_file(self):
        leak = ScannerFinding(
            ScannerName.gitleaks, "api-key", "high", "./package.json", 3, SECRET
        )
        self.scan.return_value = report(KNIP, leak)
        self.assertEqual(self.invoke(publish=True).reason, "human_review")
        self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])

    def test_cleanup_cannot_publish_recognized_credentials_with_gitleaks_omitted(self):
        self.manifest["token"] = SECRET
        self.write_json(self.checkout / "package.json", self.manifest)
        self.write_json(self.checkout / "package-lock.json", self.lock)
        self.git("add", "--all")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--quiet",
            "-m",
            "Seed token",
        )
        self.head = self.git("rev-parse", "HEAD").strip()
        self.scan.return_value = report(KNIP, scanners=(ScannerName.knip,))
        result = self.invoke(publish=True, scanners=["knip"])
        self.assertEqual(result.reason, "cleanup_rejected")
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])

    def test_different_checkout_root_or_dirty_checkout_stops_before_scanning(self):
        (self.checkout / "nested").mkdir()
        self.assertEqual(
            self.invoke(checkout=str(self.checkout / "nested")).status, "stopped"
        )
        (self.checkout / "untracked.txt").write_text("preserve me")
        self.assertEqual(self.invoke(publish=True).reason, "checkout_unavailable")
        self.scan.assert_not_called()
        self.assertEqual((self.checkout / "untracked.txt").read_text(), "preserve me")
        self.assertEqual(self.forge.calls, [])

    def test_default_mode_leaves_verified_unstaged_changes(self):
        self.scan.return_value = report(KNIP)
        result = self.invoke(check_command=["repo-check"])
        self.assertEqual(result.status, "ok", result.detail)
        self.assertEqual(result.evidence["changed_files"], 2)
        self.assertGreater(result.evidence["changed_lines"], 0)
        self.assertEqual(
            self.git("status", "--porcelain").splitlines(),
            [" M package-lock.json", " M package.json"],
        )
        self.assertEqual(
            json.loads((self.checkout / "package.json").read_text())["devDependencies"],
            {"kept-helper": "3.0.0"},
        )
        self.assertEqual(self.forge.calls, [])

    def test_publish_bundles_only_verified_cleanup_and_reports_manual_findings(self):
        self.scan.return_value = report(KNIP, OSV, SEMGREP, LEAK)
        result = self.invoke(
            publish=True, base_branch="release/next", check_command=["repo-check"]
        )
        self.assertEqual(result.status, "ok", result.detail)
        self.assertEqual(result.evidence["pr"], 17)
        self.assertEqual(len(self.forge.calls), 1)
        repo, base, head, branch, files = self.forge.calls[0]
        self.assertEqual(
            (repo, base, head), ("example/project", "release/next", self.head)
        )
        self.assertTrue(branch.startswith("foreman/janitor-"))
        self.assertEqual(files.keys(), {"package.json", "package-lock.json"})
        self.assertEqual(
            json.loads(files["package.json"])["devDependencies"],
            {"kept-helper": "3.0.0"},
        )
        self.assertNotIn(
            "node_modules/unused-helper",
            json.loads(files["package-lock.json"])["packages"],
        )
        self.assertEqual(
            [row["disposition"] for row in result.evidence["findings"]],
            ["cleanup_candidate", "human_review", "human_review", "human_review"],
        )
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assert_unmodified()

    def test_caps_and_verification_failures_leave_source_intact(self):
        self.scan.return_value = report(KNIP)
        for attr, value, request in (
            ("check_exit", 1, {"check_command": ["repo-check"]}),
            ("check_mutates", True, {"check_command": ["repo-check"]}),
            ("npm_exit", 1, {}),
            ("npm_rewrites_kept_dep", True, {}),
            ("npm_verify_exit", 1, {}),
            ("check_exit", 0, {"max_cleanup_files": 1}),
            ("check_exit", 0, {"max_cleanup_lines": 1}),
        ):
            with (
                self.subTest(attr=attr, request=request),
                patch.object(self, attr, value),
            ):
                result = self.invoke(publish=True, **request)
                self.assertEqual(result.status, "blocked")
                self.assertEqual(result.reason, "cleanup_rejected")
                self.assertNotIn(SECRET, result.model_dump_json())
                self.assert_unmodified()
        self.assertEqual(self.forge.calls, [])

    def test_failed_publication_preserves_verification_evidence(self):
        self.scan.return_value = report(KNIP)
        self.forge.error = ForgeError(f"GitHub returned {SECRET}")
        result = self.invoke(publish=True)
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.reason, "publication_failed")
        self.assertEqual(result.evidence["changed_files"], 2)
        self.assertNotIn("pr", result.evidence)
        self.assertNotIn(SECRET, result.model_dump_json())
        self.assert_unmodified()


class LiveJanitorForgeTests(unittest.TestCase):
    def test_publishes_one_commit_and_one_pr_against_the_named_base(self):
        forge = LiveJanitorForge()
        repo, base, head, branch = (
            "example/project",
            "release/next",
            "1" * 40,
            "foreman/janitor-test",
        )
        files = {
            "package.json": '{"name":"sample"}\n',
            "package-lock.json": '{"lockfileVersion":3}\n',
        }
        with (
            patch.object(
                forge,
                "_send",
                side_effect=[
                    httpx.Response(200, json={"object": {"sha": head}}),
                    httpx.Response(201),
                    httpx.Response(
                        200,
                        json={
                            "data": {
                                "createCommitOnBranch": {"commit": {"oid": "2" * 40}}
                            }
                        },
                    ),
                    httpx.Response(201),
                ],
            ) as send,
            patch.object(
                forge, "pull_request_for", return_value=SimpleNamespace(number=19)
            ),
        ):
            self.assertEqual(forge.publish(repo, base, head, branch, files), 19)
        self.assertEqual(
            [call.args for call in send.call_args_list],
            [
                (repo, "GET", f"repos/{repo}/git/ref/heads/{base}"),
                (repo, "POST", f"repos/{repo}/git/refs"),
                (repo, "POST", "graphql"),
                (repo, "POST", f"repos/{repo}/pulls"),
            ],
        )
        ref, commit, pull = [call.kwargs["payload"] for call in send.call_args_list[1:]]
        self.assertEqual(ref, {"ref": f"refs/heads/{branch}", "sha": head})
        mutation = commit["variables"]["input"]
        self.assertEqual(mutation["expectedHeadOid"], head)
        self.assertEqual(
            mutation["branch"], {"repositoryNameWithOwner": repo, "refName": branch}
        )
        self.assertEqual(
            {
                row["path"]: b64decode(row["contents"]).decode()
                for row in mutation["fileChanges"]["additions"]
            },
            files,
        )
        self.assertEqual((pull["head"], pull["base"]), (branch, base))

    def test_ref_mismatch_stops_before_any_write(self):
        forge = LiveJanitorForge()
        with patch.object(
            forge,
            "_send",
            return_value=httpx.Response(200, json={"object": {"sha": "2" * 40}}),
        ) as send:
            with self.assertRaises(ForgeError):
                forge.publish(
                    "example/project", "main", "1" * 40, "foreman/janitor-test", {}
                )
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[1], "GET")


if __name__ == "__main__":
    unittest.main()
