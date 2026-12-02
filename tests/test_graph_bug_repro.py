"""Drive the registered graph with a local repository and a scripted worker."""

import tests  # noqa: F401

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest
from unittest.mock import patch

from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import JsonValue, ValidationError

from foreman.github import ForgeError
from foreman.graphs import GraphLoadError, load_graph
from foreman.graphs.bug_repro import command
from foreman.graphs.runtime import Invocation, SharedResult
from foreman.stage_output import load_stored_slice
from foreman.workspace import LiveWorkspace


REPORT = "The cart shows the same item twice."
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
TEST_PATH = "tests/test_cart.py"
FAILS = "self.assertEqual(cart(), ['apple'])"
PASSES = "self.assertEqual(cart(), ['apple', 'apple'])"
ERRORS = "raise RuntimeError('could not initialize test')"

CHECK = dedent("""\
    from pathlib import Path
    import sys
    import unittest
    from xml.etree import ElementTree as xml

    class Results(unittest.TestResult):
        def startTest(self, test):
            super().startTest(test)
            self.case = xml.SubElement(suite, 'testcase', name=test._testMethodName,
                                       classname=type(test).__module__ + '.' + type(test).__name__)

        def addFailure(self, test, err):
            super().addFailure(test, err)
            xml.SubElement(self.case, 'failure')

        def addError(self, test, err):
            super().addError(test, err)
            xml.SubElement(self.case, 'error')

    suite = xml.Element('testsuite', name='cart')
    sys.path.insert(0, str(Path.cwd()))
    result = unittest.defaultTestLoader.discover('tests').run(Results())
    xml.ElementTree(suite).write(Path('junit.xml'))
    raise SystemExit(0 if result.wasSuccessful() else 1)
""")


class BugReproTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_STATE_HOME": str(self.home),
                    "FOREMAN_MODELS": "claude-opus-5-5-high",
                },
            )
        )
        self.repo = self.home / "repo"
        self.repo.mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / ".foreman").mkdir()
        (self.repo / "cart.py").write_text(
            "def cart():\n    return ['apple', 'apple']\n"
        )
        (self.repo / "tests/test_base.py").write_text(
            dedent("""\
            import unittest
            from cart import cart

            class BaseTest(unittest.TestCase):
                def test_cart_is_nonempty(self):
                    self.assertTrue(cart())
        """)
        )
        (self.repo / ".foreman/check.py").write_text(CHECK)
        (self.repo / ".foreman/contract.yaml").write_text(
            dedent(f"""\
            check: {json.dumps(shlex.join([sys.executable, ".foreman/check.py"]))}
            image: test-image
            setup: []
            test_report: junit.xml
            verify_skill: .foreman/verify/SKILL.md
            secrets: []
            mutation: {{command: check, sample_cap: 1}}
            production_check: {{command: check, not_deployed_exit: 3, timeout_seconds: 60}}
        """)
        )
        self.git("init", "--quiet")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--quiet",
            "-m",
            "base",
        )
        self.base = self.git("rev-parse", "HEAD").strip()
        repo, base = self.repo, self.base

        def pin(workspace: LiveWorkspace, branch: str, **_: object) -> str:
            subprocess.run(
                ["git", "clone", "--quiet", str(repo), str(workspace.root)], check=True
            )
            return base

        self.validate_origin = self.enterContext(
            patch.object(LiveWorkspace, "validate_origin")
        )
        self.enterContext(
            patch.object(LiveWorkspace, "pin_base", autospec=True, side_effect=pin)
        )
        self.default_branch = self.enterContext(
            patch(
                "foreman.graphs.bug_repro.LiveForge.default_branch", return_value="main"
            )
        )
        self.ensure_label = self.enterContext(
            patch("foreman.graphs.bug_repro.LiveForge.ensure_label")
        )
        self.create_issue = self.enterContext(
            patch("foreman.graphs.bug_repro.LiveForge.create_issue", return_value=24)
        )
        self.prompts: list[str] = []
        self.source = self.draft_source(FAILS)
        self.path = TEST_PATH
        self.test_name = "test_one_item"

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, text=True, capture_output=True
        ).stdout

    @staticmethod
    def draft_source(assertion: str) -> str:
        return dedent(f"""\
            import unittest
            from cart import cart

            class CartTest(unittest.TestCase):
                def test_one_item(self):
                    {assertion}
        """)

    def worker(
        self, args: list[str], cwd: Path, env: Mapping[str, str]
    ) -> subprocess.CompletedProcess[str]:
        self.prompts.append(args[-1])
        self.assertEqual(args[0], "claude")
        self.assertEqual(cwd.name, "checkout")
        self.assertFalse((cwd / TEST_PATH).exists())
        envelope = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "modelUsage": {"claude-opus-5-5": {"inputTokens": 1, "outputTokens": 1}},
            "structured_output": {
                "test": {
                    "summary": "Cart duplicates items",
                    "path": self.path,
                    "source": self.source,
                    "test_name": self.test_name,
                },
            },
        }
        return subprocess.CompletedProcess(args, 0, json.dumps(envelope), "")

    def invoke(
        self, *, report: str = REPORT, publish: bool = False, dry_run: bool = False
    ) -> SharedResult:
        graph = load_graph("bug-repro")
        if graph is None:
            raise GraphLoadError("bug-repro did not load")
        invocation = Invocation(
            graph="bug-repro",
            repo="Example/Cart",
            worker_runner=self.worker,
            publish=publish,
            dry_run=dry_run,
        )
        return graph.run({"report": report}, invocation)

    def test_registry_and_default_run_yield_confirmed_issue_draft_without_writes(
        self,
    ) -> None:
        self.assertIs(load_graph("bug-repro"), command)
        result = self.invoke()
        self.assertEqual(result.status, "ok", result.detail)
        self.assertEqual(result.evidence["base"], self.base)
        self.assertIn("test_one_item", str(result.evidence["test_id"]))
        issue = result.evidence["issue"]
        assert isinstance(issue, dict)
        body = str(issue["body"])
        stored = load_stored_slice(body)
        self.assertEqual(stored.title, issue["title"])
        self.assertEqual(stored.work_kind, "bug_fix")
        self.assertEqual(stored.files, [TEST_PATH])
        self.assertEqual(
            [criterion.proof.kind for criterion in stored.criteria], ["test"]
        )
        self.assertIn(TEST_PATH, body)
        self.assertIn(FAILS, body)
        self.assertIn(self.base, body)
        self.assertNotIn("issue_number", result.evidence)
        self.assertFalse((self.repo / TEST_PATH).exists())
        self.ensure_label.assert_not_called()
        self.create_issue.assert_not_called()

    def test_scrub_precedes_all_worker_calls_and_publication_and_checkpointing(
        self,
    ) -> None:
        result = self.invoke(report=f"{REPORT}\nAuthorization: {TOKEN}", publish=True)
        self.assertEqual(result.status, "ok", result.detail)
        self.assertEqual(result.evidence["issue_number"], 24)
        self.assertEqual(len(self.prompts), 1)
        self.assertIn(REPORT, self.prompts[0])
        self.assertIn("[redacted:GitHub Token]", self.prompts[0])
        self.assertNotIn(TOKEN, self.prompts[0])
        self.ensure_label.assert_called_once_with("Example/Cart", "slice", "ededed")
        self.create_issue.assert_called_once()
        repo, title, body, labels = self.create_issue.call_args.args
        self.assertEqual(
            (repo, title, labels),
            ("Example/Cart", "Fix regression: Cart duplicates items", ["slice"]),
        )
        self.assertIn("[redacted:GitHub Token]", body)
        self.assertNotIn(TOKEN, body)
        self.assertEqual(result.evidence["issue"], {"title": title, "body": body})
        directory = self.home / "foreman" / "shared" / "bug-repro" / result.run_id
        checkpoint = directory / "checkpoint.sqlite3"
        self.assertEqual(list(directory.iterdir()), [checkpoint])
        self.assertNotIn(TOKEN.encode(), checkpoint.read_bytes())
        with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
            stored = saver.get_tuple({"configurable": {"thread_id": result.run_id}})
            assert stored is not None
            draft = stored.checkpoint["channel_values"]["draft"]
        self.assertEqual(
            draft,
            {
                "summary": "Cart duplicates items",
                "path": TEST_PATH,
                "test_name": "test_one_item",
                "source": self.source,
            },
        )
        self.assertFalse((self.home / "foreman" / "checkpoints.sqlite3").exists())

    def test_passing_test_and_execution_error_never_publish(self) -> None:
        for assertion, status, reason in (
            (PASSES, "no_change", "repro_did_not_fail"),
            (ERRORS, "stopped", "check_error"),
        ):
            with self.subTest(assertion=assertion):
                self.source = self.draft_source(assertion)
                result = self.invoke(publish=True)
                self.assertEqual(
                    (result.status, result.reason), (status, reason), result.detail
                )
                self.assertEqual(result.evidence, {})
        self.create_issue.assert_not_called()

    def test_failure_for_a_different_test_never_publishes(self) -> None:
        self.test_name = "test_different_item"
        result = self.invoke(publish=True)
        self.assertEqual((result.status, result.reason), ("stopped", "check_error"))
        self.create_issue.assert_not_called()

    def test_draft_cannot_replace_a_base_file(self) -> None:
        self.path = "tests/test_base.py"
        result = self.invoke(publish=True)
        self.assertEqual((result.status, result.reason), ("stopped", "invalid_test"))
        self.create_issue.assert_not_called()

    def test_publication_failure_keeps_the_confirmed_draft(self) -> None:
        self.create_issue.side_effect = ForgeError("GitHub is unavailable")
        result = self.invoke(publish=True)
        self.assertEqual(
            (result.status, result.reason), ("blocked", "publication_failed")
        )
        self.assertIn("issue", result.evidence)
        self.assertNotIn("issue_number", result.evidence)

    def test_explicit_dry_run_validates_without_service_calls_or_checkpoints(
        self,
    ) -> None:
        invocation = Invocation(
            graph="bug-repro",
            repo="Example/Cart",
            worker_runner=self.worker,
            dry_run=True,
        )
        invalid: tuple[dict[str, JsonValue], ...] = (
            {},
            {"report": " "},
            {"report": 24},
            {"report": REPORT, "unexpected": True},
        )
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                command.run(raw, invocation)
        self.assertEqual(self.invoke(dry_run=True).status, "ok")
        self.assertEqual(self.prompts, [])
        self.validate_origin.assert_not_called()
        self.default_branch.assert_not_called()
        self.create_issue.assert_not_called()
        self.assertFalse((self.home / "foreman").exists())
