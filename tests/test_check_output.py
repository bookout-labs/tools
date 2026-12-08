import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from foreman.check_output import (
    CheckEvidence,
    CheckOutput,
    ReportUnreadable,
    check_reports,
)
from foreman.redaction import redact
from tests import unittest


class CheckOutputTest(unittest.TestCase):
    def test_node_v26_junit_distinguishes_assertions_from_aborts(self):
        report = Path(__file__).with_name("fixtures") / "node-v26-junit.xml"
        root = Path(self.enterContext(TemporaryDirectory()))

        def run_check():
            (root / "junit.xml").write_bytes(report.read_bytes())
            return 1

        evidence = check_reports(root, ["junit.xml"], run_check)
        cases = evidence.report()
        self.assertEqual(
            {json.loads(test)[3]: counts["failed"] for test, counts in cases.items()},
            {
                "equal": 1,
                "deep": 1,
                "reference": 1,
                "type": 1,
                "/workspace/loader.mjs": 1,
                "/workspace/syntax.mjs": 1,
            },
        )
        self.assertEqual(
            {json.loads(test)[3] for test in evidence.assertions_failed},
            {"equal", "deep"},
        )

    def test_real_junit_diff_survives_noisy_command_output(self):
        report = Path(__file__).with_name("fixtures") / "node-v26-junit.xml"
        root = Path(self.enterContext(TemporaryDirectory()))
        output = CheckOutput()

        def run_check():
            output("warn Biome CSS duplicate selector\n" * 45)
            output("✖ deep\n" + "ok - passing test\n" * 200)
            (root / "junit.xml").write_bytes(report.read_bytes())
            return 1

        evidence = check_reports(root, ["junit.xml"], run_check)
        displayed = output.failure(evidence)
        self.assertIn("+ actual - expected\n\n  {\n+   x: 1\n-   x: 2", displayed)
        self.assertIn("AssertionError [ERR_ASSERTION]", displayed)
        self.assertLess(
            displayed.index("+ actual - expected"), displayed.index("warn Biome")
        )
        self.assertLessEqual(len(displayed.encode()), 8191)
        self.assertLessEqual(len(displayed.splitlines()), 127)

    def test_window_and_normalization(self):
        for chunks in (
            [""],
            ["α" * 10000],
            ["head\n", "middle\n" * 400, "tail\n"],
            ["\x1b[31merror\x1b[0m\r\nnext\rlast"],
            ["\udcff"],
            [
                "a" + sep + "b" + sep
                for sep in (
                    "\r\n",
                    "\r",
                    "\v",
                    "\f",
                    "\x1c",
                    "\x1d",
                    "\x1e",
                    "\x85",
                    "\u2028",
                    "\u2029",
                )
            ]
            * 200,
        ):
            with self.subTest(chunks=len(chunks)):
                logged = []
                output = CheckOutput(logged.append)
                for chunk in chunks:
                    output(chunk)
                    self.assertLessEqual(
                        len((output.head + output.tail).encode()), 8192
                    )
                text = output.text
                self.assertLessEqual(len(text.encode()), 8191)
                self.assertLessEqual(len(text.splitlines()), 127)
                self.assertEqual(logged, chunks)
                self.assertNotIn("\x1b", text)
                self.assertNotIn("\r", text)
        self.assertEqual(CheckOutput().text, "[no check output]")
        output = CheckOutput()
        output("start\n" + "noise\n" * 400 + "end\n")
        self.assertTrue(output.text.startswith("start\n"))
        self.assertTrue(output.text.endswith("end\n"))
        self.assertIn("output omitted", output.text)

    def test_omitted_middle_preserves_redacted_failures_within_output_cap(self):
        token = "ghp_" + "a" * 36
        failures = [
            f"not ok 1 - permission denied for {token}",
            "FAIL test/accounts.test.ts",
            "FAILED tests/test_accounts.py::test_permission",
            "✖ tenant lookup",
            "    AssertionError: wrong role",
            "src/accounts.ts(1,2): error TS2322: incompatible role",
            "Error: bad account",
            "Traceback (most recent call last):",
        ]
        for passing in ("ok 2 - passing\n", "ok 2 - passing " + "α " * 200 + "\n"):
            with self.subTest(line_bytes=len(passing.encode())):
                output = CheckOutput()
                output("check started\n" + passing * 110)
                output("warning: report mentions Error: elsewhere\n")
                output("\n".join(failures) + "\n")
                output(passing * 110 + "# pass 110\n# fail 0\n")

                self.assertTrue(output.text.startswith("check started\n"))
                self.assertIn("[... output omitted ...]", output.text)
                self.assertTrue(output.text.endswith("# pass 110\n# fail 0\n"))
                for failure in failures:
                    self.assertIn(
                        failure.replace(token, "[redacted:GitHub Token]"), output.text
                    )
                self.assertNotIn(token, output.text)
                self.assertNotIn("warning: report mentions", output.text)
                self.assertLessEqual(len(output.text.encode()), 8191)
                self.assertLessEqual(len(output.text.splitlines()), 127)

    def test_byte_window_keeps_the_failure_when_it_evicts_part_of_a_line(self):
        output = CheckOutput()
        output("ok 1 - setup\n" * 32)
        failure = "not ok 2 - role is missing\n"
        output(failure)
        output("ok 3 - " + "x" * 6111 + "\n")
        output("ok 4 - unrelated\n" * 120)
        self.assertIn(failure, output.text)
        self.assertTrue(output.text.endswith("ok 4 - unrelated\n"))

    def test_compiler_error_and_continuation_take_priority_over_passing_output(self):
        output = CheckOutput()
        output("warn Biome CSS duplicate selector\n" * 45)
        output("✖ unrelated tool banner\n" * 12)
        output("src/list.ts(5,3): error TS2322: Type 'string' is not assignable.\n")
        output("  The expected type comes from property 'id'.\n")
        output("ok - unrelated passing test\n" * 300)
        displayed = output.failure(CheckEvidence(2, {}, ["out/junit.xml"]))
        self.assertTrue(
            displayed.startswith(
                "The check failed before producing JUnit output for out/junit.xml.\n\n"
                "src/list.ts(5,3): error TS2322: Type 'string' is not assignable.\n"
                "  The expected type comes from property 'id'.\n\n"
            )
        )

    def test_passing_negative_test_error_does_not_hide_format_failure(self):
        output = CheckOutput()
        passing = "ok - passing test " + "α" * 40 + "\n"
        output(passing * 150)
        output("Error: boom\nok - rejects bad input\n")
        output(passing * 150)
        failure = (
            "format ━━━━━━━━━━━\n  × Formatter would have printed different content.\n"
        )
        output(failure)

        displayed = output.failure(CheckEvidence(1, {}, []))
        self.assertIn(failure, displayed)
        self.assertTrue(displayed.startswith("Error: boom\n"))
        self.assertLessEqual(len(displayed.encode()), 8191)
        self.assertLessEqual(len(displayed.splitlines()), 127)

    def test_full_redaction_precedes_clipping(self):
        secrets = [
            "ghp_" + "a" * 100,
            "unlabelledcanary",
            "bearercanary",
            "YmFzaWNjYW5hcnk=",
            "KEYBODY",
            "cachedcanary",
        ]
        with (
            patch.dict("os.environ", {"GH_TOKEN": secrets[1]}),
            patch(
                "foreman.check_output.credentials.known_values",
                return_value=(secrets[5],),
            ),
        ):
            output = CheckOutput()
        for line in [
            "x" * 2000 + secrets[0] + "\n",
            secrets[1] + "\n",
            secrets[5] + "\n",
            "Authorization: Bearer " + secrets[2] + "\n",
            "Authorization: Basic " + secrets[3] + "\n",
            "-----BEGIN RSA PRIVATE KEY-----\n",
            "KEYBODY\n",
            "-----END RSA PRIVATE KEY-----\n",
        ]:
            output(line)
        for secret in secrets:
            self.assertNotIn(secret, output.text)
        self.assertIn("redacted", output.text)

    def test_failing_junit_summary_is_bounded_and_redacted(self):
        token = "ghp_" + "a" * 36
        nested_path = "accounts/" * 40 + "account.ts"
        cases = {
            f'["{nested_path}", ["accounts"], "AccountTest", "rejects expired credentials {token}"]': {
                "passed": 1,
                "failed": 1,
                "skipped": 0,
            },
            "accepts valid credentials": {"passed": 1, "failed": 0, "skipped": 0},
            **{
                f"failed case {index}: " + "α" * 1000: {
                    "passed": 0,
                    "failed": 1,
                    "skipped": 0,
                }
                for index in range(30)
            },
        }
        output = CheckOutput()
        output("Only the passing sub-suite reported to stdout.\n")
        formatted = output.failure(CheckEvidence(1, cases, []))
        summary, diagnostics = formatted.split("\n\n", 1)
        self.assertIn("rejects expired credentials [redacted:GitHub Token]", summary)
        self.assertIn("more failing tests", summary)
        self.assertLessEqual(len(summary.encode()), 2048)
        self.assertNotIn(token, summary)
        self.assertNotIn("accepts valid credentials", summary)
        self.assertNotIn("failed case 29", summary)
        self.assertEqual(diagnostics, output.text)
        for evidence in (
            CheckEvidence(0, cases, []),
            CheckEvidence(1, {}, []),
            CheckEvidence(1, ReportUnreadable("no report"), []),
        ):
            self.assertEqual(output.failure(evidence), output.text)

    def test_private_key_framing_preserves_diagnostics(self):
        for block in (
            "-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\nDEK-Info: synthetic\n\nKEYBODY\n-----END RSA PRIVATE KEY----- trailing secret\n",
            "PuTTY-User-Key-File-2: ssh-rsa\nComment: key-END 2026\nPrivate-Lines: 1\nKEYBODY\n\n",
            "-----BEGIN OPENSSH PRIVATE KEY-----\n\nKEYBODY\n-----END WRONG PRIVATE KEY-----\n-----END OPENSSH PRIVATE KEY-----\n",
        ):
            with self.subTest(block=block.splitlines()[0]):
                output = CheckOutput()
                for line in (
                    block + "AssertionError: failed\n- actual\n+ expected\n"
                ).splitlines(keepends=True):
                    output(line)
                self.assertEqual(
                    output.text,
                    redact(block + "AssertionError: failed\n- actual\n+ expected\n"),
                )
                self.assertEqual(
                    output.text,
                    "[redacted:Private Key]\n"
                    + ("\n" if block.startswith("PuTTY") else "")
                    + "AssertionError: failed\n- actual\n+ expected\n",
                )
        for mention in (
            "Explain BEGIN PRIVATE KEY in the docs",
            "[redacted:Private Key]",
        ):
            output = CheckOutput()
            output(f"AssertionError: {mention} != expected\n- actual\n+ expected\n")
            self.assertTrue(output.text.endswith("\n- actual\n+ expected\n"))
