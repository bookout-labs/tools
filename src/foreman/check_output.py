"""Verifier diagnostics and JUnit evidence from a repository check."""

import json
import os
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from xml.etree import ElementTree

from typing_extensions import TypedDict

from foreman._raw import is_list
from foreman.container import CheckLog, TimedOut
from foreman.credentials import credentials
from foreman.redaction import PrivateKeyBlock, redact

_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]*[@-~])"
)
_MARKER = "[... output omitted ...]\n"
_FAILURE = re.compile(
    r"^[ \t]*(?:not ok |(?:--- )?FAIL(?:ED)?\b|[✖×]|AssertionError\b|"
    r"(?:[\w.]+)?Error:|Traceback\b|panic:|(?:\S+[:)][ \t]+)?error TS\d+\b)"
)
_TOOL_ERROR = re.compile(
    r"^[ \t]*(?:(?:\S+[:)][ \t]+)?error TS\d+\b|"
    r"(?:\S+:\d+(?::\d+)?:[ \t]+)?(?:fatal )?error:|"
    r"npm (?:ERR!|error\b)|make(?:\[\d+\])?: \*\*\*|"
    r"Traceback\b|(?:Syntax|Indentation|Tab)Error:)",
    re.IGNORECASE,
)
_OUTPUT_BYTES, _OUTPUT_LINES = 8191, 127
_HEAD_BYTES, _HEAD_LINES = 2048, 32
_EXCERPT_LINES, _EXCERPT_LINE_BYTES = 8, 192
_DETAIL_BYTES, _DETAIL_LINES = 768, 14
_TAIL_BYTES, _TAIL_LINES = _OUTPUT_BYTES - _HEAD_BYTES, _OUTPUT_LINES - _HEAD_LINES
_OMITTED_TAIL_BYTES = (
    _TAIL_BYTES - len(_MARKER) - 1 - _EXCERPT_LINES * (_EXCERPT_LINE_BYTES + 1)
)
_OMITTED_TAIL_LINES = _TAIL_LINES - 1 - _EXCERPT_LINES


def _window(text: str, size: int, lines: int, *, tail: bool = False) -> str:
    data = text.encode("utf-8")
    text = (
        (data[-size:] if tail else data[:size]).decode("utf-8", errors="ignore")
        if size
        else ""
    )
    parts = text.splitlines(keepends=True)
    return "".join(parts[-lines:] if tail else parts[:lines]) if lines else ""


def _normalize(text: str) -> str:
    text = _ESCAPE.sub("", text)
    text = re.sub(r"\r\n|[\r\v\f\x1c-\x1e\x85\u2028\u2029]", "\n", text)
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _credential_values() -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                *credentials.known_values(),
                *(os.environ.get(name, "") for name in ("GH_TOKEN", "GITHUB_TOKEN")),
            }
            - {""},
            key=len,
            reverse=True,
        )
    )


def _redact(text: str, values: tuple[str, ...]) -> str:
    for value in values:
        text = text.replace(value, "[redacted:Credential]")
    return redact(text)


class CheckOutput:
    def __init__(self, log: CheckLog | None = None):
        self.log = log
        self.head = self.tail = ""
        self.failures: list[str] = []
        self.tool_errors = ""
        self._tool_continues = False
        self.omitted: bool = False
        self.key_block = PrivateKeyBlock()
        self.values = _credential_values()

    def __call__(self, output: str) -> None:
        if self.log:
            self.log(output)
        for line in _normalize(output).splitlines(keepends=True):
            clean = _redact(self.key_block(line), self.values)
            self._tool_continues = bool(
                _TOOL_ERROR.match(clean)
                or self._tool_continues
                and clean.startswith((" ", "\t"))
            )
            if self._tool_continues:
                self.tool_errors = _window(
                    self.tool_errors + clean, _HEAD_BYTES, _HEAD_LINES
                )
            rest = clean
            if not self.tail and not self.omitted:
                combined = self.head + clean
                self.head = _window(combined, _HEAD_BYTES, _HEAD_LINES)
                rest = combined[len(self.head) :]
            pending = self.tail + rest
            if not self.omitted:
                self.tail = _window(pending, _TAIL_BYTES, _TAIL_LINES, tail=True)
                if self.tail == pending:
                    continue
                self.omitted = True
            self.tail = _window(
                pending, _OMITTED_TAIL_BYTES, _OMITTED_TAIL_LINES, tail=True
            )
            cut = len(pending) - len(self.tail)
            if cut and pending[cut - 1] != "\n":
                # Inspect a whole evicted line before a byte cut can erase its prefix.
                _, _, complete = self.tail.partition("\n")
                if complete:
                    self.tail = complete
                cut = len(pending) - len(complete)
            for evicted in pending[:cut].splitlines():
                if len(self.failures) == _EXCERPT_LINES:
                    break
                if _FAILURE.match(evicted):
                    self.failures.append(_window(evicted, _EXCERPT_LINE_BYTES, 1))

    @property
    def text(self) -> str:
        if not self.head and not self.tail:
            return "[no check output]"
        if not self.omitted:
            return self.head + self.tail
        separator = "\n" if self.head and not self.head.endswith("\n") else ""
        excerpts = "".join(line + "\n" for line in self.failures)
        return self.head + separator + _MARKER + excerpts + self.tail

    def failure(self, evidence: "CheckEvidence") -> str:
        header = (
            "The check failed before producing JUnit output for "
            + ", ".join(evidence.missing)
            + ".\n\n"
            if evidence.exit and evidence.missing
            else ""
        )
        failures: list[str] = []
        if evidence.exit and isinstance(evidence.tests, dict):
            for test, counts in evidence.tests.items():
                if counts["failed"] <= 0:
                    continue
                if len(failures) == _EXCERPT_LINES:
                    failures.append("  ... more failing tests")
                    break
                name = _redact(
                    " ".join(_ESCAPE.sub("", test).splitlines()), self.values
                )
                excerpt = _window(name, _EXCERPT_LINE_BYTES, 1, tail=True)
                prefix = "…" if excerpt != name else ""
                detail = evidence.failure_details.get(test)
                failures.append(
                    f"- {prefix}{excerpt}" + (f"\n{detail}" if detail else "")
                )
        if failures:
            header += "Failing JUnit tests:\n" + "\n".join(failures) + "\n\n"
        if evidence.exit and (tool_errors := self.tool_errors.rstrip()):
            header = _window(
                header + tool_errors + "\n\n", _OUTPUT_BYTES, _OUTPUT_LINES
            )
            return header + _window(
                self.text,
                _OUTPUT_BYTES - len(header.encode("utf-8")),
                _OUTPUT_LINES - len(header.splitlines()),
                tail=True,
            )
        return _window(header + self.text, _OUTPUT_BYTES, _OUTPUT_LINES)


TestResult = Literal["passed", "failed", "skipped"]


class ReportUnreadable(ValueError):
    """The check's JUnit XML test report is not XML that Foreman can read. The message names the file."""


class TestCases(TypedDict):
    passed: int
    failed: int
    skipped: int


TestReport = dict[str, TestCases]


@dataclass(frozen=True)
class CheckEvidence:
    exit: int | TimedOut
    tests: TestReport | ReportUnreadable
    missing: list[str]
    has_errors: bool = False
    assertions_failed: frozenset[str] = frozenset()
    failure_details: dict[str, str] = field(default_factory=dict[str, str])

    def report(self) -> TestReport:
        if isinstance(self.tests, ReportUnreadable):
            raise self.tests
        return self.tests

    def passing_report(self) -> TestReport | None:
        if (
            self.exit
            or self.missing
            or self.has_errors
            or isinstance(self.tests, ReportUnreadable)
            or any(counts["failed"] for counts in self.tests.values())
        ):
            return None
        return self.tests


def _cases(
    element: ElementTree.Element, suites: tuple[str, ...] = ()
) -> Iterator[tuple[ElementTree.Element, tuple[str, ...]]]:
    if element.tag == "testcase":
        yield element, suites
    else:
        if element.tag == "testsuite":
            suites = (*suites, element.get("name", ""))
        for child in element:
            yield from _cases(child, suites)


def _assertion_failure(case: ElementTree.Element) -> bool:
    failure = case.find("failure")
    if failure is None:
        return False
    if failure.get("type") == "testCodeFailure":
        message = re.escape(failure.get("message", ""))
        return (
            re.match(
                rf"\s*\[Error \[ERR_TEST_FAILURE\]:\s*{message}\s*\]\s*\{{\s*"
                r"code: 'ERR_TEST_FAILURE',\s*failureType: 'testCodeFailure',\s*"
                r"cause: AssertionError \[ERR_ASSERTION\]:",
                failure.text or "",
            )
            is not None
        )
    return any(
        re.match(
            r"^(?:[\w.]*Assertion(?:Error|FailedError)|ERR_ASSERTION|assertion failed|assert)(?:$|[\s:])",
            text,
        )
        for text in (
            failure.get("type", ""),
            failure.get("message", ""),
            failure.text or "",
        )
    )


def check_reports(
    root: Path, reports: Sequence[str], invoke: Callable[[], int | TimedOut]
) -> CheckEvidence:
    """Remove generated reports, then read only the evidence left by this invocation."""
    root = root.resolve()
    paths = dict.fromkeys(reports)
    for report in paths:
        path = root / report
        if not path.parent.resolve().is_relative_to(root):
            raise ReportUnreadable(f"The test report {report} leaves the checkout.")
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise ReportUnreadable(
                f"Cannot remove the generated test report {report}: {exc}"
            ) from exc
    exit_code = invoke()
    found: TestReport = {}
    missing: list[str] = []
    has_errors = False
    assertions_failed: set[str] = set()
    failure_details: dict[str, str] = {}
    values = _credential_values() if exit_code else ()
    for report in paths:
        path = root / report
        if not path.resolve().is_relative_to(root):
            return CheckEvidence(
                exit_code,
                ReportUnreadable(f"The test report {report} leaves the checkout."),
                missing,
            )
        if not path.is_file():
            missing.append(report)
            continue
        try:
            tree = ElementTree.parse(path)
        except (OSError, ElementTree.ParseError) as exc:
            return CheckEvidence(
                exit_code,
                ReportUnreadable(f"Cannot read {report} as JUnit XML: {exc}"),
                missing,
            )
        has_errors |= next(tree.iter("error"), None) is not None
        for case, suites in _cases(tree.getroot()):
            file = case.get("file", "")
            relative = os.path.relpath(root / file, root) if file else ""
            test = json.dumps(
                [
                    relative,
                    list(suites),
                    case.get("classname", ""),
                    case.get("name", ""),
                ],
                ensure_ascii=False,
            )
            counts = found.setdefault(test, {"passed": 0, "failed": 0, "skipped": 0})
            failure = case.find("failure")
            result: TestResult = (
                "failed"
                if failure is not None or case.find("error") is not None
                else "skipped"
                if case.find("skipped") is not None
                else "passed"
            )
            counts[result] += 1
            if (
                exit_code
                and failure is not None
                and test not in failure_details
                and len(failure_details) < _EXCERPT_LINES
            ):
                if detail := (failure.text or "").strip("\n \t") or failure.get(
                    "message"
                ):
                    clean = _redact(_normalize(detail), values)
                    failure_details[test] = _window(
                        clean, _DETAIL_BYTES, _DETAIL_LINES
                    ).rstrip()
            if _assertion_failure(case):
                assertions_failed.add(test)
    return CheckEvidence(
        exit_code,
        found,
        missing,
        has_errors,
        frozenset(assertions_failed),
        failure_details,
    )


def canonical_test_id(test: str) -> str:
    try:
        return json.dumps(json.loads(test), ensure_ascii=False)
    except json.JSONDecodeError:
        return test


def test_file_matches(test: str, path: str) -> bool:
    """Match JUnit's file attribute or a pytest xUnit2 module name."""
    try:
        parts: object = json.loads(test)
    except json.JSONDecodeError:
        return False
    if not is_list(parts) or len(parts) != 4:
        return False
    file, _, classname, _ = parts
    if file:
        return file == path
    if not path.endswith(".py") or not isinstance(classname, str):
        return False
    module = path.removesuffix(".py").split("/")
    return any(
        ".".join(module[start:]) in (classname, classname.rpartition(".")[0])
        for start in range(len(module))
    )
