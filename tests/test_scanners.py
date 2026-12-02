import subprocess
import unittest
from dataclasses import dataclass
from pathlib import Path

from foreman.scanners import (
    PINNED_SCANNERS,
    ScannerFinding,
    ScannerName,
    ScannerStatus,
    run_scanners,
)


@dataclass(frozen=True)
class Fixture:
    binary: str
    pin: str
    version_output: str
    scan_args: tuple[str, ...]
    clean: str
    report: str
    findings_exit: int
    findings: tuple[ScannerFinding, ...]


FIXTURES = {
    ScannerName.gitleaks: Fixture(
        "gitleaks",
        "8.30.1",
        "gitleaks version 8.30.1\n",
        (
            "dir",
            "--no-banner",
            "--redact=100",
            "--exit-code=42",
            "--report-format",
            "json",
            "--report-path",
            "-",
            ".",
        ),
        "[]",
        '[{"RuleID":"generic-api-key","File":"settings.py","StartLine":9,"Description":"Generic API key",'
        '"Secret":"synthetic-secret","Match":"synthetic-match","Message":"synthetic-commit-message"}]',
        42,
        (
            ScannerFinding(
                ScannerName.gitleaks,
                "generic-api-key",
                "high",
                "settings.py",
                9,
                "Generic API key",
            ),
        ),
    ),
    ScannerName.semgrep: Fixture(
        "semgrep",
        "1.187.0",
        "1.187.0\n",
        (
            "scan",
            "--oss-only",
            "--config",
            "p/default",
            "--metrics=off",
            "--disable-version-check",
            "--strict",
            "--json",
            ".",
        ),
        '{"results":[],"errors":[]}',
        '{"results":[{"check_id":"unsafe-call","path":"src/task.py","start":{"line":4},'
        '"extra":{"severity":"WARNING","message":"Avoid unsafe calls"}}],"errors":[]}',
        0,
        (
            ScannerFinding(
                ScannerName.semgrep,
                "unsafe-call",
                "warning",
                "src/task.py",
                4,
                "Avoid unsafe calls",
            ),
        ),
    ),
    ScannerName.osv_scanner: Fixture(
        "osv-scanner",
        "2.7.1",
        "osv-scanner version: 2.7.1\nosv-scalibr version: 0.4.1\ncommit: aabb\n",
        ("scan", "source", "--recursive", "--format", "json", "."),
        '{"results":null,"experimental_config":{}}',
        '{"results":[{"source":{"path":"pnpm-lock.yaml"},"packages":['
        '{"package":{"name":"safe","version":"1.0.0"}},'
        '{"package":{"name":"sample","version":"1.2.3"},"vulnerabilities":['
        '{"id":"GHSA-sample","summary":"Update sample","database_specific":{"severity":"HIGH"}},'
        '{"id":"CVE-sample"}]}]}]}',
        1,
        (
            ScannerFinding(
                ScannerName.osv_scanner,
                "CVE-sample",
                "unknown",
                "pnpm-lock.yaml",
                None,
                "sample@1.2.3",
            ),
            ScannerFinding(
                ScannerName.osv_scanner,
                "GHSA-sample",
                "high",
                "pnpm-lock.yaml",
                None,
                "sample@1.2.3: Update sample",
            ),
        ),
    ),
    ScannerName.knip: Fixture(
        "knip",
        "6.50.0",
        "6.50.0\n",
        ("--reporter", "json"),
        '{"issues":[]}',
        '{"issues":[{"file":"src/service.ts","owners":[{"name":"@team"}],'
        '"exports":[{"name":"unreferenced","line":8}],"duplicates":[[{"name":"first"},{"name":"second","line":11}]],'
        '"dependencies":[]},{"file":"src/old.ts","files":[{"name":"src/old.ts"}]}]}',
        1,
        (
            ScannerFinding(
                ScannerName.knip, "files", "warning", "src/old.ts", None, "src/old.ts"
            ),
            ScannerFinding(
                ScannerName.knip,
                "exports",
                "warning",
                "src/service.ts",
                8,
                "unreferenced",
            ),
            ScannerFinding(
                ScannerName.knip,
                "duplicates",
                "warning",
                "src/service.ts",
                11,
                "first, second",
            ),
        ),
    ),
    ScannerName.squawk: Fixture(
        "squawk",
        "2.74.0",
        "squawk 2.74.0\n",
        ("check", "--reporter", "json", "--", "."),
        "[]",
        '[{"rule_name":"require-lock-timeout","level":"Warning","file":"migrations/001.sql",'
        '"line":0,"column":0,"message":"Set a lock timeout"}]',
        1,
        (
            ScannerFinding(
                ScannerName.squawk,
                "require-lock-timeout",
                "warning",
                "migrations/001.sql",
                1,
                "Set a lock timeout",
            ),
        ),
    ),
}


class OfflineScanners:
    def __init__(self, cwd: Path):
        self.cwd = cwd
        self.versions = {
            fixture.binary: fixture.version_output for fixture in FIXTURES.values()
        }
        self.reports = {
            fixture.binary: (0, fixture.clean) for fixture in FIXTURES.values()
        }
        self.lookups: list[str] = []
        self.commands: list[tuple[str, ...]] = []

    def lookup(self, binary: str) -> str | None:
        self.lookups.append(binary)
        return f"/scanner-bin/{binary}" if binary in self.versions else None

    def run(self, argv: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
        assert cwd == self.cwd
        self.commands.append(argv)
        binary = Path(argv[0]).name
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, self.versions[binary], "")
        exit_code, output = self.reports[binary]
        return subprocess.CompletedProcess(
            argv, exit_code, output, "diagnostic may contain repository data"
        )


class ScannerStepTests(unittest.TestCase):
    workdir = Path("/offline-checkout")

    def setUp(self) -> None:
        self.tools = OfflineScanners(self.workdir)

    def scan(self, *scanners: ScannerName):
        return run_scanners(
            self.workdir,
            scanners,
            lookup_binary=self.tools.lookup,
            run_command=self.tools.run,
        )

    def test_pins_and_clean_reports(self) -> None:
        self.assertEqual(set(PINNED_SCANNERS), set(ScannerName))
        self.assertEqual(set(FIXTURES), set(ScannerName))
        result = self.scan(*ScannerName)
        self.assertTrue(result.ok)
        self.assertIsNone(result.stopped_reason)
        for row in result.results:
            with self.subTest(scanner=row.scanner):
                fixture = FIXTURES[row.scanner]
                self.assertEqual(row.pinned_version, fixture.pin)
                self.assertEqual(row.installed_version, fixture.pin)
                self.assertEqual(row.status, ScannerStatus.passed)
                self.assertEqual(row.findings, ())
                self.assertEqual(row.exit_code, 0)
        self.assertEqual(
            self.tools.lookups, [fixture.binary for fixture in FIXTURES.values()]
        )
        self.assertEqual(
            self.tools.commands[5:],
            [
                (f"/scanner-bin/{fixture.binary}", *fixture.scan_args)
                for fixture in FIXTURES.values()
            ],
        )

    def test_findings_from_all_scanners_aggregate_in_request_order(self) -> None:
        for fixture in FIXTURES.values():
            self.tools.reports[fixture.binary] = (fixture.findings_exit, fixture.report)
        requested = tuple(reversed(tuple(ScannerName)))
        result = self.scan(*requested)
        self.assertFalse(result.ok)
        self.assertIsNone(result.stopped_reason)
        self.assertEqual(tuple(row.scanner for row in result.results), requested)
        for row in result.results:
            with self.subTest(scanner=row.scanner):
                fixture = FIXTURES[row.scanner]
                self.assertEqual(row.status, ScannerStatus.findings)
                self.assertEqual(row.findings, fixture.findings)
                self.assertEqual(row.exit_code, fixture.findings_exit)

    def test_missing_or_different_version_stops_before_any_scan(self) -> None:
        for scanner, fixture in FIXTURES.items():
            for expected in (ScannerStatus.missing, ScannerStatus.version_mismatch):
                with self.subTest(scanner=scanner, status=expected):
                    self.tools = OfflineScanners(self.workdir)
                    different = fixture.pin + "-rc.1"
                    if expected == ScannerStatus.missing:
                        del self.tools.versions[fixture.binary]
                    else:
                        self.tools.versions[fixture.binary] = (
                            fixture.version_output.replace(fixture.pin, different)
                        )
                    first = (
                        ScannerName.knip
                        if scanner == ScannerName.semgrep
                        else ScannerName.semgrep
                    )
                    result = self.scan(first, scanner)
                    self.assertFalse(result.ok)
                    (row,) = result.results
                    self.assertEqual(row.scanner, scanner)
                    self.assertEqual(row.status, expected)
                    self.assertEqual(
                        row.installed_version,
                        None if expected == ScannerStatus.missing else different,
                    )
                    self.assertEqual(row.detail, result.stopped_reason)
                    self.assertIn(
                        f"{fixture.binary} {fixture.pin} is required",
                        result.stopped_reason or "",
                    )
                    self.assertEqual(
                        len(self.tools.commands),
                        1 if expected == ScannerStatus.missing else 2,
                    )
                    self.assertTrue(
                        all("--version" in argv for argv in self.tools.commands)
                    )

    def test_unreadable_version_cannot_match_an_unrelated_version_line(self) -> None:
        self.tools.versions["osv-scanner"] = "osv-scalibr version: 2.7.1\n"
        result = self.scan(ScannerName.osv_scanner)
        (row,) = result.results
        self.assertEqual(row.status, ScannerStatus.version_mismatch)
        self.assertIsNone(row.installed_version)
        self.assertIn(
            "Could not read the installed version", result.stopped_reason or ""
        )
        self.assertEqual(
            self.tools.commands, [("/scanner-bin/osv-scanner", "--version")]
        )

    def test_malformed_reports_and_tool_errors_are_failed(self) -> None:
        for scanner, fixture in FIXTURES.items():
            for code, output in (
                (0, "not json"),
                (0, '{"unexpected":[]}'),
                (2, fixture.report),
            ):
                with self.subTest(scanner=scanner, code=code, output=output):
                    self.tools.reports[fixture.binary] = (code, output)
                    result = self.scan(scanner)
                    (row,) = result.results
                    self.assertFalse(result.ok)
                    self.assertEqual(row.status, ScannerStatus.failed)
                    self.assertEqual(row.findings, ())
                    self.assertEqual(row.exit_code, code)
                    self.assertIn(
                        "invalid JSON report" if code == 0 else "exited with code 2",
                        row.detail or "",
                    )

    def test_semgrep_reported_errors_fail_the_scan(self) -> None:
        report = '{"results":[],"errors":[{"type":"PartialParsing"}]}'
        for exit_code in (0, 3):
            with self.subTest(exit_code=exit_code):
                self.tools.reports["semgrep"] = (exit_code, report)
                result = self.scan(ScannerName.semgrep)
                (row,) = result.results
                self.assertFalse(result.ok)
                self.assertEqual(row.status, ScannerStatus.failed)
                self.assertIn("scan errors (1 total)", row.detail or "")
                self.assertEqual(row.exit_code, exit_code)

    def test_findings_exit_without_findings_is_a_tool_error(self) -> None:
        self.tools.reports["squawk"] = (1, "[]")
        (row,) = self.scan(ScannerName.squawk).results
        self.assertEqual(row.status, ScannerStatus.failed)
        self.assertIn("reported no findings", row.detail or "")

    def test_squawk_targets_are_passed_as_path_arguments(self) -> None:
        paths = ("migrations/001 add.sql", "-migration.sql")
        result = run_scanners(
            self.workdir,
            (ScannerName.squawk,),
            squawk_paths=paths,
            lookup_binary=self.tools.lookup,
            run_command=self.tools.run,
        )
        self.assertTrue(result.ok)
        self.assertEqual(
            self.tools.commands[-1],
            ("/scanner-bin/squawk", "check", "--reporter", "json", "--", *paths),
        )
