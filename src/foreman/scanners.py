"""Run pinned scanner CLIs and normalize their JSON reports for Foreman graphs."""

import re
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, TypeAdapter


class ScannerName(StrEnum):
    gitleaks = "gitleaks"
    semgrep = "semgrep"
    osv_scanner = "osv_scanner"
    knip = "knip"
    squawk = "squawk"


class ScannerStatus(StrEnum):
    passed = "passed"
    findings = "findings"
    missing = "missing"
    version_mismatch = "version_mismatch"
    failed = "failed"


@dataclass(frozen=True)
class ScannerFinding:
    scanner: ScannerName
    rule_id: str
    severity: str
    path: str
    line: int | None
    message: str


@dataclass(frozen=True)
class ScannerResult:
    scanner: ScannerName
    pinned_version: str
    installed_version: str | None
    status: ScannerStatus
    findings: tuple[ScannerFinding, ...] = ()
    detail: str | None = None
    exit_code: int | None = None


@dataclass(frozen=True)
class ScanStepResult:
    results: tuple[ScannerResult, ...]
    stopped_reason: str | None = None

    @property
    def ok(self) -> bool:
        return all(result.status == ScannerStatus.passed for result in self.results)


class _Report(BaseModel):
    model_config = ConfigDict(strict=True)


class _ReportedScanError(Exception):
    pass


class _GitleaksMatch(_Report):
    RuleID: str
    Description: str
    File: str
    StartLine: int


_GITLEAKS_REPORT = TypeAdapter(list[_GitleaksMatch])


def _parse_gitleaks(output: str) -> list[ScannerFinding]:
    return [
        ScannerFinding(
            ScannerName.gitleaks,
            row.RuleID,
            "high",
            row.File,
            row.StartLine,
            row.Description,
        )
        for row in _GITLEAKS_REPORT.validate_json(output)
    ]


class _SemgrepStart(_Report):
    line: int


class _SemgrepExtra(_Report):
    severity: str
    message: str


class _SemgrepMatch(_Report):
    check_id: str
    path: str
    start: _SemgrepStart
    extra: _SemgrepExtra


class _SemgrepReport(_Report):
    results: list[_SemgrepMatch]
    errors: list[object] = []


def _parse_semgrep(output: str) -> list[ScannerFinding]:
    report = _SemgrepReport.model_validate_json(output)
    if report.errors:
        raise _ReportedScanError(
            f"semgrep reported scan errors ({len(report.errors)} total)."
        )
    return [
        ScannerFinding(
            ScannerName.semgrep,
            row.check_id,
            row.extra.severity.lower(),
            row.path,
            row.start.line,
            row.extra.message,
        )
        for row in report.results
    ]


class _OsvVulnerability(_Report):
    id: str
    summary: str = ""
    database_specific: dict[str, object] = {}


class _OsvPackageInfo(_Report):
    name: str
    version: str


class _OsvPackage(_Report):
    package: _OsvPackageInfo
    vulnerabilities: list[_OsvVulnerability] = []


class _OsvSourceInfo(_Report):
    path: str


class _OsvSource(_Report):
    source: _OsvSourceInfo
    packages: list[_OsvPackage]


class _OsvReport(_Report):
    results: list[_OsvSource] | None


def _parse_osv(output: str) -> list[ScannerFinding]:
    findings: list[ScannerFinding] = []
    for source in _OsvReport.model_validate_json(output).results or []:
        for package in source.packages:
            for vulnerability in package.vulnerabilities:
                name = f"{package.package.name}@{package.package.version}"
                message = (
                    f"{name}: {vulnerability.summary}"
                    if vulnerability.summary
                    else name
                )
                severity = vulnerability.database_specific.get("severity")
                findings.append(
                    ScannerFinding(
                        ScannerName.osv_scanner,
                        vulnerability.id,
                        severity.lower()
                        if isinstance(severity, str) and severity
                        else "unknown",
                        source.source.path,
                        None,
                        message,
                    )
                )
    return findings


class _KnipItem(_Report):
    name: str
    line: int | None = None


class _KnipReport(_Report):
    issues: list[dict[str, object]]


_KNIP_ITEMS = TypeAdapter(list[_KnipItem])
_KNIP_GROUPS = TypeAdapter(list[list[_KnipItem]])


def _parse_knip(output: str) -> list[ScannerFinding]:
    findings: list[ScannerFinding] = []
    for row in _KnipReport.model_validate_json(output).issues:
        path = row.get("file")
        if not isinstance(path, str):
            raise ValueError("Knip report row lacks a file path.")
        for category, issues in row.items():
            if category in ("file", "owners"):
                continue
            groups = (
                _KNIP_GROUPS.validate_python(issues, strict=True)
                if category in ("cycles", "duplicates")
                else [
                    [issue]
                    for issue in _KNIP_ITEMS.validate_python(issues, strict=True)
                ]
            )
            for items in groups:
                message = ", ".join(item.name for item in items)
                line = next(
                    (item.line for item in items if item.line is not None), None
                )
                findings.append(
                    ScannerFinding(
                        ScannerName.knip, category, "warning", path, line, message
                    )
                )
    return findings


class _SquawkViolation(_Report):
    rule_name: str
    level: str
    file: str
    line: int
    message: str


_SQUAWK_REPORT = TypeAdapter(list[_SquawkViolation])


def _parse_squawk(output: str) -> list[ScannerFinding]:
    # The JSON reporter uses zero-based lines. ScannerFinding uses one-based lines.
    return [
        ScannerFinding(
            ScannerName.squawk,
            row.rule_name,
            row.level.lower(),
            row.file,
            row.line + 1,
            row.message,
        )
        for row in _SQUAWK_REPORT.validate_json(output)
    ]


_VERSION = r"v?([0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?)"
_GITLEAKS_FINDINGS_EXIT = 42


@dataclass(frozen=True)
class ScannerSpec:
    binary: str
    version: str
    scan_args: tuple[str, ...]
    parse_findings: Callable[[str], list[ScannerFinding]]
    version_args: tuple[str, ...] = ("--version",)
    version_prefix: str = ""
    findings_exit_code: int | None = 1

    def parse_version(self, output: str) -> str | None:
        pattern = re.escape(self.version_prefix) + _VERSION
        for line in output.splitlines():
            if match := re.fullmatch(pattern, line.strip()):
                return match[1]
        return None

    def scan_command(
        self, executable: str, targets: Sequence[str] = ()
    ) -> tuple[str, ...]:
        return (executable, *self.scan_args, *targets)


PINNED_SCANNERS: Mapping[ScannerName, ScannerSpec] = MappingProxyType(
    {
        ScannerName.gitleaks: ScannerSpec(
            "gitleaks",
            "8.30.1",
            (
                "dir",
                "--no-banner",
                "--redact=100",
                f"--exit-code={_GITLEAKS_FINDINGS_EXIT}",
                "--report-format",
                "json",
                "--report-path",
                "-",
                ".",
            ),
            _parse_gitleaks,
            version_prefix="gitleaks version ",
            findings_exit_code=_GITLEAKS_FINDINGS_EXIT,
        ),
        ScannerName.semgrep: ScannerSpec(
            "semgrep",
            "1.187.0",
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
            _parse_semgrep,
            version_args=("scan", "--disable-version-check", "--version"),
            findings_exit_code=None,
        ),
        ScannerName.osv_scanner: ScannerSpec(
            "osv-scanner",
            "2.7.1",
            ("scan", "source", "--recursive", "--format", "json", "."),
            _parse_osv,
            version_prefix="osv-scanner version: ",
        ),
        ScannerName.knip: ScannerSpec(
            "knip", "6.50.0", ("--reporter", "json"), _parse_knip
        ),
        ScannerName.squawk: ScannerSpec(
            "squawk",
            "2.74.0",
            ("check", "--reporter", "json", "--"),
            _parse_squawk,
            version_prefix="squawk ",
        ),
    }
)


CommandRunner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]
BinaryLookup = Callable[[str], str | None]
_COMMAND_ERRORS = (OSError, subprocess.SubprocessError, UnicodeError)


def _run_command(argv: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        check=False,
    )


def _check_version(
    scanner: ScannerName,
    spec: ScannerSpec,
    executable: str,
    workdir: Path,
    run_command: CommandRunner,
) -> ScannerResult | None:
    required = f"{spec.binary} {spec.version} is required"
    try:
        probe = run_command((executable, *spec.version_args), workdir)
    except _COMMAND_ERRORS as exc:
        return ScannerResult(
            scanner,
            spec.version,
            None,
            ScannerStatus.failed,
            detail=f"{required}. The version check failed ({type(exc).__name__}).",
        )
    if probe.returncode:
        return ScannerResult(
            scanner,
            spec.version,
            None,
            ScannerStatus.failed,
            exit_code=probe.returncode,
            detail=f"{required}. The version check exited with code {probe.returncode}.",
        )
    installed = spec.parse_version(probe.stdout) or spec.parse_version(probe.stderr)
    if installed != spec.version:
        detail = (
            f"Found version {installed}."
            if installed
            else "Could not read the installed version."
        )
        return ScannerResult(
            scanner,
            spec.version,
            installed,
            ScannerStatus.version_mismatch,
            detail=f"{required}. {detail}",
        )
    return None


def _scan(
    scanner: ScannerName,
    spec: ScannerSpec,
    argv: tuple[str, ...],
    workdir: Path,
    run_command: CommandRunner,
) -> ScannerResult:
    try:
        scan = run_command(argv, workdir)
    except _COMMAND_ERRORS as exc:
        return ScannerResult(
            scanner,
            spec.version,
            spec.version,
            ScannerStatus.failed,
            detail=f"{spec.binary} could not run ({type(exc).__name__}).",
        )

    detail = None
    if scan.returncode not in (0, spec.findings_exit_code):
        detail = f"{spec.binary} exited with code {scan.returncode}."
    if detail is None or scanner == ScannerName.semgrep:
        try:
            findings = spec.parse_findings(scan.stdout)
        except _ReportedScanError as exc:
            detail = str(exc)
        except ValueError:
            detail = detail or f"{spec.binary} returned an invalid JSON report."
        else:
            if detail is None and (findings or scan.returncode == 0):
                findings.sort(
                    key=lambda row: (
                        row.path,
                        row.line or 0,
                        row.rule_id,
                        row.severity,
                        row.message,
                    )
                )
                status = ScannerStatus.findings if findings else ScannerStatus.passed
                return ScannerResult(
                    scanner,
                    spec.version,
                    spec.version,
                    status,
                    tuple(findings),
                    exit_code=scan.returncode,
                )
            detail = (
                detail
                or f"{spec.binary} exited with code {scan.returncode} and reported no findings."
            )

    return ScannerResult(
        scanner,
        spec.version,
        spec.version,
        ScannerStatus.failed,
        detail=detail,
        exit_code=scan.returncode,
    )


def run_scanners(
    workdir: Path,
    scanners: Sequence[ScannerName],
    *,
    squawk_paths: Sequence[str] = (".",),
    lookup_binary: BinaryLookup = shutil.which,
    run_command: CommandRunner = _run_command,
) -> ScanStepResult:
    """Check every required version before scanning, then report results in request order."""
    commands: list[tuple[ScannerName, ScannerSpec, tuple[str, ...]]] = []
    for scanner in scanners:
        spec = PINNED_SCANNERS[scanner]
        found = lookup_binary(spec.binary)
        if found is None:
            detail = f"{spec.binary} {spec.version} is required but the executable is missing from PATH."
            return ScanStepResult(
                (
                    ScannerResult(
                        scanner,
                        spec.version,
                        None,
                        ScannerStatus.missing,
                        detail=detail,
                    ),
                ),
                detail,
            )
        executable = str(Path(found).absolute())
        if failure := _check_version(scanner, spec, executable, workdir, run_command):
            return ScanStepResult((failure,), failure.detail)
        targets = squawk_paths if scanner == ScannerName.squawk else ()
        commands.append((scanner, spec, spec.scan_command(executable, targets)))

    return ScanStepResult(
        tuple(
            _scan(scanner, spec, argv, workdir, run_command)
            for scanner, spec, argv in commands
        )
    )
