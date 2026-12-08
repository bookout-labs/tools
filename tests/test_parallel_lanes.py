"""Checkpointed lane execution and its exact parent publication."""

import hmac
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, get_ident
from unittest import TestCase
from unittest.mock import Mock, patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

import test_lane_workspace
from foreman.accept import Accepted
from foreman.adapters import Outcome
from foreman.budget import budget_stop, reservation_with_known_charges, total_spend
from foreman.check_output import CheckEvidence
from foreman.config import load_config
from foreman.contract import CONTRACT_PATH, parse_contract
from foreman.delivery import LiveRun, compile_delivery
from foreman.dispatch import DispatchRun
from foreman.dry_run import SCRIPTED_USAGE, DryRun, ScriptHandler
from foreman.lane_questions import lane_questions
from foreman.lane_steps import lane_steps
from foreman.lane_wave import LaneSteps, prepare_wave, resume_lane_build, run_wave
from foreman.lane_workspace import LaneWorkspace, NoChangeProof
from foreman.lanes import BuildLane, Integration, LanePlan, LaneSlice
from foreman.outcomes import Halt
from foreman.receiver import receive
from foreman.redaction import redact, register_public_run_ids
from foreman.replay_rig import ReplayRig
from foreman.report import run_report
from foreman.runner import (
    CheckpointRuns,
    IssueLocked,
    _reported_heads,
    calls_under_way,
    issue_lock,
    run_live_delivery,
    saved_run,
)
from foreman.skill_rules import SkillMissing
from foreman.stage_output import (
    LARGE_PLAN_TRACE,
    ImplementOutput,
    spec_digest,
)
from foreman.state import (
    SCHEMA_VERSION,
    ChecksState,
    DeliveryState,
    LaneBuild,
    LaneCursor,
    LaneNext,
    PlanState,
    ReviewState,
    RunState,
    SliceProof,
    StartSettings,
    TraceCursor,
    WorkState,
    checkpoint_serializer,
)
from foreman.steps import StageRun, implement
from foreman.worker import AttemptJournal, WorkerResult, worker_lock
from foreman.workspace import (
    ContainerUnavailable,
    LargePlan,
    LiveWorkspace,
    WorkspaceError,
)
from publication_fixture import TEST_REPORT, VERIFY_SKILL_PATH, contract_text
from test_runner import FakeGitHub, comment
from tests.skill_fixture import skill_fixture

PLAN = LanePlan(
    tuple(
        BuildLane(name, (LaneSlice(name, (f"{name}.txt",), number),), ())
        for number, name in enumerate(("alpha", "beta", "gamma"), 11)
    ),
    Integration(None, (), None),
)
CLAUDE = "claude-opus-5-5-high"
GPT = "gpt-6.2-sol-high"


FIXTURE = {
    "issue": "bookout-labs/tools#7",
    "events": [{"label": "Ready"}],
    "image": "scripted-replay",
    "timeout_seconds": 60,
    "observations": ["implement.lane_wave"],
    "replay": str(Path(VERIFY_SKILL_PATH).with_name("replay.py")),
}
TRACE_ROW = {
    "stage": "implement",
    "step": "lane_wave",
    "occurrence": 1,
    "citation": "proof.md:1",
    "inputs": "{}",
    "result": "lanes_advanced",
    "saved_fields": "{}",
    "effects": "{}",
    "next_step": "prepare",
    "stand_in": {
        "result": "lanes_advanced",
        "saved_fields": '{"lane_build":{"wave":[]}}',
        "effects": "{}",
    },
    "gap": None,
}
LAST_ROW = {
    **TRACE_ROW,
    "occurrence": 2,
    "next_step": None,
    "stand_in": {"result": "lanes_advanced", "saved_fields": "{}", "effects": "{}"},
}
TRACE_DRAFT = {
    "final_result": "The parent combines the lane tips.",
    "rows": [TRACE_ROW, LAST_ROW],
    "human_question": None,
}
CHECKED_TRACE = {
    "final_result": TRACE_DRAFT["final_result"],
    "rows": [{**TRACE_ROW, "saved_fields": '{"lane_build":{"wave":[]}}'}, LAST_ROW],
}
TRACE_CHECK = {
    "checked_trace": CHECKED_TRACE,
    "corrections": [
        {
            "stage": "implement",
            "step": "lane_wave",
            "occurrence": 1,
            "expectation": "The saved wave is empty.",
            "citation": "proof.md:1",
        },
        {
            "stage": "implement",
            "step": "lane_wave",
            "occurrence": 2,
            "expectation": None,
            "citation": "proof.md:1",
        },
    ],
    "human_question": None,
}


def scripted_trace(stage):
    return Outcome(
        "ran",
        TRACE_DRAFT if stage == "trace_write" else TRACE_CHECK,
        usage=SCRIPTED_USAGE,
    )


def state_for(lanes=PLAN, *, base="a" * 40):
    spec = ScriptHandler().slice
    return {
        "run": RunState(
            repo="test/repo",
            issue=7,
            base_branch="main",
            base_sha=base,
            request=f"Build\n\nlarge plan {base} plan.yaml",
        ),
        "plan": PlanState(
            batch_issues=[item.issue for lane in lanes.lanes for item in lane.slices],
            slices=[
                {**spec, "title": item.title, "files": list(item.files)}
                for lane in lanes.lanes
                for item in lane.slices
            ],
        ),
        "review": ReviewState(review_run_id="test-run"),
        "checks": ChecksState(),
    }


def applied(state, update):
    return {
        **state,
        **update,
        "attempts": [*state.get("attempts", []), *update.get("attempts", [])],
    }


class WaveTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {"FOREMAN_MAX_ACTIVE_LANES": "2", "XDG_RUNTIME_DIR": str(self.root)},
            )
        )
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(connection.close)
        self.journal = AttemptJournal(connection)
        self.calls = []
        self.advanced = []
        self.worker = lambda lane, caller: Outcome(
            "ran", {"lane": lane}, usage=SCRIPTED_USAGE
        )
        self.workspaces = {
            lane.id: DryRun(root=self.root / lane.id, branch=lane.id, head="a" * 40)
            for lane in PLAN.lanes
        }
        self.models = {lane.id: CLAUDE for lane in PLAN.lanes}
        self.start = StartSettings(
            max_tokens=11, max_budget_usd="0.03", human_login="owner"
        )
        self.dry = DryRun()
        self.run = StageRun(
            self.dry, self.dry, None, 3, Mock(), Mock(), start=self.start
        )
        self.steps = LaneSteps(
            self.dispatch,
            self.advance,
            Mock(side_effect=AssertionError("unexpected Prepare")),
        )

    def dispatch(self, lane, caller, stage):
        workspace = self.workspaces[lane.id]

        def handle(stage, model, projected, prompt):
            self.calls.append((lane.id, projected["dispatch_plan"]["budget_usd"]))
            return self.worker(lane.id, projected)

        return DispatchRun(
            handle,
            workspace,
            self.journal,
            "skills",
            True,
            lambda: {
                "models": [self.models[lane.id]],
                "target": None,
                "instruction": "",
                "methods": [],
                "scope": None,
            },
            lambda plan, model, output: None,
            self.start,
            caller["work"].owned,
        )

    def advance(self, lane, state, cursor, result):
        self.advanced.append(lane.id)
        if cursor.next.step == "commit":
            return cursor.model_copy(update={"next": LaneNext(step="publish")})
        payload = result.get("output", {}) if result else {}
        return cursor.model_copy(
            update={
                "next": LaneNext(slice=0 if payload.get("question") else 1),
                "question": payload.get("question", ""),
                "dispatch": {},
            }
        )

    def state(self, **steps):
        return {
            **state_for(),
            "lane_build": LaneBuild(
                cursors={
                    lane.id: LaneCursor(
                        next=LaneNext(step=steps.get(lane.id, "edit")),
                        work=WorkState(branch=lane.id, attempt_head="a" * 40),
                    )
                    for lane in PLAN.lanes
                }
            ),
        }

    def prepare(self, state):
        return applied(state, prepare_wave(state, self.run, PLAN, self.steps))

    def execute(self, state):
        return applied(state, run_wave(state, self.run, PLAN, self.steps))

    def test_prepare_resumes_an_empty_saved_run_id_for_single_slice_and_lanes(self):
        base = "a" * 40
        saver = self.enterContext(
            SqliteSaver.from_conn_string(str(self.root / "prepare.sqlite"))
        )
        saver.serde = checkpoint_serializer()
        for plan in (None, PLAN):
            with self.subTest(lanes=plan is not None):
                state = {**state_for(base=base), "review": ReviewState()}
                workspace = DryRun(head=base, root=self.root)
                run = replace(
                    self.run,
                    workspace=workspace,
                    for_lane=lambda branch, lane: self.run,
                    dispatch=lambda stage, caller, owned, workspace=workspace: replace(
                        self.dispatch(PLAN.lanes[0], caller, stage),
                        workspace=workspace,
                        edits=False,
                    ),
                )
                if plan is None:
                    state["run"] = state["run"].model_copy(update={"request": "Build"})
                    state["plan"] = PlanState(
                        issue_kind="slice", slice=ScriptHandler().slice
                    )
                with (
                    patch("foreman.steps.implement.pinned_lanes", return_value=plan),
                    patch.object(LargePlan, "trace_inputs", return_value={}),
                    patch(
                        "foreman.steps.implement.register_public_run_ids",
                        wraps=register_public_run_ids,
                    ) as register,
                ):
                    graph = (
                        StateGraph(DeliveryState)
                        .add_node("prepare", run.bind(implement.prepare))
                        .add_edge(START, "prepare")
                        .add_edge("prepare", END)
                        .compile(checkpointer=saver)
                    )
                    config = {"configurable": {"thread_id": str(plan is not None)}}
                    graph.invoke(state, config, interrupt_before=["prepare"])
                    self.assertEqual(
                        graph.get_state(config).values["review"].review_run_id, ""
                    )

                    graph.invoke(None, config)
                    update = graph.get_state(config).values
                    self.assertNotIn("stop", update)
                    run_id = update["review"].review_run_id
                    self.assertRegex(run_id, r"^[0-9a-f]{32}$")
                    self.assertTrue(update["work"].branch.endswith(run_id[:8]))
                    self.assertEqual(redact(run_id), run_id)
                    if plan is not None:
                        self.assertTrue(update["lane_build"].wave)
                    resumed = applied(update, implement.prepare(update, run))
                    self.assertEqual(resumed["review"].review_run_id, run_id)
                    register.assert_called_once_with((run_id,))

    def test_cap_isolates_workers_and_settles_in_pinned_order(self):
        self.models["beta"] = GPT
        both = Barrier(2, timeout=5)
        beta_returned = Event()
        proofs = Barrier(2, timeout=5)
        finished_lanes = []
        finish = self.journal.finish
        coordinator = get_ident()

        def finished(identity, receipt):
            self.assertEqual(get_ident(), coordinator)
            finish(identity, receipt)
            finished_lanes.append(receipt.outcome.output["lane"])

        def advance(lane, state, cursor, result):
            proofs.wait()
            return self.advance(lane, state, cursor, result)

        def worker(lane, projected):
            self.assertNotEqual(get_ident(), coordinator)
            self.assertIsNotNone(worker_lock.get())
            self.assertEqual(
                projected["plan"].batch_issues, [11 if lane == "alpha" else 12]
            )
            workspace = self.workspaces[lane].root
            workspace.mkdir()
            (workspace / "output").write_text(lane)
            both.wait()
            if lane == "alpha":
                self.assertTrue(beta_returned.wait(5))
            else:
                beta_returned.set()
            return Outcome("ran", {"lane": lane}, usage=SCRIPTED_USAGE)

        self.worker = worker
        self.steps = replace(self.steps, advance=advance)
        ready = self.prepare(self.state())
        self.assertEqual(
            [
                (
                    turn.lane,
                    turn.call.reservation["work_allowance"],
                    turn.call.reservation["dollar_allowance"],
                )
                for turn in ready["lane_build"].wave
            ],
            [("alpha", 6, "0.02"), ("beta", 5, "0.01")],
        )
        self.assertEqual(self.calls, [])
        with (
            patch.object(self.journal, "finish", side_effect=finished),
            issue_lock("test/repo#7"),
        ):
            saved = self.execute(ready)
        self.assertEqual(finished_lanes, ["alpha", "beta"])
        self.assertEqual([row["slice_issue"] for row in saved["attempts"]], [11, 12])
        self.assertCountEqual(self.advanced, ["alpha", "beta"])
        self.assertEqual((self.root / "alpha/output").read_text(), "alpha")
        self.assertEqual((self.root / "beta/output").read_text(), "beta")
        self.assertFalse((self.root / "gamma").exists())
        self.assertEqual(
            [turn.lane for turn in self.prepare(saved)["lane_build"].wave], ["gamma"]
        )

    def test_surviving_worker_keeps_its_inherited_issue_lock(self):
        children = []

        def worker(lane, caller):
            inherited = worker_lock.get()
            children.append(
                subprocess.Popen(
                    [sys.executable, "-c", "import sys; sys.stdin.read()"],
                    stdin=subprocess.PIPE,
                    pass_fds=(inherited,),
                )
            )
            return Outcome("ran", {"lane": lane}, usage=SCRIPTED_USAGE)

        self.worker = worker
        with patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "1"}):
            try:
                with issue_lock("test/repo#7"):
                    self.execute(self.prepare(self.state()))
                with self.assertRaises(IssueLocked), issue_lock("test/repo#7"):
                    self.fail(
                        "A replacement coordinator acquired the surviving worker's lock."
                    )
            finally:
                for child in children:
                    child.stdin.close()
                    child.wait(timeout=5)
            with issue_lock("test/repo#7"):
                self.assertEqual(len(children), 1)

    def test_one_active_lane_and_one_dollar_share(self):
        with patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "1"}):
            self.assertEqual(
                [turn.lane for turn in self.prepare(self.state())["lane_build"].wave],
                ["alpha"],
            )
        self.start = self.start.model_copy(update={"max_budget_usd": "0.01"})
        self.run = replace(self.run, start=self.start)
        self.models["gamma"] = GPT
        wave = self.prepare(self.state())["lane_build"].wave
        self.assertEqual(
            [(turn.lane, turn.call.reservation["dollar_allowance"]) for turn in wave],
            [("alpha", "0.01")],
        )

    def test_measured_overshoot_and_unknown_charges_survive_unpaid_drain(self):
        for used, renewable in (
            (SCRIPTED_USAGE.model_copy(update={"input_tokens": 15}), True),
            (None, False),
        ):
            with self.subTest(renewable=renewable):
                self.start = self.start.model_copy(update={"max_tokens": 4})
                self.run = replace(self.run, start=self.start)
                self.worker = lambda lane, caller, *, used=used: Outcome(
                    "ran", {"lane": lane}, usage=used
                )
                ready = self.prepare(self.state(beta="commit"))
                settled = self.execute(ready)
                [row] = settled["attempts"]
                self.assertEqual(row.get("work_charge"), None if renewable else 4)
                self.assertEqual(settled["lane_build"].cursors["alpha"].next.slice, 1)
                drain = self.prepare(settled)
                self.assertEqual(
                    [
                        (turn.lane, turn.step, turn.call)
                        for turn in drain["lane_build"].wave
                    ],
                    [("beta", "publish", None)],
                )
                published = self.execute(drain)
                self.assertEqual(published["lane_build"].cursors["beta"].next.slice, 1)
                halt = self.prepare(published)
                self.assertEqual(halt["halt"], Halt.budget_exceeded)
                self.assertEqual(
                    reservation_with_known_charges(
                        4,
                        self.start.max_budget_usd,
                        halt["attempts"],
                        halt["halt_detail"],
                    ),
                    renewable,
                )
                self.assertNotIn("gamma", self.advanced)

    def test_crash_before_send_reuses_reservations_and_detaches_finished_receipts(self):
        ready = self.prepare(self.state())
        reserved = [turn.call.reservation["id"] for turn in ready["lane_build"].wave]
        with SqliteSaver.from_conn_string(
            str(self.root / "checkpoint.sqlite")
        ) as saver:
            saver.serde = checkpoint_serializer()
            graph = StateGraph(DeliveryState)
            graph.add_node(
                "lane_wave", lambda state: run_wave(state, self.run, PLAN, self.steps)
            )
            graph.add_edge(START, "lane_wave").add_edge("lane_wave", END)
            compiled = graph.compile(checkpointer=saver, interrupt_before=["lane_wave"])
            config = {"configurable": {"thread_id": "wave"}}
            compiled.invoke(ready, config, durability="sync")
            saved = compiled.get_state(config)
            self.assertEqual(
                [call.reservation for call in calls_under_way(saved, PLAN)], reserved
            )
            self.assertEqual(
                [call.running.child for call in calls_under_way(saved, PLAN)], [11, 12]
            )
            self.assertEqual(self.calls, [])
            result = compiled.invoke(None, config, durability="sync")
            self.assertEqual(
                [row["attempt_id"] for row in result["attempts"]], reserved
            )
            again = compiled.invoke(None, config, durability="sync")
            self.assertEqual(again["attempts"], result["attempts"])
            self.assertEqual(len(self.calls), 2)

    def test_unsent_reservation_is_deferred_when_a_sibling_used_more_than_its_share(
        self,
    ):
        ready = self.prepare(self.state())
        alpha, beta = [turn.call for turn in ready["lane_build"].wave]
        first = PLAN.lanes[0]
        fingerprint = self.dispatch(
            first, {"work": WorkState()}, "implement"
        ).fingerprint()
        self.journal.send(alpha.reservation["id"])
        self.journal.finish(
            alpha.reservation["id"],
            WorkerResult(
                Outcome(
                    "ran",
                    {"lane": "alpha"},
                    usage=SCRIPTED_USAGE.model_copy(update={"input_tokens": 20}),
                ),
                fingerprint,
            ),
        )
        replayed = self.execute(ready)
        self.assertEqual(self.calls, [])
        self.assertIs(self.journal.read(beta.reservation["id"]), True)
        self.assertEqual(self.advanced, ["alpha"])
        self.assertEqual(self.prepare(replayed)["halt"], Halt.budget_exceeded)

    def test_skills_failure_preserves_the_unsent_wave_without_charging_it(self):
        ready = self.prepare(self.state())
        wave = ready["lane_build"].wave
        reservations = [turn.call.reservation["id"] for turn in wave]
        missing = Mock(side_effect=SkillMissing(load_config().pstack))
        blocked = replace(
            self.steps,
            dispatch=lambda *args: replace(self.dispatch(*args), with_skills=missing),
        )
        failed = run_wave(ready, self.run, PLAN, blocked)
        self.assertEqual(failed["halt"], Halt.skill_missing)
        self.assertEqual(failed["lane_build"].wave, wave)
        self.assertEqual(self.calls, [])
        self.assertTrue(
            all(self.journal.read(attempt) is True for attempt in reservations)
        )

        resumed = self.execute({**ready, "lane_build": failed["lane_build"]})
        self.assertEqual(
            [row["attempt_id"] for row in resumed["attempts"]], reservations
        )

    def test_recovery_charges_sent_and_durable_results_once(self):
        state = self.prepare(self.state())
        alpha, beta = [turn.call for turn in state["lane_build"].wave]
        for call in (alpha, beta):
            self.journal.send(call.reservation["id"])
        lane = PLAN.lanes[1]
        fingerprint = self.dispatch(
            lane, {"work": WorkState()}, "implement"
        ).fingerprint()
        self.journal.finish(
            beta.reservation["id"],
            WorkerResult(
                Outcome("ran", {"lane": "beta"}, usage=SCRIPTED_USAGE), fingerprint
            ),
        )
        result = self.execute(state)
        self.assertEqual(self.calls, [])
        self.assertEqual(
            [(row["outcome"], row["slice_issue"]) for row in result["attempts"]],
            [("interrupted", 11), ("ran", 12)],
        )
        self.assertEqual(result["attempts"][0]["work_charge"], 6)
        self.assertEqual(self.advanced, ["beta"])
        self.assertFalse(result["lane_build"].wave)
        self.assertEqual(result["halt"], Halt.budget_exceeded)
        raised_tokens = self.start.model_copy(update={"max_tokens": 20})
        raised_both = raised_tokens.model_copy(update={"max_budget_usd": "1"})
        self.assertIsNotNone(
            resume_lane_build(result["lane_build"], raised_tokens).cursors["alpha"].halt
        )
        self.assertIsNone(
            resume_lane_build(result["lane_build"], raised_both).cursors["alpha"].halt
        )
        self.assertEqual(len(self.execute(result)["attempts"]), 2)

    def test_durable_checker_receipt_survives_a_lost_result_at_the_cap(self):
        start = self.start.model_copy(update={"max_tokens": 1})
        state = self.state()
        state["lane_build"] = state["lane_build"].model_copy(
            update={"trace": TraceCursor(writer_receipt="draft")}
        )
        self.run = replace(
            self.run,
            start=start,
            dispatch=lambda stage, caller, owned: DispatchRun(
                Mock(side_effect=AssertionError("durable trace must not relaunch")),
                self.dry,
                self.journal,
                "skills",
                False,
                lambda: {
                    "models": [GPT],
                    "target": None,
                    "instruction": "",
                    "methods": [],
                    "scope": None,
                },
                lambda plan, model, output: None,
                start,
            ),
        )
        # The receipt is already durable when Ready resumes the saved wave.
        with patch(
            "foreman.lane_wave.trace_dispatch",
            side_effect=lambda dispatch, state, stage: dispatch,
        ):
            ready = self.prepare(state)
            (turn,) = ready["lane_build"].wave
            self.assertEqual(turn.kind, "trace")
            receipt = turn.call.reservation["id"]
            self.journal.send(receipt)
            self.journal.finish(
                receipt, WorkerResult(scripted_trace("trace_check"), "")
            )
            replayed = self.execute(ready)
            halted = self.prepare(replayed)
        self.assertEqual(self.calls, [])
        self.assertEqual([row["attempt_id"] for row in halted["attempts"]], [receipt])
        self.assertEqual(halted["lane_build"].trace.digest, spec_digest(CHECKED_TRACE))
        self.assertEqual(halted["halt"], Halt.budget_exceeded)
        self.assertTrue(
            reservation_with_known_charges(
                start.max_tokens,
                start.max_budget_usd,
                halted["attempts"],
                halted["halt_detail"],
            )
        )

    def test_interrupted_reservation_accepts_caps_raised_before_replay(self):
        ready = self.prepare(self.state())
        alpha, beta = [turn.call for turn in ready["lane_build"].wave]
        self.journal.send(alpha.reservation["id"])
        self.start = self.start.model_copy(
            update={"max_tokens": 20, "max_budget_usd": "1"}
        )
        self.run = replace(self.run, start=self.start)
        replayed = self.execute(ready)
        self.assertIsNone(replayed.get("halt"))
        self.assertEqual(replayed["attempts"][0]["work_charge"], 6)
        self.assertEqual(self.calls, [])
        self.assertIs(self.journal.read(beta.reservation["id"]), True)
        self.assertEqual(
            [turn.lane for turn in self.prepare(replayed)["lane_build"].wave],
            ["alpha", "beta"],
        )

    def test_ready_saves_settled_sibling_offset_once_even_after_a_scheduling_crash(
        self,
    ):
        self.worker = lambda lane, caller: Outcome(
            "ran",
            {"lane": lane},
            usage=SCRIPTED_USAGE.model_copy(update={"input_tokens": 5}),
        )
        halted_wave = self.prepare(self.execute(self.prepare(self.state())))
        self.assertEqual(halted_wave["halt"], Halt.budget_exceeded)
        attempts = halted_wave["attempts"]
        self.assertEqual([row["slice_issue"] for row in attempts], [11, 12])
        caps = self.start.model_copy(update={"human_login": "fixture-owner"})
        thread = "example/engine#7"
        config = {"configurable": {"thread_id": thread}}
        checkpoint = self.root / "ready.sqlite"
        dispatcher = Mock(
            side_effect=AssertionError(
                "Ready replay should not reach a worker before stream resumes."
            )
        )
        forge = FakeGitHub(labels=["Ready"])
        forge.settings.update(
            FOREMAN_MAX_TOKENS=str(caps.max_tokens),
            FOREMAN_MAX_BUDGET_USD=caps.max_budget_usd,
        )
        run = LiveRun(forge, self.dry)

        with (
            skill_fixture() as (pinned, _),
            SqliteSaver.from_conn_string(str(checkpoint)) as saver,
        ):
            saver.serde = checkpoint_serializer()
            compiled = compile_delivery(dispatcher, pinned, run=run, checkpointer=saver)
            seed = {
                **halted_wave,
                "halt": None,
                "halt_detail": "",
                "stop": "",
                "schema_version": SCHEMA_VERSION,
                "start": caps,
                "pstack_pin": pinned.pstack.model_dump(),
                "matt_skills_pin": pinned.matt_skills.model_dump(),
                "run": halted_wave["run"].model_copy(
                    update={
                        "repo": "Example/Engine",
                        "workspace": str(self.dry.root.resolve()),
                    }
                ),
            }
            before_halt = compiled.update_state(config, seed, as_node="spec")
            detail = budget_stop(caps.max_tokens, caps.max_budget_usd, attempts)
            compiled.update_state(
                before_halt,
                {
                    "stop": Halt.budget_exceeded,
                    "halt": Halt.budget_exceeded,
                    "halt_detail": detail,
                },
                as_node="implement",
            )
            seen = []

            def compile_at_ready(*args, **kwargs):
                graph = compile_delivery(*args, **kwargs)
                if kwargs.get("resumed_step") is not None:

                    def crash(graph_input, *args, **kwargs):
                        seen.append(graph_input.update["start"].budget_attempt_offset)
                        raise RuntimeError("after scheduling Ready")

                    graph.stream = crash
                return graph

            report_plan = LanePlan(PLAN.lanes, PLAN.integration)
            with (
                patch("foreman.runner.compile_delivery", side_effect=compile_at_ready),
                patch("foreman.runner.pinned_lanes", return_value=report_plan),
                patch("foreman.runner.load_config", return_value=pinned),
                patch("foreman.runner._reported_heads", return_value=[]),
            ):
                for _ in range(2):
                    forge.ready_again(7)
                    with self.assertRaisesRegex(RuntimeError, "after scheduling Ready"):
                        run_live_delivery(
                            repo="Example/Engine",
                            issue=7,
                            checkpoint=checkpoint,
                            run=run,
                            dispatcher=dispatcher,
                        )
                    record = saved_run(checkpoint, thread)
                    self.assertTrue(record.waiting)
                    self.assertEqual(
                        record.result["start"].budget_attempt_offset, len(attempts)
                    )
                    self.assertEqual(record.result["attempts"], attempts)
            self.assertEqual(seen, [len(attempts), len(attempts)])
            dispatcher.assert_not_called()

    def test_provider_stop_requires_raising_its_cap_before_any_more_calls(self):
        self.worker = lambda lane, caller: Outcome(
            "budget_exhausted" if lane == "alpha" else "ran",
            {"lane": lane},
            usage=SCRIPTED_USAGE,
        )
        halted = self.execute(self.prepare(self.state()))
        self.assertEqual(halted["halt"], Halt.budget_exceeded)
        self.assertEqual(self.advanced, ["beta"])
        self.assertFalse(self.prepare(halted)["lane_build"].wave)
        same = resume_lane_build(halted["lane_build"], self.start)
        raised = resume_lane_build(
            same, self.start.model_copy(update={"max_budget_usd": "1"})
        )
        self.assertIsNotNone(same.cursors["alpha"].halt)
        self.assertIsNone(raised.cursors["alpha"].halt)
        self.assertEqual(len(self.calls), 2)

    def test_a_question_does_not_mask_a_budget_halt_for_eligible_work(self):
        self.worker = lambda lane, caller: Outcome(
            "ran", {"question": f"Question for {lane}?"}, usage=SCRIPTED_USAGE
        )
        state = self.execute(self.prepare(self.state()))
        self.assertEqual([row["slice_issue"] for row in state["attempts"]], [11, 12])
        self.assertEqual(
            [turn.lane for turn in self.prepare(state)["lane_build"].wave], ["gamma"]
        )
        self.run = replace(
            self.run, start=self.start.model_copy(update={"max_tokens": 1})
        )
        halted = self.prepare(state)
        self.assertEqual(halted["halt"], Halt.budget_exceeded)
        self.assertEqual(
            halted["lane_build"].cursors["alpha"].question, "Question for alpha?"
        )


class GitWaveTest(TestCase):
    def test_lane_base_check_halt_reports_junit_and_omitted_failure(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        (alpha, *_) = PLAN.lanes
        plan = LanePlan((alpha,), PLAN.integration)
        branch = test_lane_workspace.PARENT_BRANCH
        workspace = LaneWorkspace(self.parent, branch, alpha.id)
        lane = StageRun(workspace, DryRun(), None, 3, Mock(), Mock())
        run = replace(lane, workspace=self.parent, for_lane=lambda *_: lane)
        initial = state_for(plan, base=self.base)
        state = {
            **initial,
            "run": initial["run"].model_copy(update={"request": "Build"}),
            "lane_build": LaneBuild(cursors={alpha.id: LaneCursor()}),
        }

        def fail(*, base, log):
            log("ok 1 - setup\n" * 120)
            log("FAIL accounts.test.ts\n")
            log("ok 2 - unrelated suite\n" * 120 + "# fail 0\n")
            cases = {
                "rejects expired credentials": {"passed": 0, "failed": 1, "skipped": 0}
            }
            return CheckEvidence(1, cases, [])

        steps = lane_steps(run, plan, branch)
        with patch.object(workspace, "check", side_effect=fail):
            cursor = steps.prepare(alpha, state, LaneCursor())()
        self.assertEqual(cursor.halt.code, Halt.base_check_failed)
        self.assertIn("rejects expired credentials", cursor.halt.detail)
        self.assertIn("FAIL accounts.test.ts", cursor.halt.detail)
        self.assertTrue(cursor.halt.detail.endswith("# fail 0\n"))

    def test_same_lane_and_dependent_prepares_reuse_exact_published_green_report(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        upstream, downstream = PLAN.lanes[:2]
        first = upstream.slices
        upstream = replace(upstream, slices=(*first, PLAN.lanes[2].slices[0]))
        plan = LanePlan(
            (upstream, replace(downstream, prerequisites=first)),
            PLAN.integration,
        )
        branch = test_lane_workspace.PARENT_BRANCH
        workspaces = {
            name: LaneWorkspace(self.parent, branch, name) for name in ("alpha", "beta")
        }
        alpha, beta = workspaces.values()
        alpha.open(self.base)
        (alpha.root / "alpha.txt").write_text("approved")
        initial = state_for(plan, base=self.base)
        state = {
            **initial,
            "run": initial["run"].model_copy(update={"request": "Build"}),
            "lane_build": LaneBuild(
                cursors={
                    "alpha": LaneCursor(
                        next=LaneNext(step="edit"),
                        work=WorkState(
                            branch=alpha.branch,
                            base="main",
                            attempt_head=self.base,
                            built=True,
                            candidate={"tree": alpha.tree(None)},
                        ),
                        checks=ChecksState(base_tests={}),
                        model=GPT,
                    ),
                    "beta": LaneCursor(),
                }
            ),
        }
        with sqlite3.connect(":memory:", check_same_thread=False) as connection:
            dispatch = Mock(
                return_value=Mock(
                    journal=AttemptJournal(connection), fingerprint=lambda *_: "owned"
                )
            )
            run = StageRun(
                self.parent,
                DryRun(),
                None,
                3,
                dispatch,
                Mock(),
                start=StartSettings(
                    human_login="owner", max_tokens=10, max_budget_usd="1"
                ),
            )
            run = replace(
                run,
                for_lane=lambda branch, name: replace(run, workspace=workspaces[name]),
            )

            def wave(state):
                steps = lane_steps(run, plan, branch)
                pending = applied(state, prepare_wave(state, run, plan, steps))
                return applied(pending, run_wave(pending, run, plan, steps))

            state = wave(state)
            cursor = state["lane_build"].cursors["alpha"]
            self.assertEqual(cursor.next.step, "mutate")
            state["lane_build"].cursors["alpha"] = cursor.model_copy(
                update={
                    "next": LaneNext(step="commit"),
                    "checks": cursor.checks.model_copy(
                        update={
                            "slice_proofs": {
                                11: SliceProof(
                                    tree=cursor.checks.checked_tree, tests=[]
                                )
                            }
                        }
                    ),
                }
            )
            for expected in ("publish", "prepare"):
                state = wave(state)
                upstream_cursor = state["lane_build"].cursors["alpha"]
                self.assertEqual(upstream_cursor.next.step, expected)
                self.assertNotIn("halt", state, state)

            head = upstream_cursor.work.published_head
            self.assertEqual(head, upstream_cursor.checks.verified_head)
            self.assertEqual(upstream_cursor.checks.base_tests, {})
            command = parse_contract(alpha.tracked_file(self.base, CONTRACT_PATH)).check
            reused = wave(state)["lane_build"].cursors
            self.assertEqual(
                reused["alpha"].checks.base_tests, reused["beta"].checks.base_tests
            )
            for cursor in reused.values():
                self.assertEqual(cursor.next.step, "edit")
                self.assertEqual(cursor.work.attempt_head, head)
                self.assertTrue(cursor.checks.base_tests)
            self.assertEqual(
                [row.cwd for row in self.host.ran if row.command == command],
                [alpha.root],
            )

            (alpha.root / "gamma.txt").write_text("new tree")
            alpha.commit("Tree changed")
            changed = alpha.inspect().head
            cursor = upstream_cursor.model_copy(
                update={
                    "work": upstream_cursor.work.model_copy(
                        update={"published_head": changed}
                    )
                }
            )
            steps = lane_steps(run, plan, branch)
            self.assertEqual(steps.prepare(upstream, state, cursor)().next.step, "edit")
            self.assertEqual(
                [row.cwd for row in self.host.ran if row.command == command],
                [alpha.root, alpha.root],
            )

            other = command.replace('name="check"', 'name="other profile"')
            tree = alpha.replace_tree_file(
                alpha.tree(self.base),
                CONTRACT_PATH,
                contract_text(other, wrapped=False),
            )
            other_base = alpha.commit_tree(
                tree, (self.base,), "Other contract", stable=True
            )
            profile = {
                **state,
                "run": state["run"].model_copy(update={"base_sha": other_base}),
            }
            distinct = steps.prepare(upstream, profile, cursor)()
            self.assertEqual(distinct.next.step, "edit")
            self.assertTrue(
                any("other profile" in test for test in distinct.checks.base_tests)
            )
            self.assertEqual(
                [row.cwd for row in self.host.ran if row.command == other], [alpha.root]
            )

    def test_failed_and_history_sensitive_baselines_run_again(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        (alpha, *_) = PLAN.lanes
        plan = LanePlan((alpha,), PLAN.integration)
        branch = test_lane_workspace.PARENT_BRANCH
        workspace = LaneWorkspace(self.parent, branch, alpha.id)
        workspace.open(self.base)
        lane = StageRun(workspace, DryRun(), None, 3, Mock(), Mock())
        run = replace(lane, workspace=self.parent, for_lane=lambda *_: lane)
        steps = lane_steps(run, plan, branch)
        initial = state_for(plan, base=self.base)
        state = {
            **initial,
            "run": initial["run"].model_copy(update={"request": "Build"}),
            "lane_build": LaneBuild(cursors={alpha.id: LaneCursor()}),
        }
        pinned = parse_contract(workspace.tracked_file(self.base, CONTRACT_PATH)).check
        cursor = LaneCursor(work=WorkState(published_head=self.base))

        for command, history in (
            (f"{pinned}; exit 1", False),
            (f"git log -1 --format=%s && {pinned}", True),
        ):
            with self.subTest(history=history):
                contract = contract_text(command, wrapped=False)
                if history:
                    contract += b"\ncheck_uses_git_history: true\n"
                tree = workspace.replace_tree_file(
                    workspace.tree(self.base), CONTRACT_PATH, contract
                )
                base = workspace.commit_tree(
                    tree, (self.base,), "Check profile", stable=True
                )
                profile = {
                    **state,
                    "run": state["run"].model_copy(update={"base_sha": base}),
                }
                for _ in range(2):
                    prepared = steps.prepare(alpha, profile, cursor)()
                    if history:
                        self.assertEqual(prepared.next.step, "edit")
                    else:
                        self.assertEqual(prepared.halt.code, Halt.base_check_failed)
                self.assertEqual(
                    [row.cwd for row in self.host.ran if row.command == command],
                    [workspace.root] * 2,
                )

    def test_im25_a_surviving_lane_mutation_moves_its_cursor_to_edit_before_the_cap(
        self,
    ):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        plan = LanePlan((PLAN.lanes[0],), PLAN.integration)
        branch = test_lane_workspace.PARENT_BRANCH
        lane = LaneWorkspace(self.parent, branch, "alpha")
        lane.open(self.base)
        work = WorkState(branch=lane.branch, base="main", attempt_head=self.base)
        checks = ChecksState(verify_failures=2)
        cursor = LaneCursor(next=LaneNext(step="mutate"), work=work, checks=checks)
        state = {
            **state_for(plan, base=self.base),
            "checks": checks,
            "lane_build": LaneBuild(cursors={"alpha": cursor}),
        }
        dry = DryRun()
        with sqlite3.connect(":memory:") as connection:
            journal = AttemptJournal(connection)
            local = StageRun(
                lane, dry, None, 3, Mock(return_value=Mock(journal=journal)), Mock()
            )
            start = StartSettings(
                human_login="owner", max_tokens=10, max_budget_usd="1"
            )
            run = replace(
                local,
                workspace=self.parent,
                start=start,
                for_lane=lambda branch, name: local,
            )
            steps = lane_steps(run, plan, branch)
            proof = ChecksState(
                verify="survived",
                verify_failures=3,
                failure_output="A mutation survived.",
            )
            with patch("foreman.steps.implement.survived", return_value=proof):
                retained = steps.advance(
                    plan.lanes[0],
                    {**state, "work": work},
                    cursor,
                    {"output": {"controls": [], "fixtures": []}},
                )
        self.assertEqual((retained.next.step, retained.checks), ("edit", proof))
        self.assertEqual(retained.halt.code, Halt.failed_check_cap)

    def test_commit_and_lost_push_recover_through_saved_wave(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        plan = LanePlan(
            (PLAN.lanes[0], replace(PLAN.lanes[1], prerequisites=PLAN.lanes[0].slices)),
            PLAN.integration,
        )
        branch = test_lane_workspace.PARENT_BRANCH
        lane = LaneWorkspace(self.parent, branch, "alpha")
        lane.open(self.base)
        lane_container, _ = lane.container_route(self.base)
        sibling = LaneWorkspace(self.parent, branch, "beta")
        sibling.open(self.base)
        sibling_container, _ = sibling.container_route(self.base)
        (lane.root / "alpha.txt").write_text("approved")
        work = WorkState(branch=lane.branch, base="main", attempt_head=self.base)
        checks = test_lane_workspace.checked_slice(lane, 11)
        state = {
            **state_for(plan, base=self.base),
            "lane_build": LaneBuild(
                cursors={
                    "alpha": LaneCursor(
                        next=LaneNext(step="commit"),
                        work=work,
                        checks=checks,
                        model=GPT,
                    ),
                    "beta": LaneCursor(),
                }
            ),
        }
        dry = DryRun()
        with sqlite3.connect(":memory:") as connection:
            journal = AttemptJournal(connection)
            local = StageRun(
                lane,
                dry,
                None,
                3,
                Mock(return_value=Mock(journal=journal, workspace=lane)),
                Mock(),
            )
            run = replace(
                local,
                workspace=self.parent,
                start=StartSettings(
                    human_login="owner", max_tokens=10, max_budget_usd="1"
                ),
                for_lane=lambda branch, name: (
                    local if name == "alpha" else replace(local, workspace=sibling)
                ),
            )
            steps = lane_steps(run, plan, branch)
            without_model = (
                state["lane_build"].cursors["alpha"].model_copy(update={"model": None})
            )
            missing = {
                **state,
                "lane_build": state["lane_build"].model_copy(
                    update={
                        "cursors": {
                            **state["lane_build"].cursors,
                            "alpha": without_model,
                        }
                    }
                ),
            }
            pending = applied(missing, prepare_wave(missing, run, plan, steps))
            rejected = run_wave(pending, run, plan, steps)
            self.assertEqual(rejected["halt"], Halt.publication_model_missing)
            self.assertEqual(
                rejected["lane_build"].cursors["alpha"].next.step, "commit"
            )
            self.assertEqual(rejected.get("attempts"), [])
            self.assertEqual(lane.inspect().head, self.base)
            self.assertIsNone(
                resume_lane_build(rejected["lane_build"], run.start)
                .cursors["alpha"]
                .halt
            )
            saved = applied(state, prepare_wave(state, run, plan, steps))
            first = (
                run_wave(saved, run, plan, steps)["lane_build"]
                .cursors["alpha"]
                .work.head_sha
            )
            committed = applied(saved, run_wave(saved, run, plan, steps))
            self.assertEqual(
                committed["lane_build"].cursors["alpha"].work.head_sha, first
            )
            pushing = applied(committed, prepare_wave(committed, run, plan, steps))
            push = lane.push
            self.assertEqual(self.host.live, {lane_container, sibling_container})

            with patch.object(lane, "push", side_effect=WorkspaceError("rejected")):
                failed = run_wave(pushing, run, plan, steps)
            self.assertEqual(failed["halt"], Halt.publication_unreconciled)
            self.assertEqual(self.host.live, {lane_container, sibling_container})

            def lost(*args, **kwargs):
                push(*args, **kwargs)
                raise WorkspaceError("response lost")

            with patch.object(lane, "push", side_effect=lost) as request:
                run_wave(pushing, run, plan, steps)
                self.assertEqual(self.host.live, {sibling_container})
                published = applied(pushing, run_wave(pushing, run, plan, steps))
            self.assertEqual(request.call_count, 1)
            self.assertEqual(self.host.stopped, [lane_container])
            self.assertEqual(
                published["lane_build"].cursors["alpha"].work.published_head, first
            )
            self.assertEqual(lane.remote_head(lane.branch), first)
            self.assertEqual(
                lane.slice_history(self.base, first), [(first, self.base, "#11")]
            )
            self.assertEqual(published["attempts"], [])
            heads = _reported_heads(self.parent, published, plan)
            self.assertEqual(heads, [(11, lane.branch, first)])
            self.assertIn(
                f"Lane head: #11 on `{lane.branch}` [{first}]",
                run_report(published, run.start, lane_heads=heads),
            )
            self.assertIsNone(dry.pull_request)


class IntegrationTest(TestCase):
    def setUp(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        self.git = lambda *args: test_lane_workspace.git(self.parent.root, *args)
        self.journal_connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(self.journal_connection.close)
        self.journal = AttemptJournal(self.journal_connection)
        self.root = self.parent.root
        for name, contents in {
            ".foreman/regenerate.sh": "cat early.txt consumer.txt > generated.txt\n",
            ".foreman/outside.sh": 'printf "unowned" > outside-write.txt\n',
            ".foreman/project.sh": "test -f consumer.txt && test -x other.txt\n",
            ".foreman/reject.sh": 'echo "Projection fixture diagnosed drift"; exit 1\n',
            "generated.txt": "old generation\n",
        }.items():
            (self.root / name).write_text(contents)
        skill = self.root / VERIFY_SKILL_PATH
        skill.parent.mkdir(parents=True)
        skill.with_name("replay.py").write_text("# Pinned replay entry.\n")
        skill.write_text("# Verify the fixture\n")
        self.git("add", "--all")
        self.git("commit", "-m", "Pin integration launchers")
        self.base = self.git("rev-parse", "HEAD")
        self.git("push", str(self.origin), "HEAD:main")
        self.items = (
            LaneSlice("Early work", ("early.txt", "outside.txt", "items.txt"), 11),
            LaneSlice("Later work", ("later.txt", "early.txt"), 12),
            LaneSlice("Other work", ("other.txt",), 13),
            LaneSlice("Consumer", ("consumer.txt",), 14),
            LaneSlice("Already satisfied", (), 15),
        )
        early, late, other, consumer, empty = self.items
        self.plan = LanePlan(
            (
                BuildLane("alpha", (early, late), ()),
                BuildLane("beta", (other,), ()),
                BuildLane("consumer", (consumer, empty), (early, other)),
            ),
            Integration(
                ("sh", ".foreman/project.sh"),
                ("generated.txt",),
                ("sh", ".foreman/regenerate.sh"),
            ),
        )

    def edit(self, item, root):
        if item == self.items[0]:
            (root / "outside.txt").unlink(missing_ok=True)
            (root / "early.txt").write_text("early\n")
            (root / "items.txt").write_text("item\nitem\n")
        elif item == self.items[1]:
            (root / "early.txt").write_text("latest from alpha\n")
            (root / "later.txt").write_text("Later work\n")
        elif item == self.items[2]:
            (root / "other.txt").chmod(0o755)
        else:
            (root / item.files[0]).write_text(item.title + "\n")

    def finished_lanes(self):
        from foreman.lane_tree import prerequisite_start

        cursors, tips, commits = {}, {}, {}
        for lane in self.plan.lanes:
            worktree = LaneWorkspace(
                self.parent, test_lane_workspace.PARENT_BRANCH, lane.id
            )
            initial = prerequisite_start(
                self.parent, self.base, self.plan, lane, commits
            )
            worktree.open(initial)
            work = WorkState(branch=worktree.branch, base="main", attempt_head=initial)
            receipts = {}
            for item in lane.slices:
                if item.files:
                    self.edit(item, worktree.root)
                checks = test_lane_workspace.checked_slice(worktree, item.issue)
                receipts.update(checks.slice_proofs)
                proof = NoChangeProof(
                    work.attempt_head,
                    ImplementOutput(
                        implementation="Unchanged.",
                        equivalent_mutations=[],
                        human_question=None,
                        no_change="Already satisfied.",
                    ),
                )
                head = worktree.commit_slice(
                    work, item, checks, "Checked slice", (), proof=proof
                )
                work = worktree.publish_slice(
                    work.model_copy(update={"head_sha": head}),
                    item,
                    checks.model_copy(update={"verified_head": head}),
                )["work"]
                commits[item.issue] = head
                work = work.model_copy(update={"attempt_head": head})
            cursors[lane.id] = LaneCursor(
                next=LaneNext(slice=len(lane.slices)),
                work=work,
                model=GPT,
                checks=ChecksState(slice_proofs=receipts),
            )
            tips[lane.id] = work.published_head
        work = WorkState(branch=test_lane_workspace.PARENT_BRANCH, base="main")
        state = {
            **state_for(self.plan, base=self.base),
            "work": work,
            "lane_build": LaneBuild(cursors=cursors),
        }
        state["plan"] = state["plan"].model_copy(
            update={
                "slices": [{**item, "criteria": []} for item in state["plan"].slices]
            }
        )
        return state, tips, commits

    def test_integration_commit_preserves_run_id_on_commit_and_resume(self):
        from foreman.lane_integration import commit_integration, prepare_integration
        from foreman.publication import commit_message

        state, tips, _ = self.finished_lanes()
        run_id = "1e57260db6ba4305be79f844587a23ff"
        state["review"] = ReviewState(review_run_id=run_id)
        run = StageRun(self.parent, DryRun(), None, 3, Mock(), Mock())
        checked = prepare_integration(state, run, self.plan)
        self.assertNotIn("halt", checked, checked)
        state = applied(state, checked)
        parents = (self.base, *tips.values())
        message = f"{commit_message(state, GPT)}\nForeman-Integration: {run_id}"
        head = self.base

        with patch("foreman.lane_integration.pinned_lanes", return_value=self.plan):
            for resume in (False, True):
                with (
                    self.subTest(resume=resume),
                    patch("foreman.redaction._PUBLIC_RUN_IDS", new=set()),
                ):
                    result = commit_integration(state, run)
                    observed = self.parent.inspect().head
                    if resume:
                        self.assertEqual(observed, head)
                    else:
                        self.assertNotEqual(observed, head)
                    head = observed
                    self.assertNotIn("halt", result, result)
                    self.assertEqual(result["work"].head_sha, head)
                    self.assertEqual(
                        self.git("show", "-s", "--format=%B", head), message
                    )
                    self.assertTrue(self.parent.committed(parents, message))

    def test_unstable_commit_tree_redacts_message_before_writing_git(self):
        parents = (self.base,)
        secret = "3eaf4d20b6719c85d8710cefa64592bd"
        message = f"Commit checked tree\n\nFixture {secret}"
        head = self.parent.commit_tree(
            self.parent.tree(self.base), parents, message, stable=False
        )
        self.assertEqual(
            self.git("show", "-s", "--format=%B", head),
            "Commit checked tree\n\nFixture [redacted:Hex High Entropy String]",
        )
        self.parent.fast_forward(head)
        self.assertTrue(self.parent.committed(parents, message))

    def test_exact_prerequisites_and_combined_tree(self):
        from foreman.lane_integration import prepare_integration

        state, tips, commits = self.finished_lanes()
        consumer_start = self.git("show", "-s", "--format=%P", commits[14])
        self.assertEqual(
            self.git("show", "-s", "--format=%P", consumer_start),
            f"{commits[11]} {commits[13]}",
        )
        self.assertFalse(self.parent.contains_commit(consumer_start, commits[12]))
        self.assertIsNone(self.parent.tracked_file(consumer_start, "later.txt"))
        self.assertEqual(
            self.parent.tracked_file(consumer_start, "early.txt"), b"early\n"
        )
        self.assertEqual(
            self.git(
                "show", "-s", "--format=%(trailers:key=Foreman-Slice)", consumer_start
            ),
            "",
        )

        run = StageRun(
            self.parent,
            DryRun(),
            None,
            3,
            Mock(return_value=Mock(journal=self.journal)),
            Mock(),
        )
        checked = prepare_integration(state, run, self.plan)
        self.assertNotIn("halt", checked, checked)
        tree = checked["checks"].checked_tree
        self.assertEqual(
            self.parent.tracked_file(tree, "early.txt"), b"latest from alpha\n"
        )
        self.assertEqual(self.parent.tracked_file(tree, "later.txt"), b"Later work\n")
        self.assertIsNone(self.parent.tracked_file(tree, "outside.txt"))
        self.assertTrue(
            self.parent.tree_entries(tree)[b"other.txt"].startswith(b"100755 ")
        )
        self.assertEqual(
            self.parent.tracked_file(tree, "generated.txt"),
            b"latest from alpha\nConsumer\n",
        )
        self.assertEqual(self.parent.tree(commits[15]), self.parent.tree(commits[14]))
        self.assertEqual(self.parent.inspect().head, self.base)
        self.assertIsNone(self.parent.remote_head(state["work"].branch))
        self.assertEqual(
            [
                self.parent.remote_head(cursor.work.branch)
                for cursor in state["lane_build"].cursors.values()
            ],
            list(tips.values()),
        )

        for spec, detail, failure_count in (
            (
                Integration(None, ("generated.txt",), ("sh", ".foreman/outside.sh")),
                "outside-write.txt",
                0,
            ),
            (
                Integration(("sh", ".foreman/reject.sh"), (), None),
                "Projection fixture diagnosed drift",
                1,
            ),
        ):
            with self.subTest(detail=detail):
                rejected = prepare_integration(
                    state, run, replace(self.plan, integration=spec)
                )
                self.assertEqual(rejected["halt"], Halt.implementation_rejected)
                self.assertIn(detail, rejected["halt_detail"])
                self.assertEqual(rejected["checks"].verify_failures, failure_count)
                self.assertEqual(self.parent.inspect().head, self.base)
                self.assertIsNone(self.parent.remote_head(state["work"].branch))
                self.assertEqual(
                    [
                        self.parent.remote_head(cursor.work.branch)
                        for cursor in state["lane_build"].cursors.values()
                    ],
                    list(tips.values()),
                )
                self.assertIsNone(run.forge.pull_request)
        prior = {**state, "checks": ChecksState(verify_failures=2)}
        exhausted = prepare_integration(
            prior, run, replace(self.plan, integration=spec)
        )
        self.assertEqual(exhausted["halt"], Halt.failed_check_cap)
        self.assertEqual(exhausted["checks"].verify_failures, 3)

    def test_integration_rejects_missing_stale_or_changed_slice_proof(self):
        from foreman.lane_integration import prepare_integration

        state, _, commits = self.finished_lanes()
        run = StageRun(self.parent, DryRun(), None, 3, Mock(), Mock())
        build = state["lane_build"]
        cursor = build.cursors["alpha"]
        tree = self.parent.tree(commits[11])
        for candidate, expected in (
            (None, "Slice #11 has no final-candidate proof"),
            (
                SliceProof(tree=self.parent.tree(self.base), tests=[]),
                "Slice #11 has no final-candidate proof",
            ),
            (
                SliceProof(tree=tree, tests=[], paths=["early.txt"]),
                "Earlier published tests changed: early.txt",
            ),
        ):
            with self.subTest(candidate=candidate):
                receipts = dict(cursor.checks.slice_proofs)
                if candidate is None:
                    del receipts[11]
                else:
                    receipts[11] = candidate
                changed = cursor.model_copy(
                    update={
                        "checks": cursor.checks.model_copy(
                            update={"slice_proofs": receipts}
                        )
                    }
                )
                local = {
                    **state,
                    "lane_build": build.model_copy(
                        update={"cursors": {**build.cursors, "alpha": changed}}
                    ),
                }
                rejected = prepare_integration(local, run, self.plan)
                self.assertEqual(rejected["halt"], Halt.implementation_rejected)
                self.assertIn(expected, rejected["halt_detail"])

    def test_git_conflicts_name_each_affected_path_and_source(self):
        from foreman.lane_integration import prepare_integration

        for path in ("clash", "clash/child"):
            with self.subTest(path=path):
                first = BuildLane("first", (LaneSlice("first", ("clash",), 11),), ())
                second = BuildLane("second", (LaneSlice("second", (path,), 12),), ())
                plan = LanePlan((first, second), Integration(None, (), None))
                cursors = {}
                for lane in plan.lanes:
                    item = lane.slices[0]
                    workspace = LaneWorkspace(
                        self.parent,
                        test_lane_workspace.PARENT_BRANCH,
                        f"{lane.id}-{path.count('/')}",
                    )
                    workspace.open(self.base)
                    target = workspace.root / item.files[0]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(lane.id)
                    work = WorkState(
                        branch=workspace.branch, base="main", attempt_head=self.base
                    )
                    checks = test_lane_workspace.checked_slice(workspace, item.issue)
                    head = workspace.commit_slice(work, item, checks, "Slice", ())
                    work = workspace.publish_slice(
                        work.model_copy(update={"head_sha": head}),
                        item,
                        checks.model_copy(update={"verified_head": head}),
                    )["work"]
                    cursors[lane.id] = LaneCursor(
                        next=LaneNext(slice=1), work=work, model=GPT
                    )
                state = {
                    **state_for(plan, base=self.base),
                    "lane_build": LaneBuild(cursors=cursors),
                    "work": WorkState(branch=test_lane_workspace.PARENT_BRANCH),
                }
                run = StageRun(self.parent, DryRun(), None, 3, Mock(), Mock())
                halted = prepare_integration(state, run, plan)
                self.assertEqual(halted["halt"], Halt.implementation_rejected)
                self.assertIn(path, halted["halt_detail"])
                for cursor in cursors.values():
                    self.assertIn(cursor.work.published_head, halted["halt_detail"])
                    self.assertEqual(
                        self.parent.remote_head(cursor.work.branch),
                        cursor.work.published_head,
                    )
                self.assertIsNone(self.parent.remote_head(state["work"].branch))
                self.assertIsNone(run.forge.pull_request)

    def test_projection_catches_a_drift_in_the_lane_wave_route(self):
        from docs.graph.blueprint import project_actual as projection

        actual = projection.project()
        target = projection.load_target()
        self.assertEqual(projection.check(projection.compare(target, actual), {}), [])
        target["stages"]["implement"]["transitions"].remove(
            ["lane_wave", "prepare", "lanes_advanced"]
        )
        differences = projection.check(projection.compare(target, actual), {})
        self.assertTrue(
            any("lane_wave -> prepare" in difference for difference in differences),
            differences,
        )

    def draw_lane_fixture(self):
        slices = [
            {
                **ScriptHandler().slice,
                "title": item.title,
                "files": list(item.files),
                "depends_on": [
                    prerequisite.title
                    for lane in self.plan.lanes
                    if item == lane.slices[0]
                    for prerequisite in lane.prerequisites
                ],
            }
            for item in self.items
        ]
        paths = dict.fromkeys(
            ("brief", "drawing", "glossary", "decisions", "keep_or_drop"),
            "proof.md",
        )
        paths.update(
            projection="projection.md",
            fixture="fixture.json",
            starting_state="starting-state.json",
        )
        self.git("switch", "-c", "fixture-drawing")
        (self.root / "proof.md").write_text("Verify the plan on the pinned fixture.\n")
        (self.root / "projection.md").write_text("Verify the saved wave.\n")
        (self.root / "verification.md").write_text("Unindexed verification file.\n")
        (self.root / "fixture.json").write_text(json.dumps(FIXTURE))
        (self.root / "starting-state.json").write_text('{"wave": []}')
        (self.root / "slices.json").write_text(json.dumps(slices))
        (self.root / "plan.yaml").write_text(
            json.dumps(
                {
                    "base": self.base,
                    **paths,
                    "slices": "slices.json",
                    "lanes": [
                        {"id": lane.id, "slices": [item.title for item in lane.slices]}
                        for lane in self.plan.lanes
                    ],
                    "integration": {
                        "projection_check": "sh .foreman/project.sh",
                        "generated_files": ["generated.txt"],
                        "regenerate": "sh .foreman/regenerate.sh",
                    },
                }
            )
        )
        self.git("add", "--all")
        self.git("commit", "-m", "Approved drawing fixture")
        drawing = self.git("rev-parse", "HEAD")
        self.git("push", str(self.origin), "HEAD:refs/heads/fixture-drawing")
        self.git("switch", test_lane_workspace.PARENT_BRANCH)
        return drawing, slices

    def delivery_fixture(self, builder, *, cap, trace=scripted_trace):
        drawing, slices = self.draw_lane_fixture()
        repo = self.parent.repo

        class Forge(FakeGitHub):
            def load_issue(self, repo, number, *, retry=True):
                issue = super().load_issue(repo, number)
                return {**issue, "author": "fixture-owner"} if number == 7 else issue

        forge = Forge(["Ready"])
        forge.base = self.base
        forge.body = f"large plan {drawing} plan.yaml\n\nBuild the parallel fixture."
        forge.settings["FOREMAN_MAX_TOKENS"] = "1000"
        script = ScriptHandler(slices=slices)
        checkpoint = self.root.parent / "lane-questions.sqlite"
        pin, _ = self.enterContext(skill_fixture())
        self.enterContext(patch("foreman.runner.load_config", return_value=pin))
        self.enterContext(
            patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": str(cap)})
        )

        def lane_handler(workspace):
            def run(stage, model, state, prompt):
                if stage == "implement_proof":
                    return Outcome(
                        "ran", {"controls": [], "fixtures": []}, usage=SCRIPTED_USAGE
                    )
                title = PlanState.model_validate(state["plan"]).slices[0]["title"]
                item = next(item for item in self.items if item.title == title)
                question = builder(item, workspace, state, prompt)
                if question is not None:
                    return Outcome(
                        "ran",
                        {
                            "implementation": "Waiting for a drawing answer.",
                            "human_question": question,
                            "equivalent_mutations": [],
                            "no_change": None,
                        },
                        usage=SCRIPTED_USAGE,
                    )
                if item.files:
                    self.edit(item, workspace.root)
                answer = script(stage, model, state, prompt)
                if not item.files:
                    return replace(
                        answer,
                        output={
                            **answer.output,
                            "no_change": "The acceptance already holds.",
                        },
                    )
                return answer

            return run

        run = LiveRun(forge, self.parent, lane_handler=lane_handler)

        def dispatch(stage, model, state, prompt):
            if stage in {"trace_write", "trace_check"}:
                return trace(stage)
            return script(stage, model, state, prompt)

        def walk(*, wake=False):
            return run_live_delivery(
                repo=repo,
                issue=7,
                checkpoint=checkpoint,
                run=run,
                dispatcher=dispatch,
                wake=wake,
            )

        def deliver(
            body, *, login="fixture-owner", action="created", number=7, post=True
        ):
            if post:
                forge.ruling(body, login)
            event = comment(body, login=login, action=action, number=number)
            event["repository"]["full_name"] = repo
            payload = json.dumps(event).encode()
            secret = b"fixture webhook"
            signed = "sha256=" + hmac.digest(secret, payload, "sha256").hex()
            return receive(
                "issue_comment",
                signed,
                payload,
                secret,
                CheckpointRuns(checkpoint),
                lambda _: None,
            )

        admitted = walk()
        self.assertEqual(admitted["stop"], "needs_human", admitted)
        approval = re.search(r"approve [0-9a-f ]{146}", admitted["halt_detail"])[0]
        marker = self.question_marker(admitted["halt_detail"])
        self.assertEqual(deliver(f"{marker}\n{approval}"), [Accepted("wake", repo, 7)])
        return forge, walk, deliver, drawing

    @staticmethod
    def question_marker(text):
        return re.search(r"foreman answer [0-9a-f-]{71}", text)[0]

    def failed_check_fixture(self, failures, *, cap):
        calls = []
        counts = Counter()
        failing = set()
        check = LaneWorkspace.check

        def builder(item, workspace, state, prompt):
            calls.append((item, state["dispatch_plan"]["budget_usd"]))
            counts[item] += 1
            if counts[item] <= failures.get(item, 0):
                failing.add(workspace.root)
            if item == self.items[3]:
                return (
                    "proof.md · Should the consumer proceed with the confirmed inputs?"
                )
            return None

        def check_candidate(workspace, **kwargs):
            evidence = check(workspace, **kwargs)
            if workspace.root in failing:
                failing.remove(workspace.root)
                return replace(evidence, exit=1)
            return evidence

        self.enterContext(patch.object(LaneWorkspace, "check", check_candidate))
        forge, walk, _, _ = self.delivery_fixture(builder, cap=cap)
        return forge, walk, calls

    def test_im25_recovered_sibling_failures_do_not_add_up_to_a_halt(self):
        early, late, other, consumer, _ = self.items
        _, walk, calls = self.failed_check_fixture({early: 1, other: 2}, cap=2)

        result = walk(wake=True)

        self.assertEqual(result["stop"], "needs_human", result.get("halt_detail"))
        self.assertEqual(
            Counter(item for item, _ in calls),
            {early: 2, late: 1, other: 3, consumer: 1},
        )
        self.assertEqual(result["checks"].verify_failures, 0)
        first, second, independent, *_ = result["plan"].batch_issues
        cursors = result["lane_build"].cursors
        self.assertEqual(set(cursors["alpha"].checks.slice_proofs), {first, second})
        self.assertEqual(set(cursors["beta"].checks.slice_proofs), {independent})

    def test_im25_exhausted_slice_drains_independent_work_and_ready_resumes_it(self):
        early, late, other, consumer, _ = self.items
        dependent = replace(self.plan.lanes[-1], prerequisites=(late, other))
        self.plan = replace(self.plan, lanes=(*self.plan.lanes[:-1], dependent))
        forge, walk, calls = self.failed_check_fixture({early: 2, late: 4}, cap=1)

        halted = walk(wake=True)

        self.assertEqual(halted["stop"], Halt.failed_check_cap)
        self.assertEqual(halted["steps"][-1], "implement.prepare")
        first, second, independent, *_ = halted["plan"].batch_issues
        self.assertIn(f"Slice #{second}", halted["halt_detail"])
        self.assertEqual(
            [item for item, _ in calls], [early] * 3 + [late] * 3 + [other]
        )
        self.assertFalse(forge.opened)
        self.assertEqual(halted["checks"].verify_failures, 0)
        cursors = halted["lane_build"].cursors
        alpha, beta = cursors["alpha"], cursors["beta"]
        self.assertEqual(alpha.next, LaneNext(slice=1, step="edit"))
        self.assertEqual(alpha.checks.verify_failures, 3)
        self.assertEqual(set(alpha.checks.slice_proofs), {first})
        self.assertEqual(beta.next.slice, 1)
        self.assertEqual(set(beta.checks.slice_proofs), {independent})
        self.assertIsNotNone(beta.work.published_head)
        self.assertEqual(
            self.parent.remote_head(beta.work.branch), beta.work.published_head
        )
        self.assertEqual(cursors["consumer"].next, LaneNext())
        attempts = halted["attempts"]
        remaining = Decimal(halted["start"].max_budget_usd) - total_spend(attempts)

        forge.ready_again(7)
        resumed = walk()

        self.assertEqual(resumed["stop"], "needs_human", resumed.get("halt_detail"))
        self.assertEqual(Decimal(calls[7][1]), remaining)
        self.assertEqual([item for item, _ in calls[7:]], [late, late, consumer])
        self.assertEqual(resumed["attempts"][: len(attempts)], attempts)
        self.assertEqual(
            resumed["start"].budget_attempt_offset,
            halted["start"].budget_attempt_offset,
        )
        cursors = resumed["lane_build"].cursors
        self.assertEqual(cursors["beta"], beta)
        self.assertEqual(
            cursors["alpha"].checks.slice_proofs[first],
            alpha.checks.slice_proofs[first],
        )
        self.assertEqual(set(cursors["alpha"].checks.slice_proofs), {first, second})

    def test_im25_ready_renews_integration_allowance_without_rebuilding_lanes(self):
        forge, walk, _, _ = self.delivery_fixture(lambda *args: None, cap=2)
        detail = "Projection fixture diagnosed drift"
        with (
            patch.object(ReplayRig, "preflight"),
            patch("foreman.lane_integration.projection_failure", return_value=detail),
        ):
            first = walk(wake=True)
            self.assertEqual(
                first["stop"], Halt.implementation_rejected, first.get("halt_detail")
            )
            self.assertEqual(first["checks"].verify_failures, 1)
            forge.ready_again(7)
            second = walk()
            self.assertEqual(second["stop"], Halt.implementation_rejected)
            self.assertEqual(second["checks"].verify_failures, 2)
            forge.ready_again(7)
            capped = walk()
            self.assertEqual(capped["stop"], Halt.failed_check_cap)
            self.assertEqual(capped["checks"].verify_failures, 3)
            self.assertEqual(capped["steps"][-1], "implement.prepare")
            forge.ready_again(7)
            resumed = walk()
            self.assertEqual(resumed["stop"], Halt.implementation_rejected)
            self.assertEqual(resumed["checks"].verify_failures, 4)

        self.assertIn(detail, resumed["halt_detail"])
        self.assertEqual(resumed["attempts"], first["attempts"])
        self.assertEqual(resumed["lane_build"], first["lane_build"])
        self.assertFalse(forge.opened)

    def test_tw3_and_tw5_answer_during_a_wave_and_reask_outside_the_drawing(self):
        from foreman.github import DOING_LABEL

        repo = self.parent.repo
        early, late, other, consumer, _ = self.items
        question = (
            "proof.md · current behavior leaves archived rows alone. Example: row 7 stays archived. "
            "Keep row 7 as-is (no migration) or restore it (requires a revised drawing). Recommend keeping it."
        )
        proposed = "Restore archived row 7 too."
        calls = []
        markers = []

        def builder(item, workspace, state, prompt):
            answers = state.get("human_answers", [])
            calls.append(item)
            if item == early:
                self.assertIn("build nothing and ask again", prompt)
                if len(markers) == 0:
                    return question
                if len(markers) == 1:
                    self.assertIn(proposed, answers)
                    return f"{question}\nProposed ruling: {proposed}"
                self.assertIn("Keep archived rows untouched.", answers)
            elif item == other:
                status = forge.status[repo, 7]
                self.assertIn(DOING_LABEL, forge.load_issue(repo, 7)["labels"])
                self.assertIn(question, status)
                self.assertIn(f"Approved drawing `{drawing}`", status)
                self.assertNotIn(proposed, answers)
                self.assertNotIn(consumer, calls)
                markers.append(self.question_marker(status))
                self.assertEqual(
                    deliver(f"{markers[0]}\n{proposed}"), [Accepted("wake", repo, 7)]
                )
            elif item == late:
                self.assertEqual(
                    workspace.container_route(self.base)[0], alpha_container
                )
            elif item == consumer:
                self.assertNotIn(proposed, answers)
                parent = workspace.inspect().head
                self.assertIn(
                    alpha, self.git("show", "-s", "--format=%P", parent).split()
                )
                self.assertIn(
                    beta, self.git("show", "-s", "--format=%P", parent).split()
                )
                return question
            return None

        forge, walk, deliver, drawing = self.delivery_fixture(builder, cap=1)
        gate = walk(wake=True)
        self.assertEqual(gate["stop"], "needs_human", gate)
        self.assertEqual(calls, [early, other, early])
        build = gate["lane_build"]
        beta = build.cursors["beta"].work.published_head
        self.assertEqual(
            self.parent.remote_head(build.cursors["beta"].work.branch), beta
        )
        self.assertIsNotNone(beta)
        self.assertIsNone(build.cursors["alpha"].work.published_head)
        self.assertEqual(build.cursors["consumer"].next, LaneNext())
        self.assertCountEqual(
            [row["stage"] for row in gate["attempts"] if row.get("slice_issue")],
            ["implement", "implement", "implement", "implement_proof"],
        )
        self.assertEqual(
            [
                row["answer"]
                for row in gate["plan"].human_qa
                if row["stage"] == "implement"
            ],
            [proposed],
        )
        status = forge.status[repo, 7]
        self.assertIn(
            f"Ruling from the [parent issue](https://github.com/{repo}/issues/7) (`{markers[0]}`).",
            status,
        )
        self.assertIn(f"Proposed ruling: {proposed}", status)
        (marker,) = re.findall(r"Start with (foreman answer [0-9a-f-]{71})", status)
        self.assertNotEqual(marker, markers[0])
        markers.append(marker)
        self.assertEqual(
            deliver(f"{marker}\nKeep archived rows untouched."),
            [Accepted("wake", repo, 7)],
        )

        # The consumer sees the confirmed early commit, which is an ancestor of alpha's eventual tip.
        push = LiveWorkspace.push
        alpha = None
        alpha_container = None

        def confirmed(workspace, branch, target, **kwargs):
            nonlocal alpha, alpha_container
            push(workspace, branch, target, **kwargs)
            if branch.endswith("/alpha") and alpha is None:
                alpha = workspace.remote_head(branch)
                alpha_container = workspace.container_route(self.base)[0]

        with patch.object(LiveWorkspace, "push", confirmed):
            ready = walk(wake=True)
        self.assertEqual(ready["stop"], "needs_human", ready)
        self.assertEqual(calls, [early, other, early, early, self.items[1], consumer])
        self.assertIn("### Running drawing questions", forge.status[repo, 7])
        (marker,) = re.findall(
            r"Start with (foreman answer [0-9a-f-]{71})", forge.status[repo, 7]
        )
        self.assertEqual(deliver(f"{marker}\ncancel"), [Accepted("wake", repo, 7)])
        cancelled = walk(wake=True)
        self.assertEqual(cancelled["stop"], "cancelled", cancelled)
        self.assertEqual(cancelled["attempts"], ready["attempts"])
        self.assertEqual(
            test_lane_workspace.git(
                self.origin,
                "rev-parse",
                f"refs/heads/{build.cursors['beta'].work.branch}",
            ),
            beta,
        )

    def test_tw4_any_open_marker_can_resume_with_latest_reply_once(self):
        repo = self.parent.repo
        early, _, other, _, _ = self.items
        calls = []
        ruling = "Keep the approved behavior."

        def builder(item, workspace, state, prompt):
            calls.append(item)
            answers = state.get("human_answers", [])
            if item == other and ruling in answers:
                self.assertNotIn("Older reply", answers)
                return None
            return f"Drawing in proof.md. Current behavior for {item.title}. Example 7. Options, costs and recommendation."

        forge, walk, deliver, _ = self.delivery_fixture(builder, cap=2)
        waiting = walk(wake=True)
        self.assertEqual(waiting["stop"], "needs_human", waiting)
        self.assertCountEqual(calls, [early, other])
        alpha, beta = re.findall(
            r"Start with (foreman answer [0-9a-f-]{71})", forge.status[repo, 7]
        )
        self.assertEqual(deliver(f"{alpha}\nFuture answer", login="another-login"), [])
        self.assertEqual(
            deliver(f"{alpha}\nFuture answer", action="edited", post=False), []
        )
        self.assertEqual(deliver(f"{alpha}\nFuture answer", number=101, post=False), [])
        self.assertEqual(deliver(f"{beta}\nOlder reply"), [Accepted("wake", repo, 7)])
        self.assertEqual(deliver(f"{beta}\n{ruling}"), [Accepted("wake", repo, 7)])
        still_waiting = walk(wake=True)
        self.assertEqual(still_waiting["stop"], "needs_human", still_waiting)
        self.assertCountEqual(calls, [early, other, other])
        self.assertIn(f"Start with {alpha}", forge.status[repo, 7])
        self.assertNotIn(f"Start with {beta}", forge.status[repo, 7])
        self.assertEqual(deliver(f"{beta}\n{ruling}", post=False), [])
        self.assertEqual(deliver(f"{beta}\nDifferent stale reply"), [])
        self.assertEqual(still_waiting["start"], waiting["start"])
        forge.ready_again(7)
        unchanged = walk()
        self.assertEqual(unchanged["lane_build"], still_waiting["lane_build"])
        self.assertEqual(unchanged["attempts"], still_waiting["attempts"])
        self.assertEqual(unchanged["start"], still_waiting["start"])

        self.assertEqual(deliver("foreman stop"), [Accepted("wake", repo, 7)])
        cancelled = walk(wake=True)
        self.assertEqual(cancelled["stop"], "cancelled", cancelled)
        self.assertEqual(cancelled["attempts"], still_waiting["attempts"])
        self.assertEqual(cancelled["lane_build"], still_waiting["lane_build"])
        self.assertFalse(forge.opened)

    def test_trace_question_blocks_integration_while_builds_finish(self):
        builds = []
        checks = []

        def builder(item, workspace, state, prompt):
            builds.append(item)

        def trace(stage):
            if stage == "trace_check":
                checks.append(stage)
                return Outcome(
                    "ran",
                    {
                        "checked_trace": None,
                        "corrections": [],
                        "human_question": "proof.md:1. The wave clears. Example: wave 7. "
                        "Keep the empty wave (no cost) or omit it (changes storage). Keep it.",
                    },
                    usage=SCRIPTED_USAGE,
                )
            return scripted_trace(stage)

        forge, walk, deliver, _ = self.delivery_fixture(builder, cap=1, trace=trace)
        waiting = walk(wake=True)
        self.assertEqual(waiting["stop"], "needs_human", waiting)
        self.assertEqual(checks, ["trace_check"])
        self.assertCountEqual(builds, self.items)
        self.assertFalse(forge.opened)
        self.assertFalse(waiting["lane_build"].trace.digest)
        status = forge.status[self.parent.repo, 7]
        self.assertIn("**Trace · Open**", status)
        marker = self.question_marker(status)
        self.assertEqual(
            deliver(f"{marker}\ncancel"), [Accepted("wake", self.parent.repo, 7)]
        )
        self.assertEqual(walk(wake=True)["stop"], "cancelled")

    def test_compiled_graph_replays_lanes_and_authorizes_the_fixed_parent_head(self):
        self.replay_parent(fail_fixed=False)

    def test_tw9_failed_fixed_replay_cannot_request_merge_authorization(self):
        self.replay_parent(fail_fixed=True)

    def replay_parent(self, *, fail_fixed):
        repo = self.parent.repo
        repository = self.parent
        git = self.git
        drawing, slices = self.draw_lane_fixture()

        class Forge(FakeGitHub):
            def load_issue(self, repo, number, *, retry=True):
                issue = super().load_issue(repo, number)
                return {**issue, "author": "fixture-owner"} if number == 7 else issue

            def approved_for_merge(self, repo, number, head, base):
                return number == 12 and base == self.base

            def pull_request_for(self, repo, branch):
                pr = super().pull_request_for(repo, branch)
                if pr is None:
                    return None
                return pr.model_copy(
                    update={
                        "headRefOid": repository.remote_head(branch),
                        "baseRefOid": self.base,
                    }
                )

        forge = Forge(["Ready"])
        forge.base = self.base
        forge.body = f"large plan {drawing} plan.yaml\n\nBuild the parallel fixture."
        forge.settings["FOREMAN_MAX_TOKENS"] = "1000"
        script = ScriptHandler(slices=slices, reviews=["changes", "approve"])
        first_setup = Barrier(3, timeout=20)
        first_calls = Barrier(3)
        prepared = set()
        prepare_container = LaneWorkspace.prepare_container
        completed = Event()
        invoked, verify_heads, opened, pushed = [], [], [], []
        attempts = {}
        trace_calls = []
        replay_heads, review_packets = [], []
        disposition_seed = None
        first_replay = True
        first_post = True
        interrupted = self.items[2].title

        @contextmanager
        def replay_exchange(rig, inputs, head):
            if head:
                replay_heads.append(head)
            integrated = (
                head and len(git("show", "-s", "--format=%P", head).split()) > 1
            )
            broken = integrated or fail_fixed
            observed = [
                {
                    "row": ["implement", "lane_wave", index],
                    "inputs": {},
                    "result": "wrong" if broken else "lanes_advanced",
                    "saved_fields": {"lane_build": {"wave": []}} if index == 1 else {},
                    "effects": {},
                    "next_step": "prepare" if index == 1 else None,
                    "causes": {},
                }
                for index in (1, 2)
            ]
            if fail_fixed and not integrated:
                observed = observed[:1]
            results = iter(
                [
                    *observed,
                    {
                        "final_result": "stopped early"
                        if fail_fixed and not integrated
                        else TRACE_DRAFT["final_result"]
                    },
                ]
            )

            def exchange(operation, payload):
                if operation == "preflight":
                    return b"{}"
                if operation == "replace":
                    self.assertTrue(integrated)
                    return json.dumps(
                        {"next_step": payload.next_step, "residual_effects": {}}
                    ).encode()
                if integrated and not fail_fixed and replay_heads.count(head) == 1:
                    raise RuntimeError("during replay")
                return json.dumps(next(results)).encode()

            yield exchange

        replay = ReplayRig.replay

        def seal_then_interrupt(rig, *args):
            nonlocal first_replay
            sealed = replay(rig, *args)
            if first_replay:
                first_replay = False
                raise RuntimeError("after replay seal")
            return sealed

        post_comment = forge.comment_issue

        def post_then_interrupt(*args, **kwargs):
            nonlocal first_post
            result = post_comment(*args, **kwargs)
            if first_post and kwargs["marker"].startswith("<!-- foreman-verify:"):
                first_post = False
                raise RuntimeError("after Verify publication")
            return result

        def prepare_together(workspace, **kwargs):
            lane = workspace.branch.rsplit("/", 1)[-1]
            if lane in {"alpha", "beta"} and lane not in prepared:
                prepared.add(lane)
                first_setup.wait()
            prepare_container(workspace, **kwargs)

        def implement(item, stage, model, state, prompt):
            title = item.title
            attempts[title] = attempts.get(title, 0) + 1
            invoked.append(title)
            if title in {self.items[0].title, interrupted} and attempts[title] == 1:
                first_calls.wait(20)
                if title == interrupted:
                    self.assertTrue(completed.wait(20))
                    raise RuntimeError("worker interrupted")
            root = Path(RunState.model_validate(state["run"]).workspace)
            if item.files:
                self.edit(item, root)
            output = script(stage, model, state, prompt)
            output = replace(
                output,
                output={
                    **output.output,
                    "implementation": f"### What changed and why\n\nBuilt {title}.\n\n"
                    f"### How you can check it\n\nTry the {title} example.",
                },
            )
            if not item.files:
                output = replace(
                    output,
                    output={
                        **output.output,
                        "no_change": "The acceptance already holds on this parent.",
                    },
                )
            if item == self.items[0]:
                completed.set()
            return output

        by_title = {item.title: item for item in self.items}

        def dispatch(stage, model, state, prompt):
            nonlocal disposition_seed
            if stage in {"trace_write", "trace_check"}:
                trace_calls.append(stage)
                self.assertNotIn("resume", state["dispatch_plan"])
                self.assertFalse(state["dispatch_plan"].get("read_roots"))
                pinned = json.loads(prompt.split("\n\nPinned inputs:\n")[1])
                self.assertEqual(
                    set(pinned),
                    {"drawing", "projection", "fixture", "starting_state"}
                    | ({"trace_draft"} if stage == "trace_check" else set()),
                )
                self.assertEqual(
                    pinned["fixture"], ["fixture.json", json.dumps(FIXTURE)]
                )
                self.assertEqual(
                    pinned["projection"], ["projection.md", "Verify the saved wave.\n"]
                )
                self.assertNotIn("Unindexed verification file.", prompt)
                self.assertEqual(
                    pinned["starting_state"], ["starting-state.json", '{"wave": []}']
                )
                if stage == "trace_check":
                    self.assertEqual(pinned["trace_draft"], TRACE_DRAFT)
                    first_calls.wait(20)
                else:
                    first_setup.wait()
                return scripted_trace(stage)
            if stage == "implement":
                (self.root / "items.txt").write_text("item\n")
            result = script(stage, model, state, prompt)
            if stage == "verify":
                verify_heads.append(result.output["tested_head"])
                trace = {
                    "criterion": LARGE_PLAN_TRACE,
                    "result": "passed",
                    "observation": "Fabricated worker audit.",
                    "evidence": "Fabricated worker evidence.",
                }
                result = replace(
                    result,
                    output={
                        **result.output,
                        "criteria": [*result.output["criteria"], trace],
                    },
                )
            if stage == "review" and "as evidence only.\n" in prompt:
                packet = json.JSONDecoder().raw_decode(
                    prompt.split("as evidence only.\n", 1)[1]
                )[0]
                review_packets.append(packet)
                if (
                    packet["replay"]["report"]["identity"]["mode"] == "diagnostic"
                    and result.output["findings"]
                ):
                    (original,) = result.output["findings"]
                    disposition_seed = original
                    first = {**original, "id": "replay-1:code-defect"}
                    second = {
                        **original,
                        "id": "replay-2:code-defect",
                        "summary": "The second wave returned the wrong result.",
                    }
                    note = {
                        **original,
                        "id": "rig-note",
                        "summary": "The rig returned an advisory note.",
                        "weight": {
                            "path": "Replay records a fixture note.",
                            "likelihood": "some runs",
                            "cost": "misleading text",
                        },
                        "demonstration": None,
                    }
                    result = replace(
                        result,
                        output={**result.output, "findings": [first, second, note]},
                    )
                elif packet["mismatches"] and "Answer pass (a) only." in prompt:
                    notes = [
                        {
                            **disposition_seed,
                            "id": f"{key}:rig-error",
                            "summary": "The rig stopped before completing.",
                            "demonstration": None,
                        }
                        for key in packet["mismatches"]
                    ]
                    result = replace(
                        result, output={**result.output, "findings": notes}
                    )
            return result

        def lane_handler(workspace):
            def run(stage, model, state, prompt):
                if stage == "implement_proof":
                    return Outcome(
                        "ran", {"controls": [], "fixtures": []}, usage=SCRIPTED_USAGE
                    )
                title = PlanState.model_validate(state["plan"]).slices[0]["title"]
                self.assertEqual(
                    Path(RunState.model_validate(state["run"]).workspace),
                    workspace.root,
                )
                return implement(by_title[title], stage, model, state, prompt)

            return run

        checkpoint = self.root.parent / "parallel.sqlite"
        pin, _ = self.enterContext(skill_fixture())
        self.enterContext(patch("foreman.runner.load_config", return_value=pin))
        self.enterContext(patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "2"}))
        self.enterContext(patch.object(ReplayRig, "_open", replay_exchange))
        self.enterContext(patch.object(ReplayRig, "replay", seal_then_interrupt))
        self.enterContext(
            patch.object(forge, "comment_issue", side_effect=post_then_interrupt)
        )
        run = LiveRun(forge, self.parent, lane_handler=lane_handler)

        def walk(*, wake=False):
            return run_live_delivery(
                repo=repo,
                issue=7,
                checkpoint=checkpoint,
                run=run,
                dispatcher=dispatch,
                wake=wake,
            )

        def reply(question, answer):
            marker = re.search(r"foreman answer [0-9a-f-]{71}", question)[0]
            event = comment(f"{marker}\n{answer}", number=7)
            event["repository"]["full_name"] = repo
            payload = json.dumps(event).encode()
            secret = b"fixture webhook"
            signed = "sha256=" + hmac.digest(secret, payload, "sha256").hex()
            accepted = receive(
                "issue_comment",
                signed,
                payload,
                secret,
                CheckpointRuns(checkpoint),
                lambda _: None,
            )
            if accepted:
                forge.answer(question, answer)
            return accepted

        admitted = walk()
        self.assertEqual(admitted["stop"], "needs_human", admitted)
        approval = re.search(r"approve [0-9a-f ]{146}", admitted["halt_detail"])[0]
        self.assertEqual(
            reply(admitted["halt_detail"], approval), [Accepted("wake", repo, 7)]
        )

        with patch.object(LaneWorkspace, "prepare_container", prepare_together):
            with self.assertRaisesRegex(RuntimeError, "worker interrupted"):
                walk(wake=True)
        self.assertEqual(prepared, {"alpha", "beta"})
        forge.settings["FOREMAN_MAX_TOKENS"] = "3000"
        forge.settings["FOREMAN_MAX_BUDGET_USD"] = "10"
        forge.ready_again(7)
        push = LiveWorkspace.push
        fast_forward = self.parent.fast_forward
        open_request = forge.open_pull_request

        def push_with_crash(workspace, branch, target, **kwargs):
            push(workspace, branch, target, **kwargs)
            pushed.append((branch, workspace.remote_head(branch)))
            if (
                isinstance(workspace, LaneWorkspace)
                and branch.endswith("/alpha")
                and sum(value == branch for value, _ in pushed) == 1
            ):
                raise WorkspaceError("lost lane push response")
            if (
                workspace is self.parent
                and len([value for value, _ in pushed if value == branch]) == 1
            ):
                raise RuntimeError("crash after parent push")

        def commit_with_crash(head):
            fast_forward(head)
            raise RuntimeError("crash after integration commit")

        def open_with_crash(*args):
            open_request(*args)
            opened.append(args)
            raise RuntimeError("crash after PR open")

        with patch.object(LiveWorkspace, "push", push_with_crash):
            if not fail_fixed:
                with patch.object(
                    ReplayRig,
                    "preflight",
                    side_effect=ContainerUnavailable("replay image unavailable"),
                ):
                    blocked = walk()
                self.assertEqual(blocked["halt"], Halt.env_unavailable)
                self.assertIsNone(self.parent.remote_head(blocked["work"].branch))
                self.assertFalse(opened)
                forge.ready_again(7)
            with patch.object(
                self.parent, "fast_forward", side_effect=commit_with_crash
            ):
                with self.assertRaisesRegex(RuntimeError, "after integration commit"):
                    walk()
            integration = self.parent.inspect().head
            branch = self.parent.inspect().branch
            self.assertIsNone(self.parent.remote_head(branch))
            forge.ready_again(7)
            with self.assertRaisesRegex(RuntimeError, "after parent push"):
                walk()
            self.assertEqual(self.parent.remote_head(branch), integration)
            forge.ready_again(7)
            with patch.object(forge, "open_pull_request", side_effect=open_with_crash):
                with self.assertRaisesRegex(RuntimeError, "after PR open"):
                    walk()
            forge.ready_again(7)
            with patch.object(
                forge,
                "open_pull_request",
                side_effect=AssertionError("a second PR was opened"),
            ):
                if not fail_fixed:
                    with self.assertRaisesRegex(RuntimeError, "during replay"):
                        walk()
                    forge.ready_again(7)
                with self.assertRaisesRegex(RuntimeError, "after replay seal"):
                    walk()
                forge.ready_again(7)
                with self.assertRaisesRegex(RuntimeError, "after Verify publication"):
                    walk()
                forge.ready_again(7)
                gate = walk()

        fixed = gate["work"].published_head
        self.assertEqual(
            replay_heads,
            [integration, fixed] if fail_fixed else [integration, integration, fixed],
        )
        first_packet, fixed_packet = review_packets[0], review_packets[-1]
        first_report, fixed_report = (
            first_packet["replay"]["report"],
            fixed_packet["replay"]["report"],
        )
        self.assertEqual(
            [row["kind"] for row in first_report["failures"]], ["first", "first"]
        )
        self.assertEqual(len(first_report["stand_ins"]), 2)
        self.assertEqual(fixed_report["identity"]["mode"], "unaided")
        self.assertEqual(fixed_report["stand_ins"], [])
        for key in ("trace", "fixture", "starting_state"):
            self.assertEqual(
                first_report["identity"][key], fixed_report["identity"][key]
            )
        self.assertEqual(
            gate["verify"].synthetic["digest"], fixed_packet["replay"]["digest"]
        )
        evidence = [
            body for body in forge.comments[repo, 12] if "<!-- foreman-verify:" in body
        ]
        self.assertEqual(len(evidence), 2)
        self.assertIn("unverified: Large-plan synthetic trace", evidence[0])
        self.assertIn("Sealed replay report", evidence[0])
        self.assertIn(first_packet["replay"]["digest"], evidence[0])
        posted_review = str(forge.reviews[0])
        self.assertIn(
            "Replay disposition replay-1, code defect. implement.lane_wave.1",
            posted_review,
        )
        self.assertIn(
            "Replay disposition replay-2, code defect. implement.lane_wave.2",
            posted_review,
        )
        self.assertNotIn("Fabricated worker audit", "".join(evidence))
        if fail_fixed:
            self.assertEqual(gate["halt"], Halt.merge_not_armed, gate)
            self.assertIn("implement.lane_wave.1", gate["halt_detail"])
            self.assertIn(
                "Unexercised rows: implement.lane_wave.2", gate["halt_detail"]
            )
            self.assertFalse(forge.merge_calls)
            self.assertEqual(len(opened), 1)
            return
        self.assertEqual(gate["stop"], "needs_human", gate)
        self.assertNotEqual(fixed, integration)
        self.assertEqual(verify_heads, [integration, fixed])
        self.assertEqual([review[2] for review in forge.reviews], [integration, fixed])
        self.assertEqual(len(opened), 1)
        self.assertEqual(
            opened[0][-1].splitlines()[:6],
            ["Closes #7", *(f"Closes #{child}" for child in gate["plan"].batch_issues)],
        )
        self.assertIn("### What changed", opened[0][-1])
        self.assertNotIn(
            "The builder supplied no success or failure example", opened[0][-1]
        )
        for item in self.items:
            self.assertIn(f"Try the {item.title} example.", opened[0][-1])
        children = dict(
            zip(
                (item["title"] for item in gate["plan"].build_slices),
                gate["plan"].batch_issues,
                strict=True,
            )
        )
        lane_build = gate["lane_build"]
        self.assertEqual(trace_calls, ["trace_write", "trace_check"])
        trace = lane_build.trace
        self.assertEqual(trace.digest, spec_digest(CHECKED_TRACE))
        with sqlite3.connect(checkpoint) as connection:
            evidence = AttemptJournal(connection).read(trace.checker_receipt)
        self.assertEqual(evidence.outcome.output["checked_trace"], CHECKED_TRACE)
        trace_attempts = [
            row for row in gate["attempts"] if row["stage"].startswith("trace_")
        ]
        self.assertEqual(
            [row["attempt_id"] for row in trace_attempts],
            [trace.writer_receipt, trace.checker_receipt],
        )
        self.assertTrue(all("slice_issue" not in row for row in trace_attempts))
        heads = [
            lane_build.cursors[lane.id].work.published_head for lane in self.plan.lanes
        ]
        self.assertEqual(
            git("show", "-s", "--format=%P", integration).split(), [self.base, *heads]
        )
        trailers = git(
            "log",
            "--format=%(trailers:key=Foreman-Slice,valueonly)",
            f"{self.base}..{integration}",
        ).split()
        self.assertCountEqual(trailers, [f"#{child}" for child in children.values()])
        self.assertEqual(
            git("show", "-s", "--format=%(trailers:key=Foreman-Slice)", integration), ""
        )
        self.assertEqual(git("show", "-s", "--format=%P", fixed), integration)
        consumer_rows = self.parent.slice_history(self.base, heads[-1])
        start = next(
            parent
            for _, parent, label in consumer_rows
            if label == f"#{children['Consumer']}"
        )
        alpha_start = next(
            sha
            for sha, _, label in self.parent.slice_history(self.base, heads[0])
            if label == f"#{children['Early work']}"
        )
        pins = {"Early work": alpha_start, "Other work": heads[1]}
        self.assertEqual(
            git("show", "-s", "--format=%P", start).split(),
            [pins[title] for title in children if title in pins],
        )
        self.assertIsNone(self.parent.tracked_file(start, "later.txt"))
        self.assertEqual(attempts[interrupted], 2)
        self.assertEqual(attempts[self.items[0].title], 1)
        charges = [row for row in gate["attempts"] if row.get("slice_issue")]
        self.assertCountEqual(
            [
                row["slice_issue"]
                for row in charges
                if row["stage"] == "implement_proof"
            ],
            children.values(),
        )
        builders = [row for row in charges if row["stage"] == "implement"]
        self.assertEqual(len(builders), len(children) + 1)
        lane_models = {row["model"] for row in builders if row["outcome"] == "ran"}
        first_review = gate["review"].review_findings[0]
        self.assertEqual(
            {item["id"] for item in first_review["findings"]},
            {"replay-1:code-defect", "replay-2:code-defect", "rig-note"},
        )
        self.assertEqual(
            set(first_review["provenance"]["a"]["contributors"]), lane_models
        )
        self.assertEqual(len({row["attempt_id"] for row in charges}), len(charges))
        for number in children.values():
            self.assertIn(f"Lane head: #{number} ", forge.status[repo, 7])
        self.assertEqual([row["outcome"] for row in charges].count("interrupted"), 1)
        self.assertEqual(
            [head for ref, head in pushed if ref == branch], [integration, fixed]
        )
        self.assertEqual(reply(gate["halt_detail"], f"merge {integration}"), [])
        self.assertEqual(forge.merge_calls, [])
        self.assertEqual(
            reply(gate["halt_detail"], f"merge {fixed}"), [Accepted("wake", repo, 7)]
        )
        final = walk(wake=True)
        self.assertEqual(final["stop"], "merged", final)
        self.assertEqual(forge.merge_calls, [(repo, 7, branch, fixed)])
        walk(wake=True)
        self.assertEqual(len(forge.merge_calls), 1)


class FinalCandidateProofTest(TestCase):
    def setUp(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        root = self.parent.root
        check = (
            "from pathlib import Path\n"
            "import runpy, sys, xml.etree.ElementTree as xml\n"
            "sys.path.insert(0, str(Path.cwd()))\n"
            "source = Path('listing.py')\n"
            "if source.is_file():\n"
            "    compile(source.read_text(), str(source), 'exec')\n"
            "suite = xml.Element('testsuite', name='slice')\n"
            "for path in sorted(Path.cwd().glob('test_*.py')):\n"
            "    case = xml.SubElement(suite, 'testcase', file=path.name, name='behavior')\n"
            "    try:\n"
            "        runpy.run_path(str(path))['behavior']()\n"
            "    except AssertionError as failure:\n"
            "        xml.SubElement(case, 'failure', type='AssertionError', message=str(failure))\n"
            "    except Exception as failure:\n"
            "        xml.SubElement(case, 'error', type=type(failure).__name__, message=str(failure))\n"
            "Path('reports').mkdir(exist_ok=True)\n"
            f"xml.ElementTree(suite).write({TEST_REPORT!r})\n"
            "sys.exit(int(any(len(case) for case in suite)))\n"
        )
        (root / ".foreman" / "behavior_check.py").write_text(check)
        command = "python3 -B .foreman/behavior_check.py"
        (root / CONTRACT_PATH).write_bytes(contract_text(command))
        self.parent.commit("Pin fixture behavior check")
        self.base = self.parent.inspect().head
        self.start = StartSettings(
            human_login="fixture-owner", max_tokens=100, max_budget_usd="1"
        )
        self.journal = AttemptJournal(
            self.enterContext(sqlite3.connect(":memory:", check_same_thread=False))
        )

    def fixture(self, mode, *, proof_kind="test", include_drive=False):
        test = "test_listing.py"
        source = "listing.py"
        branch = test_lane_workspace.PARENT_BRANCH
        files = (source,) if proof_kind == "drive" else (source, test)
        item = LaneSlice("Build sorted listing", files, 11)
        lane = BuildLane(f"listing-{mode}", (item,), ())
        plan = LanePlan((lane,), Integration(None, (), None))
        workspace = LaneWorkspace(self.parent, branch, lane.id)
        workspace.open(self.base)
        base = workspace.check(base=self.base, log=None)
        self.assertEqual(base.exit, 0)
        source_text = (
            "def list_ids():\n    ids = ['leon', 'legistar']\n    return sorted(ids)\n"
        )
        static = "from listing import list_ids\n"
        dynamic = "from importlib import import_module\nlist_ids = import_module('listing').list_ids\n"
        correct = "def behavior():\n    assert list_ids() == ['legistar', 'leon']\n"
        buggy = correct.replace("['legistar', 'leon']", "['leon', 'legistar']")
        weak = "def behavior():\n    assert len(list_ids()) == 2\n"
        verifier = {
            "fixtures": [],
            "controls": [
                {
                    "path": source,
                    "original": "return sorted(ids)",
                    "replacement": "import missing_listing_module"
                    if mode == "loader"
                    else "return list(ids)",
                    "assertions": [
                        {
                            "path": test,
                            "test_id": json.dumps([test, ["slice"], "", "behavior"]),
                            "criterion": "#11 criterion 1",
                        },
                    ],
                }
            ],
        }
        if proof_kind == "drive":
            verifier["controls"] = []
        calls = []

        def dispatch(stage, caller, owned):
            def handle(stage, model, state, prompt):
                calls.append(stage)
                if stage == "implement_proof":
                    self.assertEqual(state["checks"].checked_tree, workspace.tree(None))
                    return Outcome("ran", verifier, usage=SCRIPTED_USAGE)
                question = None
                (workspace.root / source).write_text(source_text)
                test_text = static + correct
                if mode == "answer" and not state.get("human_answers"):
                    test_text = static + buggy
                    question = "The drawing requires sorted output. Should the fixture expect legistar before leon?"
                elif mode == "answer":
                    self.assertEqual(
                        state["human_answers"], ["Use alphabetical order."]
                    )
                    self.assertEqual(
                        (workspace.root / test).read_text(), static + buggy
                    )
                elif mode == "imports":
                    self.assertEqual(
                        (workspace.root / test).read_text(), dynamic + correct
                    )
                elif mode == "weak":
                    test_text = static + weak
                if test in files:
                    (workspace.root / test).write_text(test_text)
                return Outcome(
                    "ran",
                    {
                        "implementation": "Build the sorted listing.",
                        "human_question": question,
                        "no_change": None,
                        "equivalent_mutations": [],
                    },
                    usage=SCRIPTED_USAGE,
                )

            return DispatchRun(
                handle,
                workspace,
                self.journal,
                "skills",
                stage == "implement",
                lambda: {
                    "models": [GPT if stage == "implement" else CLAUDE],
                    "target": None,
                    "instruction": "",
                    "methods": [],
                    "scope": None,
                },
                lambda *_: None,
                self.start,
                owned,
            )

        def apply(stage, state, receipt):
            parsed = ImplementOutput.model_validate(receipt["output"])
            return {
                "models_used": {"implement": GPT},
                "human_question": parsed.human_question or "",
            }

        forge = FakeGitHub(["Ready"])
        local = StageRun(workspace, forge, None, 3, dispatch, apply, start=self.start)
        parent = replace(local, workspace=self.parent, for_lane=lambda *_: local)
        state = state_for(plan, base=self.base)
        state["work"] = WorkState(branch=branch, base="main")
        criteria = []
        if proof_kind != "drive":
            proof = {"kind": proof_kind}
            if proof_kind == "contract":
                proof.update(repository="test/catalog", assumption="IDs are strings.")
            criteria.append(
                {
                    "text": "The listing returns IDs in alphabetical order.",
                    "proof": proof,
                }
            )
        if include_drive or proof_kind == "drive":
            criteria.append(
                {
                    "text": "The operator sees the listing in the app.",
                    "proof": {"kind": "drive", "not_drivable": None},
                }
            )
        state["plan"].slices[0]["criteria"] = criteria
        work = WorkState(branch=workspace.branch, base="main", attempt_head=self.base)
        if mode == "imports":
            (workspace.root / test).write_text(dynamic + correct)
            work = work.model_copy(
                update={"owned": dispatch("implement", state, "").fingerprint()}
            )
        state["lane_build"] = LaneBuild(
            cursors={
                lane.id: LaneCursor(
                    next=LaneNext(step="edit"),
                    work=work,
                    checks=ChecksState(base_tests=base.report()),
                ),
            }
        )

        def advance(current):
            steps = lane_steps(parent, plan, branch)
            ready = applied(current, prepare_wave(current, parent, plan, steps))
            return applied(ready, run_wave(ready, parent, plan, steps))

        return state, plan, lane, workspace, forge, calls, advance

    def test_IM26_drive_criteria_do_not_require_assertions_to_publish(self):
        for kind in ("test", "contract", "drive"):
            with self.subTest(proof_kind=kind):
                state, _, lane, workspace, _, _, advance = self.fixture(
                    f"sorted-{kind}", proof_kind=kind, include_drive=True
                )
                for _ in range(4):
                    state = advance(state)
                cursor = state["lane_build"].cursors[lane.id]
                paths = () if kind == "drive" else ("test_listing.py",)
                self.assert_published(workspace, cursor, paths=paths)
                self.assertEqual(
                    [test.criterion for test in cursor.checks.slice_proofs[11].tests],
                    [] if kind == "drive" else ["#11 criterion 1"],
                )

    def test_IM26_answer_resumes_edit_of_the_same_assertion_and_publishes(self):
        state, plan, lane, workspace, forge, calls, advance = self.fixture("answer")
        asked = advance(state)
        cursor = asked["lane_build"].cursors[lane.id]
        self.assertEqual(cursor.next.step, "edit")
        self.assertIn("fixture expect legistar", cursor.question)
        self.assertIsNone(workspace.remote_head(workspace.branch))
        (question,) = lane_questions(asked, plan)
        forge.ruling(f"{question.prompt.answer_marker}\nUse alphabetical order.")
        checked = advance(asked)
        self.assertEqual(checked["lane_build"].cursors[lane.id].next.step, "mutate")
        published = advance(advance(advance(checked)))
        final = published["lane_build"].cursors[lane.id]
        self.assertEqual(calls, ["implement", "implement", "implement_proof"])
        self.assert_published(workspace, final)

    def test_IM26_static_import_replaces_computed_import_within_the_same_write_set(
        self,
    ):
        state, _, lane, workspace, _, calls, advance = self.fixture("imports")
        for _ in range(4):
            state = advance(state)
            self.assertNotIn("halt", state, state.get("halt_detail"))
        cursor = state["lane_build"].cursors[lane.id]
        self.assertEqual(calls, ["implement", "implement_proof"])
        self.assert_published(workspace, cursor)
        self.assertEqual(
            workspace.changed_files(self.base, cursor.work.published_head),
            {"listing.py", "test_listing.py"},
        )
        self.assertIn(
            "from listing import list_ids",
            (workspace.root / "test_listing.py").read_text(),
        )

    def test_IM26_surviving_or_loader_control_cannot_publish(self):
        for mode in ("weak", "loader"):
            with self.subTest(mode=mode):
                state, _, lane, workspace, _, _, advance = self.fixture(mode)
                green = advance(state)
                self.assertEqual(
                    green["lane_build"].cursors[lane.id].next.step, "mutate"
                )
                rejected = advance(green)
                cursor = rejected["lane_build"].cursors[lane.id]
                self.assertEqual(cursor.next.step, "edit")
                self.assertIn(
                    "must fail the named assertions", cursor.checks.failure_output
                )
                self.assertEqual(cursor.checks.slice_proofs, {})
                self.assertIsNone(workspace.remote_head(workspace.branch))

    def test_IM26_failing_earlier_assertion_blocks_the_next_slice(self):
        failure = self.check_next_slice(
            "imports", "def list_ids():\n    return ['leon', 'legistar']\n"
        )
        self.assertIn("test_listing.py", failure)

    def test_build_failure_before_junit_names_compiler_error_without_missing_test_ids(
        self,
    ):
        failure = self.check_next_slice("build", "def list_ids(:\n    return []\n")
        self.assertIn(
            f"failed before producing JUnit output for {TEST_REPORT}.",
            failure,
        )
        self.assertIn("SyntaxError: invalid syntax", failure)
        self.assertNotIn("(missing)", failure)
        self.assertNotIn("#11 criterion", failure)

    def check_next_slice(self, mode, source):
        state, _, lane, workspace, forge, _, advance = self.fixture(mode)
        for _ in range(4):
            state = advance(state)
        cursor = state["lane_build"].cursors[lane.id]
        self.assert_published(workspace, cursor)
        parent = cursor.work.published_head
        baseline = workspace.check(base=self.base, log=None)
        (workspace.root / "listing.py").write_text(source)
        work = WorkState(
            branch=workspace.branch,
            base="main",
            attempt_head=parent,
            published_head=parent,
            built=True,
            candidate={"tree": workspace.tree(None)},
        )
        plan = state["plan"].model_copy(
            update={
                "batch_issues": [12],
                "slices": [
                    {**state["plan"].slices[0], "files": ["listing.py"]},
                ],
            }
        )
        run = StageRun(workspace, forge, None, 3, Mock(), Mock(), start=self.start)
        edit = implement.edit(
            {
                **state,
                "work": work,
                "plan": plan,
                "checks": cursor.checks.for_attempt().model_copy(
                    update={"base_tests": baseline.report()}
                ),
            },
            run,
            prior_proofs=[cursor.checks.slice_proofs[11]],
        )
        self.assertEqual(edit["checks"].verify, "fail")
        self.assertEqual(workspace.remote_head(workspace.branch), parent)
        self.assertEqual(
            workspace.changed_files(parent, workspace.tree(None)), {"listing.py"}
        )
        return edit["checks"].failure_output

    def assert_published(self, workspace, cursor, *, paths=("test_listing.py",)):
        head = workspace.remote_head(workspace.branch)
        self.assertIsNotNone(head)
        self.assertEqual(head, cursor.work.published_head)
        proof = cursor.checks.slice_proofs[11]
        self.assertEqual(proof.tree, workspace.tree(head))
        self.assertEqual(proof.paths, list(paths))
        self.assertIn("return sorted(ids)", (workspace.root / "listing.py").read_text())
