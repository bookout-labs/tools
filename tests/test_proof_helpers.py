"""Exercise the proof helpers without installed tools, network access, or a browser."""

import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
import unittest

from foreman.proof_helpers import (
    DEFAULT_WCAG_TAGS,
    PINNED_PROOF_HELPERS,
    HelperStatus,
    run_ast_grep,
    run_axe,
    run_schemathesis,
)


_SCHEMA = "openapi.yaml"
_BASE_URL = "http://example.test"
_AXE_PACKAGES = {
    "@axe-core/playwright": "4.11.1",
    "axe-core": "4.11.1",
    "playwright": "/node_modules/playwright/index.js",
}
_AST_MATCH = {
    "file": "src/code.py",
    "text": "old(1)",
    "replacement": "new(1)",
    "range": {
        "byteOffset": {"start": 12, "end": 18},
        "start": {"line": 1, "column": 0},
        "end": {"line": 1, "column": 6},
    },
    "replacementOffsets": {"start": 12, "end": 18},
}


class FakeTools:
    def __init__(self, cwd: Path, *responses: tuple[int, str, str]) -> None:
        self.cwd = cwd
        self.responses = iter(responses)
        self.commands: list[tuple[str, ...]] = []
        self.report: Path | None = None
        self.junit: str | None = None

    def run(self, argv: tuple[str, ...], cwd: Path) -> CompletedProcess[str]:
        if cwd != self.cwd:
            raise AssertionError(f"Expected {self.cwd}, got {cwd}.")
        self.commands.append(argv)
        if "--report-junit-path" in argv:
            self.report = Path(argv[argv.index("--report-junit-path") + 1])
            if self.junit is not None:
                self.report.write_text(self.junit, encoding="utf-8")
        try:
            returncode, stdout, stderr = next(self.responses)
        except StopIteration:
            raise AssertionError(f"Unexpected tool call {argv}.") from None
        return CompletedProcess(argv, returncode, stdout, stderr)


def _lookup(name: str) -> str | None:
    return f"/tools/{name}" if name in ("schemathesis", "node", "sg") else None


def _packages(**overrides: str | None) -> tuple[int, str, str]:
    return 0, json.dumps(_AXE_PACKAGES | overrides), ""


def _junit(*cases: str) -> str:
    return (
        '<testsuites><testsuite name="schemathesis">'
        + "".join(cases)
        + "</testsuite></testsuites>"
    )


class ProofHelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cwd = Path(self.enterContext(TemporaryDirectory()))

    def _schemathesis(
        self, tools: FakeTools, schema: str | Path = Path(_SCHEMA), *, lookup=_lookup
    ):
        return run_schemathesis(
            schema, _BASE_URL, cwd=self.cwd, run=tools.run, lookup=lookup
        )

    def _axe(
        self,
        tools: FakeTools,
        *targets: str,
        tags=DEFAULT_WCAG_TAGS,
        lookup=_lookup,
        allow_redirects: bool = False,
    ):
        return run_axe(
            targets,
            base_url=_BASE_URL,
            cwd=self.cwd,
            tags=tags,
            run=tools.run,
            lookup=lookup,
            allow_redirects=allow_redirects,
        )

    def _rewrite(
        self,
        tools: FakeTools,
        *,
        apply: bool = False,
        lookup=_lookup,
        rewrite: str = "new($A)",
    ):
        return run_ast_grep(
            "old($A)",
            rewrite,
            "python",
            (Path("src"), "-extra.py"),
            cwd=self.cwd,
            apply=apply,
            run=tools.run,
            lookup=lookup,
        )

    def test_versions_are_pinned(self) -> None:
        self.assertEqual(
            {key: spec.version for key, spec in PINNED_PROOF_HELPERS.items()},
            {"schemathesis": "4.7.2", "axe_core": "4.11.1", "ast_grep": "0.40.5"},
        )
        self.assertEqual(
            PINNED_PROOF_HELPERS["axe_core"].dependencies, (("axe-core", "4.11.1"),)
        )

    def test_missing_executable_stops_without_running_commands(self) -> None:
        tools = FakeTools(self.cwd)

        def unavailable(_name: str) -> None:
            return None

        for invoke, name, version in (
            (
                lambda: self._schemathesis(tools, lookup=unavailable),
                "schemathesis",
                "4.7.2",
            ),
            (
                lambda: self._axe(tools, "/", lookup=unavailable),
                "@axe-core/playwright",
                "4.11.1",
            ),
            (lambda: self._rewrite(tools, lookup=unavailable), "ast-grep", "0.40.5"),
        ):
            with self.subTest(name=name):
                result = invoke()
                self.assertEqual(result.status, "missing")
                self.assertIn(name, result.message)
                self.assertIn(version, result.message)
                self.assertIn("install", result.message)
        self.assertEqual(tools.commands, [])

    def test_cli_version_stops_before_proof_or_rewrite(self) -> None:
        for banner, name, version, invoke in (
            (
                "schemathesis, version 14.7.2",
                "schemathesis",
                "4.7.2",
                self._schemathesis,
            ),
            ("ast-grep 0.40.50", "ast-grep", "0.40.5", self._rewrite),
            ("sg 0.40.5", "ast-grep", "0.40.5", self._rewrite),
        ):
            with self.subTest(banner=banner):
                tools = FakeTools(self.cwd, (0, banner, ""))
                result = invoke(tools)
                self.assertEqual(result.status, HelperStatus.VERSION_MISMATCH)
                self.assertIn(version, result.message)
                self.assertIn(banner, result.message)
                self.assertIn("install", result.message)
                self.assertEqual(
                    tools.commands,
                    [
                        (
                            f"/tools/{name if name == 'schemathesis' else 'sg'}",
                            "--version",
                        )
                    ],
                )

    def test_axe_requires_adapter_core_and_playwright(self) -> None:
        for package, version, observed, expected in (
            ("@axe-core/playwright", "4.11.1", None, HelperStatus.MISSING),
            (
                "@axe-core/playwright",
                "4.11.1",
                "4.11.10",
                HelperStatus.VERSION_MISMATCH,
            ),
            ("axe-core", "4.11.1", None, HelperStatus.MISSING),
            ("axe-core", "4.11.1", "4.11.2", HelperStatus.VERSION_MISMATCH),
            ("playwright", "4.11.1", None, HelperStatus.MISSING),
        ):
            with self.subTest(package=package, observed=observed):
                tools = FakeTools(self.cwd, _packages(**{package: observed}))
                result = self._axe(tools, "/")
                self.assertEqual(result.status, expected)
                self.assertIn(package.lower(), result.message.lower())
                self.assertIn(version, result.message)
                self.assertIn("npm install", result.message)
                self.assertEqual(len(tools.commands), 1)

    def test_schemathesis_passes_and_reads_a_fresh_junit_report(self) -> None:
        tools = FakeTools(
            self.cwd, (0, "schemathesis, version 4.7.2", ""), (0, "1 passed", "")
        )
        tools.junit = _junit('<testcase name="GET /items"/>')
        result = self._schemathesis(tools)

        self.assertEqual((result.status, result.findings), (HelperStatus.PASSED, ()))
        argv = tools.commands[1]
        self.assertEqual(argv[:4], ("/tools/schemathesis", "run", "--url", _BASE_URL))
        self.assertEqual(argv[argv.index("--seed") + 1], "1")
        self.assertEqual(argv[argv.index("--workers") + 1], "1")
        self.assertEqual(argv[argv.index("--mode") + 1], "positive")
        self.assertEqual(argv[argv.index("--report") + 1], "junit")
        self.assertEqual(argv[-2:], ("--", _SCHEMA))
        assert tools.report is not None
        self.assertTrue(tools.report.is_relative_to(self.cwd.resolve()))
        self.assertFalse(tools.report.exists())

    def test_schemathesis_reports_openapi_violations(self) -> None:
        tools = FakeTools(
            self.cwd, (0, "schemathesis, version 4.7.2", ""), (1, "1 failure", "")
        )
        tools.junit = _junit(
            '<testcase name="GET /items"><failure message="Unexpected status">Expected 200 but got 404</failure>'
            '<failure message="Missing header"/></testcase>',
            '<testcase name="GET /count"><failure message="Expected an integer"/></testcase>',
        )
        result = self._schemathesis(tools, "http://example.test/openapi.json")

        self.assertEqual(result.status, HelperStatus.FAILED)
        self.assertEqual(
            [
                (finding.rule, finding.location, finding.message)
                for finding in result.findings
            ],
            [
                (
                    "openapi_conformance",
                    "GET /items",
                    "Unexpected status\nExpected 200 but got 404",
                ),
                ("openapi_conformance", "GET /items", "Missing header"),
                ("openapi_conformance", "GET /count", "Expected an integer"),
            ],
        )
        self.assertEqual(tools.commands[1][-1], "http://example.test/openapi.json")

    def test_schemathesis_errors_keep_findings_already_observed(self) -> None:
        tools = FakeTools(self.cwd, (0, "schemathesis, version 4.7.2", ""), (1, "", ""))
        tools.junit = _junit(
            '<testcase name="GET /items"><failure message="Schema violation"/></testcase>',
            '<testcase name="GET /count"><error>Connection refused</error></testcase>',
        )
        result = self._schemathesis(tools)
        self.assertEqual(result.status, HelperStatus.ERROR)
        self.assertIn("Connection refused", result.message)
        self.assertEqual(result.findings[0].message, "Schema violation")

    def test_schemathesis_cannot_pass_without_evidence(self) -> None:
        for report, exit_code, stderr, message in (
            (None, 2, "Invalid schema", "Invalid schema"),
            ("<testsuites>", 0, "", "no element found"),
            (_junit(), 0, "", "ran no OpenAPI cases"),
            (
                _junit('<testcase name="GET /items"><skipped/></testcase>'),
                0,
                "",
                "ran no OpenAPI cases",
            ),
            (
                _junit('<testcase name="GET /items"/>'),
                1,
                "Unexpected runner error",
                "Unexpected runner error",
            ),
        ):
            with self.subTest(report=report):
                tools = FakeTools(
                    self.cwd,
                    (0, "schemathesis, version 4.7.2", ""),
                    (exit_code, "", stderr),
                )
                tools.junit = report
                result = self._schemathesis(tools)
                self.assertEqual(result.status, HelperStatus.ERROR)
                self.assertIn(message, result.message)

    def test_axe_passes_after_all_routes_are_audited(self) -> None:
        urls = [_BASE_URL + "/about", "https://example.net/"]
        report = json.dumps(
            [{"url": url, "final_url": url, "violations": []} for url in urls]
        )
        tools = FakeTools(self.cwd, _packages(), (0, report, ""))
        result = self._axe(tools, "/about", "https://example.net/", tags=("wcag22aa",))

        self.assertEqual((result.status, result.findings), (HelperStatus.PASSED, ()))
        node, flag, script, separator, urls_arg, tags_arg, redirects_arg = (
            tools.commands[1]
        )
        self.assertEqual((node, flag, separator), ("/tools/node", "--eval", "--"))
        self.assertIn("new AxeBuilder({ page }).withTags(tags).analyze()", script)
        self.assertEqual(json.loads(urls_arg), urls)
        self.assertEqual(json.loads(tags_arg), ["wcag22aa"])
        self.assertFalse(json.loads(redirects_arg))

    def test_axe_reports_dashboard_redirecting_to_login(self) -> None:
        dashboard, login = _BASE_URL + "/dashboard", _BASE_URL + "/login"
        report = json.dumps(
            [{"url": dashboard, "final_url": login, "violations": None}]
        )
        tools = FakeTools(self.cwd, _packages(), (0, report, ""))
        result = self._axe(tools, "/dashboard")

        self.assertEqual(result.status, HelperStatus.FAILED)
        (finding,) = result.findings
        self.assertEqual(
            (finding.rule, finding.location), ("unexpected_redirect", dashboard)
        )
        self.assertIn(dashboard, finding.message)
        self.assertIn(login, finding.message)

    def test_axe_reports_violations_at_an_allowed_redirect_destination(self) -> None:
        dashboard, login = _BASE_URL + "/dashboard", _BASE_URL + "/login"
        violations = [
            {
                "id": "label",
                "impact": None,
                "help": "Inputs must have labels",
                "nodes": [],
            }
        ]
        report = json.dumps(
            [{"url": dashboard, "final_url": login, "violations": violations}]
        )
        tools = FakeTools(self.cwd, _packages(), (0, report, ""))
        result = self._axe(tools, "/dashboard", allow_redirects=True)

        self.assertEqual(result.status, HelperStatus.FAILED)
        (finding,) = result.findings
        self.assertEqual((finding.rule, finding.location), ("label", login))
        self.assertTrue(json.loads(tools.commands[1][-1]))

    def test_axe_reports_violations_with_nodes(self) -> None:
        violations = [
            {
                "id": "image-alt",
                "impact": "critical",
                "help": "Images must have alternate text",
                "nodes": [{"target": ["#frame", ["#host", "img"]], "html": "<img>"}],
            },
            {
                "id": "label",
                "impact": None,
                "help": "Inputs must have labels",
                "nodes": [],
            },
        ]
        report = json.dumps(
            [
                {
                    "url": _BASE_URL + "/",
                    "final_url": _BASE_URL + "/",
                    "violations": violations,
                }
            ]
        )
        tools = FakeTools(self.cwd, _packages(), (0, report, ""))
        result = self._axe(tools, "/")

        self.assertEqual(result.status, HelperStatus.FAILED)
        image, label = result.findings
        self.assertEqual(
            (image.rule, image.location, image.impact, image.message),
            (
                "image-alt",
                _BASE_URL + "/",
                "critical",
                "Images must have alternate text",
            ),
        )
        self.assertEqual(
            (image.nodes[0].target, image.nodes[0].html),
            (("#frame", ("#host", "img")), "<img>"),
        )
        self.assertEqual((label.rule, label.impact, label.nodes), ("label", None, ()))

    def test_axe_distinguishes_tool_error_and_bad_report_from_clean_audit(self) -> None:
        for response, message in (
            (
                (1, "", "Browser executable does not exist"),
                "Browser executable does not exist",
            ),
            ((1, "", "Unknown axe tags: wcagtypo"), "Unknown axe tags"),
            ((0, "not JSON", ""), "Invalid JSON"),
            ((0, "[]", ""), "does not cover"),
            (
                (
                    0,
                    json.dumps(
                        [{"url": _BASE_URL + "/", "final_url": _BASE_URL + "/"}]
                    ),
                    "",
                ),
                "violations",
            ),
        ):
            with self.subTest(response=response):
                tools = FakeTools(self.cwd, _packages(), response)
                result = self._axe(tools, "/")
                self.assertEqual(result.status, HelperStatus.ERROR)
                self.assertIn(message, result.message)

    def test_axe_rejects_empty_inputs_and_package_probe_errors(self) -> None:
        for targets, response, message in (
            ((), _packages(), "Provide HTTP(S)"),
            (("file:///checkout",), _packages(), "Provide HTTP(S)"),
            (("/",), (1, "", "Node loader failed"), "Node loader failed"),
            (("/",), (0, "{}", ""), "@axe-core/playwright"),
        ):
            with self.subTest(targets=targets, response=response):
                tools = FakeTools(self.cwd, response)
                result = self._axe(tools, *targets)
                self.assertEqual(result.status, HelperStatus.ERROR)
                self.assertIn(message, result.message)
                self.assertEqual(len(tools.commands), 1)

    def test_ast_grep_defaults_to_a_json_preview_with_sorted_matches(self) -> None:
        later = _AST_MATCH | {"file": "src/z.py"}
        tools = FakeTools(
            self.cwd,
            (0, "ast-grep 0.40.5", ""),
            (0, json.dumps([later, _AST_MATCH]), ""),
        )
        result = self._rewrite(tools)

        self.assertEqual((result.status, result.applied), (HelperStatus.PASSED, False))
        first, second = result.matches
        self.assertEqual((first.file, second.file), ("src/code.py", "src/z.py"))
        self.assertEqual((first.text, first.replacement), ("old(1)", "new(1)"))
        self.assertEqual(
            (first.range.start.line, first.range.start.column, first.range.end.column),
            (1, 0, 6),
        )
        self.assertEqual(
            (first.replacement_offsets.start, first.replacement_offsets.end), (12, 18)
        )
        self.assertEqual(
            tools.commands,
            [
                ("/tools/sg", "--version"),
                (
                    "/tools/sg",
                    "run",
                    "--pattern=old($A)",
                    "--rewrite=new($A)",
                    "--lang=python",
                    "--json=compact",
                    "--",
                    "src",
                    "-extra.py",
                ),
            ],
        )

    def test_ast_grep_apply_returns_the_preview_and_requests_a_write(self) -> None:
        deletion = _AST_MATCH | {"replacement": ""}
        tools = FakeTools(
            self.cwd,
            (0, "ast-grep 0.40.5", ""),
            (0, json.dumps([deletion]), ""),
            (0, "", "Applied 1 changes"),
        )
        result = self._rewrite(tools, apply=True, rewrite="")

        self.assertEqual((result.status, result.applied), (HelperStatus.PASSED, True))
        self.assertEqual(result.matches[0].replacement, "")
        self.assertIn("--json=compact", tools.commands[1])
        self.assertEqual(
            tools.commands[2],
            (
                "/tools/sg",
                "run",
                "--pattern=old($A)",
                "--rewrite=",
                "--lang=python",
                "--update-all",
                "--",
                "src",
                "-extra.py",
            ),
        )

    def test_ast_grep_no_matches_is_a_successful_noop(self) -> None:
        tools = FakeTools(self.cwd, (0, "ast-grep 0.40.5", ""), (1, "[]", ""))
        result = self._rewrite(tools, apply=True)
        self.assertEqual(
            (result.status, result.matches, result.applied),
            (HelperStatus.PASSED, (), False),
        )
        self.assertEqual(len(tools.commands), 2)

    def test_ast_grep_rejects_nested_matches_before_writing(self) -> None:
        outer = _AST_MATCH | {
            "text": "old(old(1))",
            "replacement": "new(old(1))",
            "range": {
                "byteOffset": {"start": 0, "end": 11},
                "start": {"line": 0, "column": 0},
                "end": {"line": 0, "column": 11},
            },
            "replacementOffsets": {"start": 0, "end": 11},
        }
        inner = _AST_MATCH | {
            "range": {
                "byteOffset": {"start": 4, "end": 10},
                "start": {"line": 0, "column": 4},
                "end": {"line": 0, "column": 10},
            },
            "replacementOffsets": {"start": 4, "end": 10},
        }
        preview = (0, json.dumps([inner, outer]), "")
        result = self._rewrite(FakeTools(self.cwd, (0, "ast-grep 0.40.5", ""), preview))
        self.assertEqual((result.status, result.applied), (HelperStatus.PASSED, False))

        tools = FakeTools(self.cwd, (0, "ast-grep 0.40.5", ""), preview)
        result = self._rewrite(tools, apply=True)
        self.assertEqual((result.status, result.applied), (HelperStatus.FAILED, False))
        self.assertEqual(
            [match.text for match in result.matches], ["old(old(1))", "old(1)"]
        )
        for detail in ("src/code.py", "old(old(1))", "old(1)", "overlap"):
            self.assertIn(detail, result.message)
        self.assertEqual(len(tools.commands), 2)

    def test_ast_grep_rejects_bad_preview_and_reports_apply_errors(self) -> None:
        for responses, message, retained in (
            (((2, "", "Unknown language"),), "Unknown language", 0),
            (((1, "[]", "ERROR: absent.py: No such file"),), "No such file", 0),
            (((0, "[{}]", ""),), "replacement", 0),
            (((0, "[]", ""),), "exit disagrees", 0),
            (
                ((0, json.dumps([_AST_MATCH]), ""), (2, "", "Permission denied")),
                "Permission denied",
                1,
            ),
        ):
            with self.subTest(responses=responses):
                tools = FakeTools(self.cwd, (0, "ast-grep 0.40.5", ""), *responses)
                result = self._rewrite(tools, apply=True)
                self.assertEqual(
                    (result.status, result.applied), (HelperStatus.ERROR, False)
                )
                self.assertEqual(len(result.matches), retained)
                self.assertIn(message, result.message)

    def test_process_timeout_returns_error(self) -> None:
        def timeout(argv: tuple[str, ...], _cwd: Path) -> CompletedProcess[str]:
            raise TimeoutExpired(argv, 10)

        result = run_schemathesis(
            _SCHEMA, _BASE_URL, cwd=self.cwd, run=timeout, lookup=_lookup
        )
        self.assertEqual(result.status, HelperStatus.ERROR)
        self.assertIn("timed out", result.message)


if __name__ == "__main__":
    unittest.main()
