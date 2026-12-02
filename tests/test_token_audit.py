import tests

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic_core import to_jsonable_python

from foreman.config import load_config
from foreman.delivery import LiveRun, compile_delivery
from foreman.dry_run import DryRun
from foreman.state import (
    ChecksState,
    PlanState,
    ReviewState,
    RunState,
    SCHEMA_VERSION,
    checkpoint_serializer,
)
from foreman.token_audit import main
from foreman.worker import PromptTestSelection, assignment


class TokenAuditTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def report(self, *args):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(list(args)), 0)
        return out.getvalue()

    def test_rendered_prompt_sizes_are_deterministic_utf8_totals(self):
        fixture = self.root / "prompts.json"
        fixture.write_text(
            json.dumps(
                [
                    {
                        "stage": "review",
                        "state": {},
                        "instruction": "Review.",
                        "kept": "/run",
                    },
                    {"stage": "triage", "state": {}, "instruction": "Read café 🐈."},
                    {"stage": "triage", "state": {}, "instruction": "Read."},
                ]
            )
        )
        rendered = self.report("prompts", str(fixture))
        self.assertEqual(rendered, self.report("prompts", str(fixture)))
        report = json.loads(rendered)
        self.assertEqual(
            report["stages"],
            {
                "review": {
                    "prompt_bytes": 385,
                    "estimated_text_tokens": 96.25,
                    "prompts_measured": 1,
                },
                "triage": {
                    "prompt_bytes": 509,
                    "estimated_text_tokens": 127.25,
                    "prompts_measured": 2,
                },
            },
        )
        self.assertEqual(
            report["total"],
            {
                "prompt_bytes": 894,
                "estimated_text_tokens": 223.5,
                "prompts_measured": 3,
            },
        )

    def test_json_replay_preserves_live_review_test_selection(self):
        changed = json.dumps(["tests/test_changed.py", ["suite"], "", "test_changed"])
        named = json.dumps(["tests/test_legacy.py", ["suite"], "", "test_removed"])
        unchanged = json.dumps(["tests/test_other.py", ["suite"], "", "test_unchanged"])
        passed = {"passed": 1, "failed": 0, "skipped": 0}
        state = {
            "checks": ChecksState(
                base_tests=dict.fromkeys((changed, named, unchanged), passed)
            ),
            "plan": PlanState(),
            "review_test_selection": PromptTestSelection(
                frozenset({named}), frozenset({"tests/test_changed.py"})
            ),
        }
        live = assignment("review", state, "Review.", None)
        delivered = json.loads(live.split("Delivery state:\n")[1])
        self.assertEqual(
            delivered["checks"]["base_tests"], {changed: passed, named: passed}
        )

        fixture = self.root / "prompts.json"
        fixture.write_text(
            json.dumps(
                [
                    {
                        "stage": "review",
                        "state": to_jsonable_python(state),
                        "instruction": "Review.",
                    }
                ]
            )
        )
        report = json.loads(self.report("prompts", str(fixture)))
        self.assertEqual(
            report["stages"]["review"]["prompt_bytes"], len(live.encode("utf-8"))
        )

    def test_saved_ledger_deduplicates_ids_and_keeps_partial_usage_visible(self):
        checkpoint = self.root / "checkpoint.sqlite3"
        model = "gpt-6.2-sol-high"
        usage = {
            "input": 10,
            "output": 8,
            "cache_creation": 2,
            "cache_read": 30,
            "cost_usd": None,
        }
        triage = {
            "stage": "triage",
            "model": model,
            "outcome": "ran",
            "commit": "a" * 40,
            "attempt_id": "recorded",
            "methods": [],
            "usage": usage,
            "prompt_bytes": 123,
        }
        review = {
            **triage,
            "stage": "review",
            "outcome": "interrupted",
            "attempt_id": "interrupted",
            "usage": None,
            "prompt_bytes": None,
            "work_charge": 999,
            "detail": "Private diagnostic",
        }
        missing = {
            **review,
            "outcome": "cli_missing",
            "attempt_id": "missing",
            "prompt_bytes": 16,
            "model": None,
        }
        with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
            saver.serde = checkpoint_serializer()
            inert = DryRun()
            graph = compile_delivery(
                lambda *_: self.fail("Measurement must never launch a worker"),
                load_config(),
                run=LiveRun(inert, inert),
                checkpointer=saver,
            )
            graph.update_state(
                {"configurable": {"thread_id": "a/b#8"}},
                {
                    "schema_version": SCHEMA_VERSION,
                    "run": RunState(
                        repo="A/B", issue=8, request="Private request", release="b" * 40
                    ),
                    "plan": PlanState(),
                    "review": ReviewState(),
                    "checks": ChecksState(verified_head="c" * 40),
                    "stop": "answered",
                    "attempts": [triage, review, triage, missing],
                },
                as_node="research",
            )
        before = checkpoint.read_bytes()
        args = (
            "saved",
            "--checkpoint",
            str(checkpoint),
            "--repo",
            "A/B",
            "--issue",
            "8",
        )
        rendered = self.report(*args)
        self.assertEqual(rendered, self.report(*args))
        self.assertEqual(checkpoint.read_bytes(), before)
        report = json.loads(rendered)
        self.assertEqual(report["issue"], "a/b#8")
        self.assertEqual(report["stop"], "answered")
        self.assertEqual(report["release"], "b" * 40)
        self.assertEqual(report["checked_head"], "c" * 40)
        self.assertEqual(
            [row["attempt_id"] for row in report["attempts"]],
            ["recorded", "interrupted", "missing"],
        )
        self.assertEqual(
            report["total"],
            {
                "attempts": 3,
                "paid_attempts": 2,
                "prompt_bytes": 139,
                "estimated_text_tokens": 34.75,
                "prompts_measured": 2,
                "known_work_tokens": 20,
                "known_raw_tokens": 50,
                "unknown_work_attempts": 1,
                "unknown_raw_attempts": 1,
                "usage": {
                    key: {"known_tokens": value, "attempts_measured": 1}
                    for key, value in usage.items()
                    if key != "cost_usd"
                },
            },
        )
        self.assertEqual(report["stages"]["review"]["prompt_bytes"], 16)
        self.assertEqual(report["stages"]["review"]["unknown_work_attempts"], 1)
        self.assertEqual(report["stages"]["triage"]["models"][0]["model"], model)
        self.assertEqual(report["stages"]["triage"]["known_work_tokens"], 20)
        for private in ("Private", "999", "work_charge"):
            self.assertNotIn(private, rendered)
