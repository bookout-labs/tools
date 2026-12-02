import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from foreman.cli import main
from foreman.graphs import load_graph
from foreman.graphs.runtime import SharedResult
from foreman.scanners import ScannerName, run_scanners

BRANCH_URL = (
    "postgresql://rehearsal:branch-secret@throwaway.example/test?sslmode=require"
)
PARENT_URL = "postgres://admin:parent-secret@primary.example/production"
NEON_KEY = "test-neon-key"

REHEARSAL_SCRIPT = """
import json
import os
from pathlib import Path
import sys

phase, *args = sys.argv[1:]
url = os.environ.get("DATABASE_URL")
marker = Path(".branch")
checkout = Path.cwd()
config = json.loads(Path("fixture.json").read_text())
name = args[0] if args else marker.read_text()
files = json.loads(os.environ.get("MIGRATION_GUARD_FILES", "[]"))
with Path("audit.jsonl").open("a") as fd:
    fd.write(json.dumps({
        "phase": phase, "branch": name, "cwd": str(checkout),
        "target_ok": url == (None if args else config["url"]), "files": files,
    }) + "\\n")
if phase == "create":
    marker.write_text(name)
    print(config.get("create_output", config["url"]))
else:
    print(config["url"])
    if phase == "delete" and marker.is_file() and phase not in config["failures"]:
        if marker.read_text() != name:
            sys.exit(9)
        marker.unlink()
print(os.environ["NEON_API_KEY"], file=sys.stderr)
sys.exit(config["failures"].get(phase, 0))
"""


class MigrationGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.state = self.root / "state"
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "XDG_STATE_HOME": str(self.state),
                    "DATABASE_URL": PARENT_URL,
                    "NEON_API_KEY": NEON_KEY,
                },
            )
        )
        self.sql = self.checkout / "migrations"
        self.sql.mkdir()
        self.first = self.sql / "001.sql"
        self.first.write_text(
            "ALTER TABLE example ADD COLUMN value text;", encoding="utf-8"
        )
        (self.checkout / "rehearse.py").write_text(REHEARSAL_SCRIPT, encoding="utf-8")
        self.request = {
            "checkout": str(self.checkout),
            "migrations": ["migrations"],
            "commands": {
                phase: [
                    sys.executable,
                    "rehearse.py",
                    phase,
                    *(["{branch}"] if phase in ("create", "delete") else []),
                ]
                for phase in ("create", "apply", "proof", "rollback", "delete")
            },
        }
        self.fixture()
        self.version = "squawk 2.74.0"
        self.scanner_exit = 0
        self.scanner_output = "[]"
        self.scan_commands: list[tuple[str, ...]] = []
        self.scan = self.enterContext(
            patch(
                "foreman.graphs.migration_guard.run_scanners",
                side_effect=self.offline_scan,
            )
        )

    def fixture(self, **overrides: object) -> None:
        (self.checkout / "fixture.json").write_text(
            json.dumps({"url": BRANCH_URL, "failures": {}, **overrides}),
            encoding="utf-8",
        )

    def offline_scan(
        self,
        checkout: Path,
        scanners: tuple[ScannerName, ...],
        *,
        squawk_paths: list[str],
    ):
        self.assertEqual((checkout, scanners), (self.checkout, (ScannerName.squawk,)))
        return run_scanners(
            checkout,
            scanners,
            squawk_paths=squawk_paths,
            lookup_binary=lambda _: "/test-tools/squawk" if self.version else None,
            run_command=self.scanner_command,
        )

    def scanner_command(
        self, argv: tuple[str, ...], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        self.assertEqual(cwd, self.checkout)
        self.assertFalse((cwd / ".branch").exists())
        self.scan_commands.append(argv)
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, self.version, "")
        return subprocess.CompletedProcess(
            argv, self.scanner_exit, self.scanner_output, NEON_KEY
        )

    def run_cli(self, *flags: str) -> tuple[int, str, str]:
        path = self.root / "input.json"
        path.write_text(json.dumps(self.request), encoding="utf-8")
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(
                [
                    "run",
                    "migration-guard",
                    "--repo",
                    "Example/Engine",
                    "--input",
                    str(path),
                    *flags,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def result(self, code: int) -> SharedResult:
        actual, out, err = self.run_cli()
        self.assertEqual((actual, err), (code, ""))
        return SharedResult.model_validate_json(out)

    def audit(self) -> list[dict]:
        path = self.checkout / "audit.jsonl"
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    def assert_redacted(self, result: SharedResult) -> None:
        db = (
            self.state
            / "foreman"
            / "shared"
            / "migration-guard"
            / result.run_id
            / "checkpoint.sqlite3"
        )
        persisted = db.read_bytes()
        for value in (
            BRANCH_URL,
            PARENT_URL,
            "branch-secret",
            "parent-secret",
            NEON_KEY,
            "plain-token-value",
        ):
            self.assertNotIn(value, result.model_dump_json())
            self.assertNotIn(value.encode(), persisted)

    def test_loaded_graph_rehearses_same_files_in_order_and_drops_branch(self) -> None:
        nested = self.sql / "nested"
        nested.mkdir()
        (nested / "002.sql").touch()
        (nested / "readme.md").touch()
        self.request["migrations"] = ["migrations/001.sql", "migrations"]

        self.assertIsNotNone(load_graph("migration-guard"))
        result = self.result(0)

        self.assertEqual(result.status, "ok")
        paths = ["migrations/001.sql", "migrations/nested/002.sql"]
        self.assertEqual(
            self.scan_commands,
            [
                ("/test-tools/squawk", "--version"),
                ("/test-tools/squawk", "check", "--reporter", "json", "--", *paths),
            ],
        )
        self.assertEqual(result.evidence["squawk"]["status"], "passed")
        audit = self.audit()
        self.assertEqual(
            [row["phase"] for row in audit],
            ["create", "apply", "proof", "rollback", "delete"],
        )
        self.assertEqual([row["files"] for row in audit[1:4]], [paths] * 3)
        branch = result.evidence["branch"]
        self.assertTrue(branch.startswith("foreman-migration-"))
        self.assertEqual({row["branch"] for row in audit}, {branch})
        self.assertEqual({row["cwd"] for row in audit}, {str(self.checkout)})
        self.assertTrue(all(row["target_ok"] for row in audit))
        self.assertTrue(
            all(
                step["status"] == "ok" for step in result.evidence["lifecycle"].values()
            )
        )
        self.assertFalse((self.checkout / ".branch").exists())
        self.assert_redacted(result)

    def test_empty_inputs_and_empty_directory_do_not_run_scanner(self) -> None:
        self.first.unlink()
        for paths in ([], ["migrations"]):
            with self.subTest(paths=paths):
                self.request["migrations"] = paths
                result = self.result(0)
                self.assertEqual(result.status, "no_change")
                self.assertIsNone(result.evidence["squawk"])
        self.assertEqual(self.audit(), [])
        self.scan.assert_not_called()

    def test_missing_migration_and_escaping_symlink_stop_before_scanner(self) -> None:
        outside = self.root / "outside.sql"
        outside.touch()
        (self.sql / "escape.sql").symlink_to(outside)
        for path in ("migrations/missing.sql", "migrations", "../outside.sql"):
            with self.subTest(path=path):
                self.request["migrations"] = [path]
                result = self.result(1)
                self.assertEqual(
                    (result.status, result.reason),
                    ("stopped", "invalid_migration_paths"),
                )
        self.assertEqual(self.audit(), [])
        self.scan.assert_not_called()

    def test_squawk_failures_stop_before_branch_creation(self) -> None:
        cases = [
            ("", 0, "[]", "missing"),
            ("squawk 0.0.1", 0, "[]", "version_mismatch"),
            ("squawk 2.74.0", 2, "[]", "failed"),
            ("squawk 2.74.0", 0, "malformed JSON", "failed"),
        ]
        for version, exit_code, output, status in cases:
            with self.subTest(version=version, exit_code=exit_code, output=output):
                self.version, self.scanner_exit, self.scanner_output = (
                    version,
                    exit_code,
                    output,
                )
                result = self.result(1)
                self.assertEqual(
                    (result.status, result.reason), ("stopped", f"squawk_{status}")
                )
                self.assertEqual(result.evidence["squawk"]["status"], status)
                self.assertEqual(
                    result.evidence["lifecycle"]["created"], {"status": "skipped"}
                )
                self.assertTrue(result.detail)
        self.assertEqual(self.audit(), [])

    def test_squawk_findings_block_and_are_redacted_before_checkpointing(self) -> None:
        self.scanner_exit = 1
        self.scanner_output = json.dumps(
            [
                {
                    "rule_name": "require-lock-timeout",
                    "level": "Warning",
                    "file": "migrations/001.sql",
                    "line": 0,
                    "message": f"Set a lock timeout. {BRANCH_URL} {NEON_KEY} token=plain-token-value",
                }
            ]
        )
        result = self.result(3)

        self.assertEqual((result.status, result.reason), ("blocked", "squawk_findings"))
        (finding,) = result.evidence["squawk"]["findings"]
        self.assertEqual(
            (finding["rule_id"], finding["line"]), ("require-lock-timeout", 1)
        )
        self.assertTrue(finding["message"].startswith("Set a lock timeout."))
        self.assertIn("[redacted", finding["message"])
        self.assertEqual(self.audit(), [])
        self.assert_redacted(result)

    def test_create_error_cleans_up_and_never_uses_parent_connection(self) -> None:
        for overrides in (
            {"failures": {"create": 7}},
            {"create_output": f"unexpected: {PARENT_URL}"},
        ):
            with self.subTest(overrides=overrides):
                self.fixture(**overrides)
                (self.checkout / "audit.jsonl").write_text("")
                result = self.result(1)
                self.assertEqual(
                    (result.status, result.reason), ("stopped", "branch_created_failed")
                )
                self.assertEqual(
                    [row["phase"] for row in self.audit()], ["create", "delete"]
                )
                self.assertFalse((self.checkout / ".branch").exists())
                self.assert_redacted(result)

    def test_failed_apply_proof_and_rollback_always_delete_the_branch(self) -> None:
        cases = [
            ("apply", "applied", 1, "stopped", ["create", "apply", "delete"]),
            (
                "proof",
                "proved",
                3,
                "blocked",
                ["create", "apply", "proof", "rollback", "delete"],
            ),
            (
                "rollback",
                "rolled_back",
                1,
                "stopped",
                ["create", "apply", "proof", "rollback", "delete"],
            ),
        ]
        for phase, field, code, status, expected_phases in cases:
            with self.subTest(phase=phase):
                self.fixture(failures={phase: 7})
                (self.checkout / "audit.jsonl").write_text("")
                result = self.result(code)
                self.assertEqual(
                    (result.status, result.reason), (status, f"branch_{field}_failed")
                )
                self.assertEqual(
                    result.evidence["lifecycle"][field],
                    {"status": "failed", "exit_code": 7},
                )
                self.assertEqual(
                    [row["phase"] for row in self.audit()], expected_phases
                )
                self.assertFalse((self.checkout / ".branch").exists())
                self.assert_redacted(result)

    def test_cleanup_failure_reports_branch_and_preserves_proof_failure(self) -> None:
        self.fixture(failures={"proof": 7, "delete": 8})
        result = self.result(1)

        self.assertEqual(
            (result.status, result.reason), ("stopped", "branch_deleted_failed")
        )
        self.assertEqual(
            result.evidence["branch"], (self.checkout / ".branch").read_text()
        )
        lifecycle = result.evidence["lifecycle"]
        self.assertEqual(lifecycle["proved"], {"status": "failed", "exit_code": 7})
        self.assertEqual(lifecycle["rolled_back"], {"status": "ok", "exit_code": 0})
        self.assertEqual(lifecycle["deleted"], {"status": "failed", "exit_code": 8})
        self.assert_redacted(result)

    def test_proof_that_cannot_start_stops_but_rolls_back_and_deletes(self) -> None:
        self.request["commands"]["proof"] = ["./missing-proof-executable"]
        result = self.result(1)

        self.assertEqual(
            (result.status, result.reason), ("stopped", "branch_proved_failed")
        )
        self.assertEqual(
            [row["phase"] for row in self.audit()],
            ["create", "apply", "rollback", "delete"],
        )
        self.assertFalse((self.checkout / ".branch").exists())

    def test_dry_run_and_publish_rejection_have_no_side_effects(self) -> None:
        self.request["checkout"] = str(self.root / "does-not-exist")
        self.assertEqual(
            self.run_cli("--dry-run"),
            (0, "dry run migration-guard Example/Engine\n", ""),
        )
        code, out, err = self.run_cli("--publish")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("migration-guard does not accept --publish", err)
        self.assertEqual(self.audit(), [])
        self.assertFalse(self.state.exists())
        self.scan.assert_not_called()

    def test_input_requires_strict_types_and_branch_bound_commands(self) -> None:
        valid = self.request
        commands = valid["commands"]
        for edits in (
            {"checkout": 123},
            {"migrations": "migrations"},
            {"migrations": [str(self.sql)]},
            {"unknown": BRANCH_URL},
            {"commands": {**commands, "apply": "run-it"}},
            {"commands": {**commands, "proof": []}},
            {"commands": {**commands, "delete": ["delete-real-branch"]}},
            {"commands": {**commands, "create": [sys.executable, "{branch}\0"]}},
        ):
            with self.subTest(edits=edits):
                self.request = {**valid, **edits}
                code, out, err = self.run_cli("--dry-run")
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err)
                self.assertNotIn(BRANCH_URL, err)
        self.assertFalse(self.state.exists())
        self.scan.assert_not_called()
