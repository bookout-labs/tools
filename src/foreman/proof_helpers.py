"""Run pinned proof tools in a caller's checkout and return typed evidence."""

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


@dataclass(frozen=True)
class HelperSpec:
    package: str
    version: str
    executables: tuple[str, ...]
    install: str
    dependencies: tuple[tuple[str, str], ...] = ()


_SCHEMATHESIS_VERSION = "4.7.2"
_AXE_PLAYWRIGHT_VERSION = "4.11.1"
_AXE_CORE_VERSION = "4.11.1"
_AST_GREP_VERSION = "0.40.5"
PINNED_PROOF_HELPERS = {
    "schemathesis": HelperSpec(
        "schemathesis",
        _SCHEMATHESIS_VERSION,
        ("schemathesis",),
        f"uv tool install schemathesis=={_SCHEMATHESIS_VERSION}",
    ),
    "axe_core": HelperSpec(
        "@axe-core/playwright",
        _AXE_PLAYWRIGHT_VERSION,
        ("node",),
        "npm install --save-dev --save-exact playwright "
        f"@axe-core/playwright@{_AXE_PLAYWRIGHT_VERSION} axe-core@{_AXE_CORE_VERSION}",
        (("axe-core", _AXE_CORE_VERSION),),
    ),
    "ast_grep": HelperSpec(
        "ast-grep",
        _AST_GREP_VERSION,
        ("ast-grep", "sg"),
        f"npm install --global @ast-grep/cli@{_AST_GREP_VERSION}",
    ),
}


class HelperStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    MISSING = "missing"
    VERSION_MISMATCH = "version_mismatch"


class AxeNode(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    target: tuple[str | tuple[str, ...], ...]
    html: str


@dataclass(frozen=True)
class ProofFinding:
    rule: str
    location: str
    message: str
    impact: str | None = None
    nodes: tuple[AxeNode, ...] = ()


@dataclass(frozen=True)
class ProofHelperResult:
    status: HelperStatus
    findings: tuple[ProofFinding, ...] = ()
    message: str = ""


class _Position(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    line: int
    column: int


class _ByteOffsets(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    start: int
    end: int


class _MatchRange(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    start: _Position
    end: _Position
    byte_offset: _ByteOffsets = Field(validation_alias="byteOffset")


class RewriteMatch(BaseModel):
    """The original match and its proposed replacement, with zero-based coordinates."""

    model_config = ConfigDict(frozen=True, strict=True)

    file: str
    text: str
    range: _MatchRange
    replacement: str
    replacement_offsets: _ByteOffsets = Field(validation_alias="replacementOffsets")


@dataclass(frozen=True)
class RewriteResult:
    """Proposed edits and whether the write command completed successfully."""

    status: HelperStatus
    matches: tuple[RewriteMatch, ...] = ()
    applied: bool = False
    message: str = ""


Runner = Callable[[tuple[str, ...], Path], subprocess.CompletedProcess[str]]
Lookup = Callable[[str], str | None]


def _run(argv: tuple[str, ...], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


class _Stop(Exception):
    def __init__(self, status: HelperStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def _unavailable(
    spec: HelperSpec, package: str, version: str, observed: str | None
) -> _Stop:
    status = HelperStatus.MISSING if observed is None else HelperStatus.VERSION_MISMATCH
    actual = "is missing" if observed is None else f"found {observed!r}"
    return _Stop(
        status,
        f"{package} {version} is required for {spec.package} ({actual}). Run {spec.install}.",
    )


def _executable(spec: HelperSpec, lookup: Lookup) -> str:
    for name in spec.executables:
        if executable := lookup(name):
            return str(Path(executable).absolute())
    names = " or ".join(spec.executables)
    raise _Stop(
        HelperStatus.MISSING,
        f"{names} is missing from PATH. {spec.package} {spec.version} requires it. Run {spec.install}.",
    )


def _check_version(
    spec: HelperSpec, executable: str, cwd: Path, run: Runner, prefix: str
) -> None:
    process = run((executable, "--version"), cwd)
    banner = process.stdout.strip()
    if process.returncode or banner != f"{prefix} {spec.version}":
        raise _unavailable(
            spec, spec.package, spec.version, banner or "an unrecognized version"
        )


def _diagnostic(process: subprocess.CompletedProcess[str]) -> str:
    return (
        process.stderr.strip() or process.stdout.strip() or f"exit {process.returncode}"
    )


_CONFORMANCE_CHECKS = ",".join(
    (
        "not_a_server_error",
        "status_code_conformance",
        "content_type_conformance",
        "response_headers_conformance",
        "response_schema_conformance",
    )
)


def run_schemathesis(
    schema: str | Path,
    base_url: str,
    *,
    cwd: Path,
    run: Runner = _run,
    lookup: Lookup = shutil.which,
) -> ProofHelperResult:
    """Check responses to schema-valid requests against the OpenAPI contract."""
    spec = PINNED_PROOF_HELPERS["schemathesis"]
    try:
        executable = _executable(spec, lookup)
        _check_version(spec, executable, cwd, run, "schemathesis, version")
        with TemporaryDirectory(prefix=".schemathesis-", dir=cwd) as scratch:
            report = Path(scratch).resolve() / "junit.xml"
            process = run(
                (
                    executable,
                    "run",
                    "--url",
                    base_url,
                    "--seed",
                    "1",
                    "--workers",
                    "1",
                    "--mode",
                    "positive",
                    "--phases",
                    "fuzzing",
                    "--checks",
                    _CONFORMANCE_CHECKS,
                    "--report",
                    "junit",
                    "--report-junit-path",
                    str(report),
                    "--",
                    str(schema),
                ),
                cwd,
            )
            if not report.is_file():
                return ProofHelperResult(
                    HelperStatus.ERROR,
                    message=f"Schemathesis produced no JUnit report. {_diagnostic(process)}",
                )
            cases = list(ElementTree.parse(report).iter("testcase"))
        findings = tuple(
            ProofFinding(
                "openapi_conformance", case.get("name", ""), _junit_message(failure)
            )
            for case in cases
            for failure in case.findall("failure")
        )
        errors = tuple(
            _junit_message(error) for case in cases for error in case.findall("error")
        )
        if (
            errors
            or process.returncode not in (0, 1)
            or (process.returncode == 1 and not findings)
        ):
            return ProofHelperResult(
                HelperStatus.ERROR, findings, "\n".join(errors) or _diagnostic(process)
            )
        if findings:
            return ProofHelperResult(HelperStatus.FAILED, findings)
        if not any(case.find("skipped") is None for case in cases):
            return ProofHelperResult(
                HelperStatus.ERROR, message="Schemathesis ran no OpenAPI cases."
            )
        return ProofHelperResult(HelperStatus.PASSED)
    except _Stop as exc:
        return ProofHelperResult(exc.status, message=str(exc))
    except (OSError, subprocess.TimeoutExpired, ElementTree.ParseError) as exc:
        return ProofHelperResult(
            HelperStatus.ERROR,
            message=f"Schemathesis could not complete the proof. {exc}",
        )


def _junit_message(element: ElementTree.Element) -> str:
    return (
        "\n".join(
            text
            for text in (element.get("message"), element.text)
            if text and text.strip()
        )
        or element.tag
    )


_AXE_VERSIONS = """
const { createRequire } = require('node:module');
const { dirname, join } = require('node:path');
function resolve(id, from = require) {
  try { return from.resolve(id); }
  catch (error) { if (error.code === 'MODULE_NOT_FOUND') return null; throw error; }
}
const adapter = resolve('@axe-core/playwright');
const core = adapter && resolve('axe-core/package.json', createRequire(adapter));
process.stdout.write(JSON.stringify({
  '@axe-core/playwright': adapter && require(join(dirname(adapter), '..', 'package.json')).version,
  'axe-core': core && require(core).version,
  'playwright': resolve('playwright'),
}));
"""

_AXE_AUDIT = """
const { createRequire } = require('node:module');
const requireFromAdapter = createRequire(require.resolve('@axe-core/playwright'));
const axe = requireFromAdapter('axe-core');
const { chromium } = require('playwright');
const { AxeBuilder } = require('@axe-core/playwright');
const [urls, tags, allowRedirects] = process.argv.slice(1).map(arg => JSON.parse(arg));
(async () => {
  const knownTags = new Set(axe.getRules().flatMap(rule => rule.tags));
  const unknownTags = tags.filter(tag => !knownTags.has(tag));
  if (unknownTags.length) throw new Error(`Unknown axe tags: ${unknownTags.join(', ')}`);
  const browser = await chromium.launch();
  try {
    const report = [];
    for (const url of urls) {
      const context = await browser.newContext();
      try {
        const page = await context.newPage();
        const response = await page.goto(url);
        const final_url = page.url();
        if (!allowRedirects && new URL(url).href !== new URL(final_url).href) {
          report.push({ url, final_url, violations: null });
          continue;
        }
        if (!response?.ok()) throw new Error(`Navigation to ${url} returned ${response?.status()}`);
        const { violations } = await new AxeBuilder({ page }).withTags(tags).analyze();
        report.push({ url, final_url, violations });
      } finally {
        await context.close();
      }
    }
    process.stdout.write(JSON.stringify(report));
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""

DEFAULT_WCAG_TAGS = ("wcag2a", "wcag2aa", "wcag21a", "wcag21aa")


class _AxeViolation(BaseModel):
    model_config = ConfigDict(strict=True)

    id: str
    impact: str | None
    help: str
    nodes: tuple[AxeNode, ...]


class _AxePage(BaseModel):
    model_config = ConfigDict(strict=True)

    url: str
    final_url: str
    violations: tuple[_AxeViolation, ...] | None


_AXE_REPORT = TypeAdapter(tuple[_AxePage, ...])
_NODE_PACKAGES = TypeAdapter(dict[str, str | None])


def run_axe(
    targets: Sequence[str],
    *,
    cwd: Path,
    base_url: str = "",
    tags: Sequence[str] = DEFAULT_WCAG_TAGS,
    allow_redirects: bool = False,
    run: Runner = _run,
    lookup: Lookup = shutil.which,
) -> ProofHelperResult:
    """Audit HTTP URLs or relative routes in Playwright, rejecting redirects by default."""
    spec = PINNED_PROOF_HELPERS["axe_core"]
    try:
        node = _executable(spec, lookup)
        probe = run((node, "--eval", _AXE_VERSIONS), cwd)
        if probe.returncode:
            return ProofHelperResult(
                HelperStatus.ERROR,
                message=f"Cannot check axe package versions. {_diagnostic(probe)}",
            )
        packages = _NODE_PACKAGES.validate_json(probe.stdout, strict=True)
        for package, version in ((spec.package, spec.version), *spec.dependencies):
            if (observed := packages[package]) != version:
                raise _unavailable(spec, package, version, observed)
        if packages["playwright"] is None:
            raise _Stop(
                HelperStatus.MISSING,
                f"Playwright is missing for {spec.package} {spec.version}. Run {spec.install}.",
            )
        urls = tuple(urljoin(base_url, target) for target in targets)
        if (
            not urls
            or not tags
            or any(
                url.scheme not in ("http", "https") or not url.hostname
                for url in map(urlsplit, urls)
            )
        ):
            return ProofHelperResult(
                HelperStatus.ERROR,
                message="Provide HTTP(S) audit URLs and at least one WCAG tag.",
            )
        audit = run(
            (
                node,
                "--eval",
                _AXE_AUDIT,
                "--",
                json.dumps(urls),
                json.dumps(tuple(tags)),
                json.dumps(allow_redirects),
            ),
            cwd,
        )
        if audit.returncode:
            return ProofHelperResult(
                HelperStatus.ERROR,
                message=f"Playwright axe audit failed. {_diagnostic(audit)}",
            )
        pages = _AXE_REPORT.validate_json(audit.stdout)
        if tuple(page.url for page in pages) != urls:
            return ProofHelperResult(
                HelperStatus.ERROR,
                message="Playwright axe report does not cover the requested URLs.",
            )
        findings: list[ProofFinding] = []
        for page in pages:
            if page.violations is None:
                findings.append(
                    ProofFinding(
                        "unexpected_redirect",
                        page.url,
                        f"Unexpected redirect from {page.url} to {page.final_url}.",
                    )
                )
            else:
                findings.extend(
                    ProofFinding(
                        violation.id,
                        page.final_url,
                        violation.help,
                        violation.impact,
                        violation.nodes,
                    )
                    for violation in page.violations
                )
        return ProofHelperResult(
            HelperStatus.FAILED if findings else HelperStatus.PASSED, tuple(findings)
        )
    except _Stop as exc:
        return ProofHelperResult(exc.status, message=str(exc))
    except (KeyError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return ProofHelperResult(
            HelperStatus.ERROR,
            message=f"Playwright axe could not complete the proof. {exc}",
        )


_REWRITE_MATCHES = TypeAdapter(tuple[RewriteMatch, ...])


def _ast_grep_errors(process: subprocess.CompletedProcess[str]) -> bool:
    return any(line.startswith("ERROR:") for line in process.stderr.splitlines())


def run_ast_grep(
    pattern: str,
    rewrite: str,
    lang: str,
    paths: Sequence[str | Path] = (".",),
    *,
    cwd: Path,
    apply: bool = False,
    run: Runner = _run,
    lookup: Lookup = shutil.which,
) -> RewriteResult:
    """Preview proposed edits and optionally ask ast-grep to apply them in the worker checkout."""
    spec = PINNED_PROOF_HELPERS["ast_grep"]
    matches: tuple[RewriteMatch, ...] = ()
    try:
        executable = _executable(spec, lookup)
        _check_version(spec, executable, cwd, run, "ast-grep")
        if not paths:
            return RewriteResult(
                HelperStatus.ERROR, message="Provide at least one ast-grep search path."
            )
        command = (
            executable,
            "run",
            f"--pattern={pattern}",
            f"--rewrite={rewrite}",
            f"--lang={lang}",
        )
        targets = ("--", *(str(path) for path in paths))
        preview = run((*command, "--json=compact", *targets), cwd)
        if preview.returncode not in (0, 1) or _ast_grep_errors(preview):
            return RewriteResult(
                HelperStatus.ERROR,
                message=f"ast-grep preview failed. {_diagnostic(preview)}",
            )
        matches = tuple(
            sorted(
                _REWRITE_MATCHES.validate_json(preview.stdout),
                key=lambda match: (match.file, match.range.byte_offset.start),
            )
        )
        if preview.returncode != (0 if matches else 1):
            return RewriteResult(
                HelperStatus.ERROR,
                message=f"ast-grep preview exit disagrees with its report. {_diagnostic(preview)}",
            )
        if apply and matches:
            for first, second in pairwise(matches):
                first_span, second_span = (
                    first.range.byte_offset,
                    second.range.byte_offset,
                )
                if first.file == second.file and second_span.start < first_span.end:
                    return RewriteResult(
                        HelperStatus.FAILED,
                        matches,
                        message=(
                            f"ast-grep matches overlap in {first.file}: "
                            f"{first.text!r} at bytes [{first_span.start}, {first_span.end}) and "
                            f"{second.text!r} at bytes [{second_span.start}, {second_span.end}). "
                            "Apply the rewrite in separate passes or narrow the pattern."
                        ),
                    )
            # ast-grep selects its JSON printer before the printer that writes files.
            update = run((*command, "--update-all", *targets), cwd)
            if update.returncode or _ast_grep_errors(update):
                return RewriteResult(
                    HelperStatus.ERROR,
                    matches,
                    message=f"ast-grep update failed. {_diagnostic(update)}",
                )
            return RewriteResult(HelperStatus.PASSED, matches, applied=True)
        return RewriteResult(HelperStatus.PASSED, matches)
    except _Stop as exc:
        return RewriteResult(exc.status, message=str(exc))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return RewriteResult(
            HelperStatus.ERROR,
            matches,
            message=f"ast-grep could not complete the rewrite. {exc}",
        )
