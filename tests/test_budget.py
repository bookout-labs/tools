import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langgraph.checkpoint.sqlite import SqliteSaver

from foreman.adapters import Call, ExecRoute, Outcome, Usage
from foreman.adapters.claude import ClaudeAdapter
from foreman.adapters.codex import CodexAdapter
from foreman.budget import (
    attempt_cost_usd,
    budget_stop,
    reservation_with_known_charges,
    total_spend,
)
from foreman.cli import run_exit_code
from foreman.config import ModelSpec
from foreman.delivery import LiveRun, compile_delivery
from foreman.dry_run import ScriptHandler
from foreman.report import run_report
from foreman.runner import checkpoint_state
from foreman.stage_output import AttemptRecord
from foreman.state import (
    SCHEMA_VERSION,
    ChecksState,
    PlanState,
    ReviewState,
    RunState,
    StartSettings,
    checkpoint_serializer,
)
from foreman.usd import BudgetUsd, usd_text
from test_runner import EMPTY_SLICE, FakeGitHub, FakeWorkspace
from tests.skill_fixture import skill_fixture


class DollarBudgetTests(unittest.TestCase):
    def test_engine_batch_totals_from_saved_sol_and_neon_usage(self):
        # Canonical token buckets from the delivery-36 schema-53 attempt ledgers.
        for issue, sol, neon, exact, displayed in (
            (
                2063,
                (279535, 7202816, 0, 21474),
                (1220536, 10019330, 0, 116798),
                "8.41056910",
                "$8.41",
            ),
            (
                2064,
                (120700, 3125248, 0, 8618),
                (712142, 6617983, 0, 123442),
                "5.62085825",
                "$5.62",
            ),
            (
                2062,
                (419332, 9418752, 0, 31751),
                (2572558, 17196890, 0, 272484),
                "16.48251670",
                "$16.48",
            ),
        ):
            with self.subTest(issue=issue):
                attempts: list[AttemptRecord] = [
                    {
                        "stage": stage,
                        "model": model,
                        "commit": "",
                        "methods": [],
                        "outcome": "ran",
                        "usage": {
                            "input": counts[0],
                            "cache_read": counts[1],
                            "cache_creation": counts[2],
                            "output": counts[3],
                            "cost_usd": None,
                        },
                    }
                    for stage, model, counts in (
                        ("implement", "gpt-6.2-sol-high", sol),
                        ("verify", "gemini-4-neon-high", neon),
                    )
                ]
                self.assertEqual(total_spend(attempts), Decimal(exact))
                report = run_report(
                    {
                        "run": RunState(repo="Example/Engine", issue=issue),
                        "review": ReviewState(),
                        "plan": PlanState(),
                        "checks": ChecksState(check=""),
                        "attempts": attempts,
                    },
                    StartSettings(
                        human_login="owner", max_tokens=20_000_000, max_budget_usd="35"
                    ),
                )
                self.assertIn(f"Dollars: {displayed} of $35", report)
                if issue == 2063:
                    self.assertRegex(report, r"gpt-6\.2-sol-high .* \| \$1\.49 \|")
                    self.assertRegex(report, r"gemini-4-neon-high .* \| \$6\.92 \|")

    def test_cost_precedence_and_unpriceable_usage(self):
        attempt: AttemptRecord = {
            "stage": "triage",
            "model": "claude-opus-5-5-high",
            "commit": "",
            "methods": [],
            "outcome": "ran",
            "usage": None,
        }
        self.assertIsNone(attempt_cost_usd(attempt))
        usage = {
            "input": 1000,
            "cache_read": 2000,
            "cache_creation": 1000,
            "output": 100,
            "cost_usd": None,
        }
        self.assertEqual(
            attempt_cost_usd({**attempt, "usage": usage}), Decimal("0.0114")
        )
        native = {**attempt, "usage": {**usage, "cost_usd": 0.125}}
        self.assertEqual(attempt_cost_usd(native), Decimal("0.125"))
        self.assertEqual(
            attempt_cost_usd({**native, "dollar_charge": "0.75"}), Decimal("0.75")
        )
        for model in (
            "gpt-6.2-sol-high",
            "gemini-4-neon-high",
            "gpt-unpriced",
            "unknown",
        ):
            with self.subTest(model=model):
                self.assertIsNone(attempt_cost_usd({**attempt, "model": model}))
                for bucket in ("cache_read", "cache_creation"):
                    self.assertIsNone(
                        attempt_cost_usd(
                            {
                                **attempt,
                                "model": model,
                                "usage": {**usage, bucket: None},
                            }
                        )
                    )
        self.assertIsNone(
            attempt_cost_usd({**attempt, "model": "gpt-unpriced", "usage": usage})
        )
        self.assertEqual(
            attempt_cost_usd({**attempt, "outcome": "cli_missing"}), Decimal(0)
        )

    def test_unknown_cost_in_a_saved_ledger_cannot_renew_a_large_plan_budget(self):
        attempts: list[AttemptRecord] = [
            {
                "stage": "implement",
                "model": "gpt-6.2-sol-high",
                "commit": "",
                "methods": [],
                "outcome": "ran",
                "usage": {
                    "input": 100,
                    "output": 10,
                    "cache_read": None,
                    "cache_creation": 0,
                    "cost_usd": None,
                },
            }
        ]
        detail = budget_stop(1000, "3", attempts)
        self.assertIsNotNone(detail)
        self.assertFalse(reservation_with_known_charges(1000, "3", attempts, detail))

    def test_canonical_fixed_point_budget_text(self):
        for amount, expected in (
            ("1.50", "1.5"),
            ("100", "100"),
            ("0.1", "0.1"),
            ("0.0001", "0.0001"),
        ):
            with self.subTest(amount=amount):
                self.assertEqual(usd_text(BudgetUsd(Decimal(amount))), expected)
        for amount in ("0", "-1", "NaN", "Infinity"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                BudgetUsd(Decimal(amount))

    def test_only_claude_receives_the_optional_dollar_budget(self):
        directory = self.enterContext(TemporaryDirectory())
        call = Call(
            prompt="Do work",
            schema="{}",
            edit=True,
            temp_dir=Path(directory),
            route=ExecRoute("container-1", Path(directory), 1800),
        )
        budgeted = replace(call, budget_usd=BudgetUsd(Decimal("0.1")))
        claude = ClaudeAdapter(ModelSpec.parse("claude-opus-5-5-high"))
        argv = claude.command(budgeted)
        self.assertEqual(argv.count("--max-budget-usd"), 1)
        index = argv.index("--max-budget-usd")
        self.assertEqual(argv[index + 1], "0.1")
        self.assertEqual(argv[:index] + argv[index + 2 :], claude.command(call))
        codex = CodexAdapter(ModelSpec.parse("gpt-6.1-sol-high"))
        self.assertEqual(codex.command(budgeted), codex.command(call))

    def test_budget_stop_halts_without_fallback_output_or_publication(self):
        for stage in ("triage", "implement"):
            with (
                self.subTest(stage=stage),
                skill_fixture() as (config, scratch),
                TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                workspace, forge = FakeWorkspace(root), FakeGitHub()
                calls = []
                script = ScriptHandler()
                usage = Usage(
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                    input_tokens=7,
                    output_tokens=3,
                    total_cost_usd=0.1,
                )

                def handler(
                    node,
                    model,
                    state,
                    instruction,
                    *,
                    calls=calls,
                    root=root,
                    script=script,
                    stage=stage,
                    usage=usage,
                    workspace=workspace,
                ):
                    calls.append((node, model.name))
                    if node != stage:
                        return script(node, model, state, instruction)
                    if node == "implement":
                        (root / "partial.txt").write_text("unfinished edits\n")
                        workspace.current = replace(workspace.current, clean=False)
                    return Outcome("budget_exhausted", usage=usage)

                self.assertGreater(len(config.nodes[stage].models), 1)
                with (
                    patch.object(workspace, "commit", wraps=workspace.commit) as commit,
                    patch.object(workspace, "push", wraps=workspace.push) as push,
                    patch.object(
                        forge, "open_pull_request", wraps=forge.open_pull_request
                    ) as publish,
                ):
                    with SqliteSaver.from_conn_string(
                        str(root / "budget.sqlite")
                    ) as saver:
                        saver.serde = checkpoint_serializer()
                        invocation = {"configurable": {"thread_id": stage}}
                        graph = compile_delivery(
                            handler,
                            config,
                            run=LiveRun(
                                forge,
                                workspace,
                                start=StartSettings(
                                    human_login="fixture-owner",
                                    max_tokens=100,
                                    max_budget_usd="3",
                                ),
                            ),
                            scratch=scratch,
                            checkpointer=saver,
                        )
                        graph.invoke(
                            {
                                "review": ReviewState(),
                                "schema_version": SCHEMA_VERSION,
                                "run": RunState(
                                    repo="a/b",
                                    issue=8,
                                    base_branch="main",
                                    base_sha=workspace.current.head,
                                    request="x",
                                ),
                                "start": StartSettings(
                                    human_login="fixture-owner",
                                    max_tokens=100,
                                    max_budget_usd="3",
                                ),
                                "checks": ChecksState(check="exit 0"),
                                "steps": [],
                                "plan": PlanState(
                                    issue_kind="slice", slice=EMPTY_SLICE
                                ),
                            },
                            invocation,
                            durability="sync",
                        )
                        snapshot = graph.get_state(invocation)
                        state = checkpoint_state(snapshot.values)
                        self.assertEqual(snapshot.next, ())
                    commit.assert_not_called()
                    push.assert_not_called()
                    publish.assert_not_called()
                self.assertEqual(
                    [node for node, _ in calls],
                    ["triage"]
                    if stage == "triage"
                    else ["triage", "spec_check", "implement"],
                )
                self.assertEqual(calls[-1][1], config.nodes[stage].models[0].name)
                attempts = [
                    attempt
                    for attempt in state["attempts"]
                    if attempt["stage"] == stage
                ]
                self.assertEqual(len(attempts), 1)
                self.assertEqual(attempts[0]["outcome"], "budget_exhausted")
                self.assertEqual(
                    attempts[0]["usage"],
                    {
                        "input": 7,
                        "output": 3,
                        "cache_read": 0,
                        "cache_creation": 0,
                        "cost_usd": 0.1,
                    },
                )
                self.assertEqual(
                    (state["halt"], state["stop"]),
                    ("budget_exceeded", "budget_exceeded"),
                )
                self.assertIn("dollar", state["halt_detail"])
                self.assertEqual(run_exit_code(state), 75)
                self.assertFalse(getattr(state["plan"], stage)) if stage in {
                    "triage",
                    "spec",
                } else self.assertNotIn(stage, state)
                self.assertNotIn(stage, state.get("models_used", {}))
                self.assertNotIn("implement.commit", state["steps"])
                self.assertNotIn("implement.publish", state["steps"])
                self.assertEqual(forge.merge_calls, [])
                if stage == "implement":
                    self.assertEqual(
                        (root / "partial.txt").read_text(), "unfinished edits\n"
                    )
                    self.assertNotIn("implementation", state)
