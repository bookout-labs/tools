from collections.abc import Mapping
from contextlib import chdir, redirect_stdout
from dataclasses import replace
from difflib import unified_diff
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from pydantic import HttpUrl, JsonValue, ValidationError

from foreman.cli import main
from foreman.graphs import load_graph
from foreman.graphs.dep_upgrade import (
    DepUpgradeCommand,
    ReviewAnswer,
    Upgrade,
    UpgradeJob,
    parse_outdated,
    publish_pr,
)
from foreman.graphs.runtime import Invocation, SharedResult
from foreman.redaction import redact
from foreman.workspace import LiveWorkspace, push_command


REPO = "example/engine"
URL = "https://example.com/major-release.md"
PR = "https://github.com/example/engine/pull/17"
NPM = ["npm", "outdated", "--json"]
UV = ["uv", "pip", "list", "--outdated", "--format=json"]
NPM_SYNC = ["npm", "install"]
UV_SYNC = ["uv", "sync"]
CHECK = ["check-repo"]


class OutdatedParsingTest(unittest.TestCase):
    def test_npm_latest_versions_and_workspace_rows(self) -> None:
        data = {
            "@scope/widget": [
                {"current": "2.1.0", "wanted": "2.2.0", "latest": "3.0.0-rc.1"},
                {"current": "3.0.0", "latest": "3.1.0"},
            ],
            "widget-plugin": {"current": "0.2.1", "latest": "0.2.3"},
            "ahead-of-latest": {
                "current": "4.0.0",
                "wanted": "4.0.0",
                "latest": "3.0.0",
            },
            "missing": {"wanted": "1.0.0", "latest": "2.0.0"},
            "linked": {"current": "1.0.0", "latest": "linked"},
        }
        self.assertEqual(
            parse_outdated("npm", json.dumps(data)),
            [
                {
                    "package": "@scope/widget",
                    "current": "2.1.0",
                    "latest": "3.0.0-rc.1",
                    "kind": "major",
                },
                {
                    "package": "@scope/widget",
                    "current": "3.0.0",
                    "latest": "3.1.0",
                    "kind": "minor",
                },
                {
                    "package": "widget-plugin",
                    "current": "0.2.1",
                    "latest": "0.2.3",
                    "kind": "patch",
                },
            ],
        )

    def test_uv_pep440_versions(self) -> None:
        data = [
            {
                "name": "widget",
                "version": "9.5",
                "latest_version": "10.0rc1",
                "latest_filetype": "wheel",
            },
            {"name": "plug", "version": "1.9.9.post1", "latest_version": "1.10.0"},
            {"name": "plug-core", "version": "0.8.2", "latest_version": "0.8.3"},
        ]
        self.assertEqual(
            parse_outdated("uv", json.dumps(data)),
            [
                {
                    "package": "widget",
                    "current": "9.5",
                    "latest": "10.0rc1",
                    "kind": "major",
                },
                {
                    "package": "plug",
                    "current": "1.9.9.post1",
                    "latest": "1.10.0",
                    "kind": "minor",
                },
                {
                    "package": "plug-core",
                    "current": "0.8.2",
                    "latest": "0.8.3",
                    "kind": "patch",
                },
            ],
        )


class DepUpgradeTest(unittest.TestCase):
    def setUp(self) -> None:
        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = home / "checkout"
        self.root.mkdir()
        self.state_home = home / "state"
        self.enterContext(chdir(self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_STATE_HOME": str(self.state_home),
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
            )
        )
        self.manifests = {
            "package.json": (
                '{"dependencies":{"widget":"1.0.0"}}\n',
                '{"dependencies":{"widget":"2.0.0"}}\n',
            ),
            "pyproject.toml": (
                '[project]\ndependencies = ["widget==1.0.0"]\n',
                '[project]\ndependencies = ["widget==2.0.0"]\n',
            ),
        }
        for name, (old, _) in self.manifests.items():
            Path(name).write_text(old)
        Path("app.txt").write_text("old_call()\n")
        self.git("init", "-q")
        self.git("remote", "add", "origin", f"https://github.com/{REPO}.git")
        self.git("add", ".")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        self.git("commit", "-qm", "base")
        self.data = '{"a-minor":{"current":"1.0.0","latest":"1.1.0"}, "widget":{"current":"1.0.0","latest":"2.0.0"}}'
        self.sync_exit = 0
        self.check_exit = 0
        self.review_accepts = True
        self.calls: list[str] = []
        self.command = DepUpgradeCommand(
            self.changelog, self.propose, self.review, self.publish
        )

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, text=True, capture_output=True, check=True
        ).stdout

    def run_command(
        self, argv: list[str], cwd: Path, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.assertEqual(cwd, self.root)
        if argv == NPM or argv == UV:
            self.calls.append(argv[0])
            if argv == UV:
                self.assertEqual(env.get("VIRTUAL_ENV"), str(self.root / ".venv"))
            return subprocess.CompletedProcess(
                argv, int(argv == NPM and self.data != "{}"), self.data, ""
            )
        if argv == NPM_SYNC or argv == UV_SYNC:
            self.calls.append("sync")
            manifest, lock = (
                ("package.json", "package-lock.json")
                if argv == NPM_SYNC
                else ("pyproject.toml", "uv.lock")
            )
            self.assertEqual(Path(manifest).read_text(), self.manifests[manifest][1])
            self.assertEqual(Path("app.txt").read_text(), "new_call()\n")
            if self.sync_exit == 0:
                Path(lock).write_text("widget 2.0.0\n")
            return subprocess.CompletedProcess(argv, self.sync_exit, "", "")
        if argv == CHECK:
            self.calls.append("check")
            self.assertEqual(Path("app.txt").read_text(), "new_call()\n")
            if Path("uv.lock").exists():
                self.assertEqual(env.get("VIRTUAL_ENV"), str(self.root / ".venv"))
                self.assertEqual(
                    env.get("PATH", "").split(os.pathsep)[0],
                    str(self.root / ".venv" / "bin"),
                )
            return subprocess.CompletedProcess(argv, self.check_exit, "", "")
        self.assertEqual(argv[:2], ["git", "diff"])
        return subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=True)

    def changelog(self, url: HttpUrl) -> str:
        self.calls.append("changelog")
        self.assertEqual(str(url), URL)
        return "widget 2.0 replaces old_call with new_call."

    def propose(self, job: UpgradeJob, upgrade: Upgrade, notes: str) -> tuple[str, str]:
        self.calls.append("patch")
        self.assertEqual((upgrade["package"], upgrade["kind"]), ("widget", "major"))
        self.assertIn("new_call", notes)
        manifest = "package.json" if job.request.manager == "npm" else "pyproject.toml"
        diff = "".join(
            line
            for file, (old, new) in (
                (manifest, self.manifests[manifest]),
                ("app.txt", ("old_call()\n", "new_call()\n")),
            )
            for line in unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                f"a/{file}",
                f"b/{file}",
            )
        )
        return diff, "test-builder"

    def review(
        self, job: UpgradeJob, upgrade: Upgrade, diff: str, builder: str
    ) -> ReviewAnswer:
        self.calls.append("review")
        self.assertEqual(upgrade["latest"], "2.0.0")
        self.assertEqual(builder, "test-builder")
        self.assertIn("+new_call()", diff)
        self.assertIn("2.0.0", diff)
        self.assertIn("+widget 2.0.0", diff)
        return ReviewAnswer(
            accepted=self.review_accepts, reason="Call site migration is incomplete."
        )

    def publish(self, job: UpgradeJob, upgrade: Upgrade, base: str, tree: str) -> str:
        self.calls.append("publish")
        self.assertTrue(job.invocation.publish)
        self.assertEqual(self.git("show", f"{tree}:app.txt"), "new_call()\n")
        self.assertEqual(
            self.git("show", f"{tree}:package-lock.json"), "widget 2.0.0\n"
        )
        self.assertEqual(self.git("show", f"{base}:app.txt"), "old_call()\n")
        return PR

    def raw(self, manager: str = "npm") -> dict[str, JsonValue]:
        return {"manager": manager, "changelog_url": URL, "check": list(CHECK)}

    def run_graph(self, *, manager: str = "npm", publish: bool = False) -> SharedResult:
        invocation = Invocation(
            graph="dep-upgrade",
            repo=REPO,
            worker_runner=self.run_command,
            publish=publish,
        )
        result = self.command.run(self.raw(manager), invocation)
        self.assertTrue(
            (
                self.state_home
                / "foreman"
                / "shared"
                / "dep-upgrade"
                / result.run_id
                / "checkpoint.sqlite3"
            ).is_file()
        )
        return result

    def test_no_change_for_empty_or_nonmajor_results(self) -> None:
        for data in ("{}", '{"widget":{"current":"1.0.0","latest":"1.1.0"}}'):
            with self.subTest(data=data):
                self.data = data
                self.calls.clear()
                result = self.run_graph(publish=True)
                self.assertEqual(result.status, "no_change")
                self.assertEqual(self.calls, ["npm"])
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_npm_failure_is_not_an_empty_result(self) -> None:
        self.data = '{"error":{"code":"E401","summary":"Registry credentials expired"}}'
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("stopped", "discover_outdated")
        )
        self.assertEqual(self.calls, ["npm"])

    def test_uv_prepares_major_upgrade_without_publishing_by_default(self) -> None:
        self.data = json.dumps(
            [
                {"name": "a-transitive", "version": "1.0.0", "latest_version": "2.0.0"},
                {"name": "widget", "version": "1.0.0", "latest_version": "2.0.0"},
            ]
        )
        result = self.run_graph(manager="uv")
        self.assertEqual((result.status, result.reason), ("ok", "dry_run"))
        self.assertEqual(
            self.calls, ["uv", "changelog", "patch", "sync", "check", "review"]
        )
        self.assertEqual(
            Path("pyproject.toml").read_text(), self.manifests["pyproject.toml"][1]
        )
        self.assertNotIn("pr_url", result.evidence)

    def test_failed_sync_blocks_check_review_and_publish(self) -> None:
        self.sync_exit = 9
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("blocked", "verification_failed")
        )
        self.assertIn("9", result.detail or "")
        self.assertEqual(self.calls, ["npm", "changelog", "patch", "sync"])

    def test_failed_check_blocks_review_and_publish(self) -> None:
        self.check_exit = 12
        result = self.run_graph(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("blocked", "verification_failed")
        )
        self.assertEqual(result.evidence["check_exit_code"], 12)
        self.assertEqual(self.calls, ["npm", "changelog", "patch", "sync", "check"])

    def test_blocking_review_prevents_publish(self) -> None:
        self.review_accepts = False
        result = self.run_graph(publish=True)
        self.assertEqual((result.status, result.reason), ("blocked", "review_blocked"))
        self.assertEqual(
            self.calls, ["npm", "changelog", "patch", "sync", "check", "review"]
        )

    def test_publish_opens_one_pr_after_passing_check_and_review(self) -> None:
        result = self.run_graph(publish=True)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.evidence["pr_url"], PR)
        self.assertEqual(
            self.calls,
            ["npm", "changelog", "patch", "sync", "check", "review", "publish"],
        )

    def test_default_publisher_opens_pr_for_checked_commit(self) -> None:
        self.command = replace(self.command, publish=publish_pr)
        base = self.git("rev-parse", "HEAD").strip()
        run_id = UUID("3061603a-d9b8-449b-81de-a1b40e828446")
        with (
            patch("foreman.graphs.runtime.uuid4", return_value=run_id),
            patch.object(LiveWorkspace, "base_head", return_value=base),
            patch.object(LiveWorkspace, "push") as push,
            patch("foreman.graphs.dep_upgrade.LiveForge") as forge_type,
        ):
            forge = forge_type.return_value
            forge.default_branch.return_value = "main"
            pull = forge.pull_request_for.return_value
            pull.state, pull.baseRefName, pull.number, pull.isCrossRepository = (
                "OPEN",
                "main",
                17,
                False,
            )

            def confirm_head(branch: str, repo: str, *, head: str) -> None:
                self.assertEqual(repo, REPO)
                self.assertEqual(redact(branch), branch)
                self.assertEqual(
                    push_command("origin", branch, head=head),
                    [
                        "git",
                        "push",
                        "--no-follow-tags",
                        "origin",
                        f"{head}:refs/heads/{branch}",
                    ],
                )
                self.assertEqual(
                    self.git("check-ref-format", "--branch", branch).strip(), branch
                )
                self.assertEqual(self.git("show", f"{head}:app.txt"), "new_call()\n")
                self.assertEqual(self.git("show", f"{head}^:app.txt"), "old_call()\n")
                pull.headRefOid = head

            push.side_effect = confirm_head
            result = self.run_graph(publish=True)
        self.assertEqual(result.evidence["pr_url"], PR)
        args = forge.open_pull_request.call_args.args
        self.assertEqual(
            args[:4],
            (
                REPO,
                "foreman/dep-upgrade-3061603a-d9b8449b-81dea1b4-0e828446",
                "main",
                "Upgrade widget to 2.0.0",
            ),
        )
        push.assert_called_once()
        forge.open_pull_request.assert_called_once()

    def test_registry_cli_dry_run_only_validates(self) -> None:
        registered = load_graph("dep-upgrade")
        assert registered is not None
        invocation = Invocation(
            graph="dep-upgrade", repo=REPO, worker_runner=self.run_command, dry_run=True
        )
        with self.assertRaises(ValidationError):
            registered.run({**self.raw(), "check": []}, invocation)
        input_file = self.root.parent / "request.json"
        input_file.write_text(json.dumps(self.raw()))
        with redirect_stdout(StringIO()) as output:
            code = main(
                [
                    "run",
                    "dep-upgrade",
                    "--repo",
                    REPO,
                    "--input",
                    str(input_file),
                    "--dry-run",
                ],
                worker_runner=self.run_command,
            )
        self.assertEqual(
            (code, output.getvalue()), (0, f"dry run dep-upgrade {REPO}\n")
        )
        self.assertEqual(self.calls, [])
        self.assertFalse(self.state_home.exists())
