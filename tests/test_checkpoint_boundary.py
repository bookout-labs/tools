"""Shared owner contracts across persistence, transport, and suspension."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import get_type_hints
from unittest.mock import patch

from langgraph.checkpoint.sqlite import SqliteSaver
from pydantic import BaseModel

from container_double import container_route
from foreman.config import ModelSpec, load_config
from foreman.delivery import LiveRun, compile_delivery
from foreman.dry_run import DryRun, ScriptHandler
from foreman.outcomes import Halt
from foreman.runner import run_live_delivery
from foreman.stages import STAGES
from foreman.state import (
    SCHEMA_VERSION,
    CheckpointVersionError,
    DeliveryGraphState,
    PlanState,
    ReviewState,
    checkpoint_serializer,
    require_schema_version,
)
from foreman.worker import CliWorker, assignment
from owner_contract import COUNTERS, OWNERS, assert_channels, historical_channels
from test_runner import worker_reply
from tests import unittest


class CheckpointBoundaryTests(unittest.TestCase):
    def test_old_checkpoint_is_refused_before_validation_or_execution(self):
        with TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "old.sqlite"
            shutil.copyfile(
                Path(__file__).parent / "fixtures/state/before-move.sqlite", checkpoint
            )
            for version in (
                None,
                *range(SCHEMA_VERSION),
                SCHEMA_VERSION + 1,
                True,
                "1",
                str(SCHEMA_VERSION),
            ):
                with self.subTest(version=version):
                    with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
                        saver.serde = checkpoint_serializer()
                        saved = saver.get_tuple(
                            {"configurable": {"thread_id": "before-move"}}
                        )
                        values = saved.checkpoint["channel_values"]
                        values.clear()
                        values.update(historical_channels(version))
                        saver.put(
                            {
                                "configurable": {
                                    "thread_id": "a/b#8",
                                    "checkpoint_ns": "",
                                }
                            },
                            saved.checkpoint,
                            saved.metadata,
                            {},
                        )
                    before = checkpoint.read_bytes()
                    with (
                        patch("foreman.runner.compile_delivery") as compile_graph,
                        patch("foreman.runner.checkpoint_state") as validate,
                        patch("foreman.runner.load_config") as config,
                        patch(
                            "foreman.runner.require_schema_version",
                            wraps=require_schema_version,
                        ) as refuse,
                    ):
                        with self.assertRaises(CheckpointVersionError) as raised:
                            run_live_delivery(
                                repo="a/b",
                                issue=8,
                                checkpoint=checkpoint,
                                dispatcher=ScriptHandler(),
                                run=LiveRun(DryRun(), DryRun()),
                            )
                        self.assertIn(
                            "The run saved for a/b#8 was written by",
                            str(raised.exception),
                        )
                        if version is not None and (
                            type(version) is not int or version > SCHEMA_VERSION
                        ):
                            self.assertIn(
                                "written by another Foreman release",
                                str(raised.exception),
                            )
                        if version is None:
                            self.assertIn(
                                "schema_version missing", str(raised.exception)
                            )
                        refuse.assert_called_once()
                        self.assertEqual(refuse.call_args.args[0], values)
                        stored_version = refuse.call_args.args[0].get("schema_version")
                        self.assertEqual(stored_version, version)
                        self.assertIs(type(stored_version), type(version))
                        compile_graph.assert_not_called()
                        validate.assert_not_called()
                        config.assert_not_called()
                    self.assertEqual(checkpoint.read_bytes(), before)

    def test_full_owner_channels_round_trip(self):
        model_channels = {
            name
            for name, hint in get_type_hints(DeliveryGraphState).items()
            if isinstance(hint, type) and issubclass(hint, BaseModel)
        }
        self.assertEqual({owner.name for owner in OWNERS}, model_channels)
        serde = checkpoint_serializer()
        values = {owner.name: owner.value for owner in OWNERS}
        from foreman.stage_output import HumanPrompt

        with self.assertNoLogs("langgraph.checkpoint.serde.jsonplus", level="WARNING"):
            for owner in OWNERS:
                with self.subTest(owner=owner.name):
                    for field, info in type(owner.value).model_fields.items():
                        if not info.is_required():
                            self.assertNotEqual(
                                getattr(owner.value, field),
                                info.get_default(call_default_factory=True),
                                field,
                            )
                    self.assertEqual(
                        serde.loads_typed(serde.dumps_typed(owner.value)), owner.value
                    )
            self.assertIs(
                serde.loads_typed(serde.dumps_typed(Halt.budget_exceeded)),
                Halt.budget_exceeded,
            )
        with self.assertLogs("langgraph.checkpoint.serde.jsonplus", level="WARNING"):
            self.assertNotIsInstance(
                serde.loads_typed(
                    serde.dumps_typed(HumanPrompt(stage="triage", question="Which?"))
                ),
                HumanPrompt,
            )
        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "owners.sqlite")
            config = {"configurable": {"thread_id": "owners"}}
            with SqliteSaver.from_conn_string(path) as saver:
                saver.serde = serde
                graph = compile_delivery(
                    ScriptHandler(),
                    load_config(),
                    run=LiveRun(DryRun(), DryRun()),
                    checkpointer=saver,
                )
                graph.update_state(
                    config,
                    {**values, "schema_version": SCHEMA_VERSION},
                    as_node="research",
                )
            with SqliteSaver.from_conn_string(path) as saver:
                saver.serde = serde
                restored = saver.get(config)["channel_values"]
                assert_channels(self, restored, values)

            # Prompt projections have their own field tests. The stored owners above still round-trip in full.
            def given(node, prompt):
                state = json.loads(prompt.split("Delivery state:\n")[1])
                expected = set(STAGES[node].input_fields) & set(values)
                if node == "spec_check":
                    expected.add("human_answers")
                self.assertEqual(set(state), expected)
                if node not in {"spec_check", "verify", "review"}:
                    excluded_fields = {"run": {"model_orders", "review_family"}}
                    if node == "implement":
                        excluded_fields["verify"] = {"evidence_url"}
                        self.assertNotIn("evidence_url", state["verify"])
                    for name in state:
                        expected_owner = values[name].model_dump(
                            mode="json", exclude=excluded_fields.get(name)
                        )
                        if name == "checks" and node in {
                            "implement",
                            "implement_tests",
                            "implement_proof",
                        }:
                            expected_owner.update(
                                base_tests={},
                                base_test_totals={
                                    "passed": 1,
                                    "failed": 0,
                                    "skipped": 0,
                                },
                            )
                        self.assertEqual(state[name], expected_owner, name)
                elif node == "review":
                    self.assertEqual(
                        state["verify"],
                        values["verify"].model_dump(
                            mode="json",
                            include={
                                "tested_head",
                                "criteria",
                                "evidence_url",
                                "stale",
                            },
                        ),
                    )

            model = ModelSpec.parse("gpt-6.1-sol-high")
            for node in STAGES:
                with self.subTest(node=node):
                    given(node, assignment(node, restored, "Read.", None))

            def run(args, cwd, env):
                given("triage", args[-1])
                return worker_reply(args, {"triage": "plan"})

            result = CliWorker(
                Path(directory),
                run,
                scratch_root=Path(self.enterContext(TemporaryDirectory())),
                containers=container_route,
            )("triage", model, restored, "Read.")
            self.assertEqual(result.kind, "ran")
            self.assertEqual(
                {name for row in STAGES.values() for name in row.input_fields}
                & set(values),
                set(values) - {"lane_build", "merge", "start"},
            )

    def test_every_pause_survives_a_fresh_process(self):
        script = """
import tests
import json
from pathlib import Path
import sys
from langgraph.checkpoint.sqlite import SqliteSaver
from foreman.config import load_config
from foreman.delivery import LiveRun, compile_delivery
from foreman.dry_run import DryRun, ScriptHandler
from foreman.runner import checkpoint_state, snapshot_result
from foreman.state import checkpoint_serializer
from owner_contract import OWNERS

OWNERS_START = next(owner.value for owner in OWNERS if owner.name == "start")
path, phase, state_json, predecessor = sys.argv[1:]
config = {"configurable": {"thread_id": "pause"}}
script = ScriptHandler(triage="needs_human", spec_gate="needs_human")

def ask(node, model, state, instruction):
    # Every worker asks, so each stage pauses at its own gate.
    result = script(node, model, state, instruction)
    if node == "review":
        result.output["human_question"] = "Which?"
    return result

with SqliteSaver.from_conn_string(path) as saver:
    saver.serde = checkpoint_serializer()
    # The checkout sits at the owners' checked head on their branch.
    graph = compile_delivery(ask, load_config(),
                             run=LiveRun(DryRun(), DryRun(head="b" * 40, branch="8-change"), start=OWNERS_START), checkpointer=saver)
    if phase == "write":
        values = json.loads(state_json)
        for owner in OWNERS:
            if owner.name in values:
                values[owner.name] = type(owner.value).model_validate(values[owner.name])
        graph.update_state(config, values, as_node=predecessor)
        if predecessor != "merge":
            graph.invoke(None, config, durability="sync")
    saved = graph.get_state(config, subgraphs=True)
    assert checkpoint_state(saved.values) is not None
    expected = json.loads(state_json)
    for owner in OWNERS:
        if owner.name in expected:
            assert isinstance(saved.values[owner.name], type(owner.value))
            assert saved.values[owner.name].model_dump(mode="json") == expected[owner.name], owner.name
        else:
            assert owner.name not in saved.values
    print(json.dumps({"values": saved.values, "next": saved.next,
                      "interrupts": [item.value for item in saved.interrupts],
                      "result": snapshot_result(saved)}, sort_keys=True, default=lambda value: value.model_dump(mode="json")))
"""
        cases = [
            ("triage", "__start__", {}),
            ("spec", "triage", {}),
            # Verify posted its evidence, so Review is next.
            ("review", "verify", {"stop": "posted"}),
        ]
        cases += [
            (code.value, "merge", {"halt": code.value, "stop": code.value})
            for code in Halt
        ]
        env = {
            **os.environ,
            "LANGGRAPH_STRICT_MSGPACK": "true",
            "PYTHONPATH": os.pathsep.join(
                [str(Path(__file__).parent), os.environ.get("PYTHONPATH", "")]
            ),
        }
        with TemporaryDirectory() as directory:
            for name, predecessor, extra in cases:
                with self.subTest(pause=name):
                    plan = next(owner.value for owner in OWNERS if owner.name == "plan")
                    state = {
                        "schema_version": SCHEMA_VERSION,
                        **{owner.name: owner.value for owner in OWNERS},
                        "steps": [name],
                        "human_question": "Which?",
                        "halt_detail": "Waiting.",
                        "attempts": [
                            {
                                "stage": "triage",
                                "model": "gpt",
                                "commit": "a" * 40,
                                "methods": [],
                                "outcome": "ran",
                                "usage": {
                                    "input": 1,
                                    "output": 2,
                                    "cache_read": 0,
                                    "cache_creation": 0,
                                    "cost_usd": None,
                                },
                            }
                        ],
                        **extra,
                    }
                    if name == "spec":
                        plan = PlanState(
                            triage="plan", issue_kind="parent", work_kind="feature"
                        )
                    elif name == "triage":
                        plan = plan.model_copy(update={"triage": ""})
                    elif name == "review":
                        # The checked head has no review yet, so the reviewer runs and asks.
                        state["review"] = ReviewState()
                        state.pop("lane_build")
                        state["models_used"] = {"implement": "gpt-6.1-sol-high"}
                    state["plan"] = plan
                    checkpoint = str(Path(directory) / f"{name}.sqlite")
                    outputs = []
                    for phase in ("write", "read"):
                        process = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                script,
                                checkpoint,
                                phase,
                                json.dumps(
                                    state,
                                    default=lambda value: value.model_dump(mode="json"),
                                ),
                                predecessor,
                            ],
                            text=True,
                            capture_output=True,
                            env=env,
                            check=False,
                        )
                        self.assertEqual(process.returncode, 0, process.stderr)
                        self.assertEqual(process.stderr, "")
                        outputs.append(json.loads(process.stdout))
                    self.assertEqual(*outputs)
                    if predecessor != "merge":
                        self.assertEqual(
                            len(outputs[1]["interrupts"]),
                            1,
                            outputs[1]["result"].get("halt_detail"),
                        )
                        payload = outputs[1]["interrupts"][0]
                        self.assertEqual(
                            payload.get("stage", payload.get("reason")),
                            "worker_unavailable" if name == "quota" else name,
                        )

    def test_caps_survive_fresh_process_resume(self):
        from skill_fixture import fixture_pin

        script = r"""
import tests
import json
from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import patch
from foreman.adapters import Outcome
from foreman.config import SkillPin, load_config
from foreman.delivery import LiveRun
from foreman.dry_run import ScriptHandler, SCRIPTED_USAGE
from foreman.runner import run_live_delivery
from foreman.workspace import WorktreeState
from owner_contract import COUNTERS
from publication_fixture import proof_command
from test_runner import FakeGitHub, FakeWorkspace, BRANCH, SLICE, slice_body

root, pin, stage, phase = sys.argv[1:]
root = Path(root)
_, owner, field, cap_halt = next(row for row in COUNTERS if row[0] == stage)
baseline = {"check": "failed_checks_at_start", "spec": "spec_rejections_at_start", "review": "review_round_offset"}[stage]
workspace = FakeWorkspace(root, check="check")
workspace.current = WorktreeState(workspace.current.head, True, BRANCH)
forge = FakeGitHub(["Ready"] if stage == "spec" else ["slice", "Ready"])
ready_id = {"pause": 1, "resume": 2, "renew": 3, "duplicate": 3}[phase]
forge.ready_event_id = lambda *_: ready_id
handler = ScriptHandler(reviews=["changes"] * 3, slices=[SLICE])
calls = []
def count(state):
    value = getattr(state[owner], field)
    return len(value) if stage == "review" else value

def worker(node, model, state, instruction):
    if phase == "pause" and count(state) >= 1:
        return Outcome("quota", usage=SCRIPTED_USAGE)
    calls.append(node)
    if node == "implement":
        workspace.current = WorktreeState(workspace.current.head, False, workspace.current.branch)
    result = handler(node, model, state, instruction)
    if stage == "spec" and node == "spec":
        result.output["slices"] = [result.output["slices"][0]] * 2
        result.output["spec"] += f" {count(state)}"
    return result

config = replace(load_config(), pstack=SkillPin.model_validate_json(pin), matt_skills=SkillPin.model_validate_json(pin).model_copy(update={"directory": "skills"}))
with patch("foreman.runner.load_config", return_value=config), patch.object(
    # The check passes on the clean base, as prepare's check at the base requires, and fails on every candidate. The scripted
    # review demonstration, exit 1, fails as it would in the container.
    workspace, "_run_prepared", side_effect=lambda command, seconds, log: 1 if (stage == "check" and command == proof_command("check") and not workspace.current.clean)
    or command == "exit 1" else 0,
):
    result = run_live_delivery(repo="Example/Engine", issue=8,
        checkpoint=root / "run.sqlite", run=LiveRun(forge, workspace), dispatcher=worker)
assert result["stop"] == ("worker_unavailable" if phase == "pause" else cap_halt), result.get("halt_detail")
assert result["start"].ready_event_id == ready_id
assert not any(key in result for key in ("review_rounds", "verify_failures", "spec_failures"))
print(json.dumps({"count": count(result), "baseline": getattr(result["start"], baseline),
                  "calls": calls, "steps": result["steps"]}))
"""
        env = {
            **os.environ,
            "LANGGRAPH_STRICT_MSGPACK": "true",
            "PYTHONPATH": os.pathsep.join(
                [str(Path(__file__).parent), os.environ.get("PYTHONPATH", "")]
            ),
        }
        cap = load_config().max_review_rounds
        with TemporaryDirectory() as directory:
            root = Path(directory)
            pin = fixture_pin(root / "skills")
            for stage, _, _, _ in COUNTERS:
                with self.subTest(cap=stage):
                    workspace = root / stage
                    workspace.mkdir()
                    results = []
                    for phase in ("pause", "resume", "renew", "duplicate"):
                        process = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                script,
                                str(workspace),
                                pin.model_dump_json(),
                                stage,
                                phase,
                            ],
                            capture_output=True,
                            text=True,
                            env=env,
                        )
                        self.assertEqual(process.returncode, 0, process.stderr)
                        results.append(json.loads(process.stdout))
                    self.assertEqual(
                        [result["count"] for result in results],
                        [1, cap, 2 * cap, 2 * cap],
                    )
                    self.assertEqual(
                        [result["baseline"] for result in results], [0, 0, cap, cap]
                    )
                    self.assertEqual(results[3]["calls"], [])
                    self.assertEqual(results[2]["steps"], results[3]["steps"])
