import tests

from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, get_ident
from unittest import TestCase
from unittest.mock import Mock, patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

import test_lane_workspace
from foreman.adapters import Outcome
from foreman.budget import budget_stop, reservation_with_known_charges
from foreman.delivery import LiveRun, compile_delivery
from foreman.dispatch import DispatchRun
from foreman.dry_run import DryRun, SCRIPTED_USAGE, ScriptHandler
from foreman.lane_steps import lane_steps
from foreman.lane_wave import LaneSteps, prepare_wave, resume_lane_build, run_wave
from foreman.lane_workspace import LaneWorkspace
from foreman.lanes import BuildLane, Integration, LanePlan, LaneSlice
from foreman.outcomes import Halt
from foreman.report import run_report
from foreman.runner import IssueLocked, _reported_heads, calls_under_way, issue_lock, run_live_delivery, saved_run
from foreman.stage_output import HumanPrompt
from foreman.state import (SCHEMA_VERSION, ChecksState, DeliveryState, LaneBuild, LaneCursor, LaneHalt, LaneNext, PlanState, ReviewState, RunState,
                           StartSettings, WorkState, checkpoint_serializer)
from foreman.steps import StageRun
from foreman.worker import AttemptJournal, WorkerResult, worker_lock
from foreman.workspace import WorkspaceError
from test_runner import FakeGitHub
from tests.skill_fixture import skill_fixture


PLAN = LanePlan(tuple(BuildLane(name, (LaneSlice(name, (f"{name}.txt",), number),), ())
                      for number, name in enumerate(("alpha", "beta", "gamma"), 11)),
                Integration(None, (), None))
CLAUDE = "claude-opus-5-5-high"
GPT = "gpt-6.2-sol-high"


def state_for(lanes=PLAN, *, base="a" * 40):
    spec = ScriptHandler().slice
    return {
        "run": RunState(repo="test/repo", issue=7, base_branch="main", base_sha=base,
                        request=f"Build\n\nlarge plan {base} plan.yaml"),
        "plan": PlanState(batch_issues=[item.issue for lane in lanes.lanes for item in lane.slices],
                          slices=[{**spec, "title": item.title, "files": list(item.files)}
                                  for lane in lanes.lanes for item in lane.slices]),
        "review": ReviewState(review_run_id="test-run"),
        "checks": ChecksState(),
    }


def applied(state, update):
    return {**state, **update, "attempts": [*state.get("attempts", []), *update.get("attempts", [])]}


class WaveTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "2", "XDG_RUNTIME_DIR": str(self.root)}))
        connection = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(connection.close)
        self.journal = AttemptJournal(connection)
        self.calls = []
        self.advanced = []
        self.worker = lambda lane, caller: Outcome("ran", {"lane": lane}, usage=SCRIPTED_USAGE)
        self.workspaces = {lane.id: DryRun(root=self.root / lane.id, branch=lane.id, head="a" * 40)
                           for lane in PLAN.lanes}
        self.models = {lane.id: CLAUDE for lane in PLAN.lanes}
        self.start = StartSettings(max_tokens=11, max_budget_usd="0.03", human_login="owner")
        self.dry = DryRun()
        self.run = StageRun(self.dry, self.dry, None, 3, Mock(), Mock(), start=self.start)
        self.steps = LaneSteps(self.dispatch, self.advance)

    def dispatch(self, lane, caller, stage):
        workspace = self.workspaces[lane.id]

        def handle(stage, model, projected, prompt):
            self.calls.append((lane.id, projected["dispatch_plan"]["budget_usd"]))
            return self.worker(lane.id, projected)

        return DispatchRun(handle, workspace, self.journal, "skills", True,
                           lambda: {"models": [self.models[lane.id]], "target": None, "instruction": "", "methods": [], "scope": None},
                           lambda plan, model, output: None, self.start, caller["work"].owned)

    def advance(self, lane, state, cursor, result):
        self.advanced.append(lane.id)
        if cursor.next.step == "commit":
            return cursor.model_copy(update={"next": LaneNext(step="publish")})
        payload = result.get("output", {}) if result else {}
        return cursor.model_copy(update={"next": LaneNext(slice=0 if payload.get("question") else 1),
                                         "question": payload.get("question", ""), "dispatch": {}})

    def state(self, **steps):
        return {**state_for(), "lane_build": LaneBuild(cursors={
            lane.id: LaneCursor(next=LaneNext(step=steps.get(lane.id, "edit")),
                                work=WorkState(branch=lane.id, attempt_head="a" * 40))
            for lane in PLAN.lanes
        })}

    def prepare(self, state):
        return applied(state, prepare_wave(state, self.run, PLAN, self.steps))

    def execute(self, state):
        return applied(state, run_wave(state, self.run, PLAN, self.steps))

    def test_cap_isolates_workers_and_settles_in_pinned_order(self):
        both = Barrier(2, timeout=5)
        beta_saved = Event()
        finish = self.journal.finish
        coordinator = get_ident()

        def finished(identity, receipt):
            self.assertEqual(get_ident(), coordinator)
            finish(identity, receipt)
            if receipt.outcome.output["lane"] == "beta":
                beta_saved.set()

        def worker(lane, projected):
            self.assertNotEqual(get_ident(), coordinator)
            self.assertIsNotNone(worker_lock.get())
            self.assertEqual(projected["plan"].batch_issues, [11 if lane == "alpha" else 12])
            workspace = self.workspaces[lane].root
            workspace.mkdir()
            (workspace / "output").write_text(lane)
            both.wait()
            if lane == "alpha":
                self.assertTrue(beta_saved.wait(5))
            return Outcome("ran", {"lane": lane}, usage=SCRIPTED_USAGE)

        self.worker = worker
        ready = self.prepare(self.state())
        self.assertEqual([(turn.lane, turn.call.reservation["work_allowance"], turn.call.reservation["dollar_allowance"])
                          for turn in ready["lane_build"].wave], [("alpha", 6, "0.02"), ("beta", 5, "0.01")])
        self.assertEqual(self.calls, [])
        with patch.object(self.journal, "finish", side_effect=finished), issue_lock("test/repo#7"):
            saved = self.execute(ready)
        self.assertEqual([row["slice_issue"] for row in saved["attempts"]], [11, 12])
        self.assertEqual(self.advanced, ["alpha", "beta"])
        self.assertEqual((self.root / "alpha/output").read_text(), "alpha")
        self.assertEqual((self.root / "beta/output").read_text(), "beta")
        self.assertFalse((self.root / "gamma").exists())
        self.assertEqual([turn.lane for turn in self.prepare(saved)["lane_build"].wave], ["gamma"])

    def test_surviving_worker_keeps_its_inherited_issue_lock(self):
        children = []

        def worker(lane, caller):
            inherited = worker_lock.get()
            children.append(subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                             stdin=subprocess.PIPE, pass_fds=(inherited,)))
            return Outcome("ran", {"lane": lane}, usage=SCRIPTED_USAGE)

        self.worker = worker
        with patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "1"}):
            try:
                with issue_lock("test/repo#7"):
                    self.execute(self.prepare(self.state()))
                with self.assertRaises(IssueLocked), issue_lock("test/repo#7"):
                    self.fail("A replacement coordinator acquired the surviving worker's lock.")
            finally:
                for child in children:
                    child.stdin.close()
                    child.wait(timeout=5)
            with issue_lock("test/repo#7"):
                self.assertEqual(len(children), 1)

    def test_one_active_lane_and_one_metered_share(self):
        with patch.dict(os.environ, {"FOREMAN_MAX_ACTIVE_LANES": "1"}):
            self.assertEqual([turn.lane for turn in self.prepare(self.state())["lane_build"].wave], ["alpha"])
        self.start = self.start.model_copy(update={"max_budget_usd": "0.01"})
        self.run = replace(self.run, start=self.start)
        self.models["gamma"] = GPT
        wave = self.prepare(self.state())["lane_build"].wave
        self.assertEqual([(turn.lane, turn.call.reservation["dollar_allowance"]) for turn in wave],
                         [("alpha", "0.01"), ("gamma", "0")])

    def test_measured_overshoot_and_unknown_charges_survive_unpaid_drain(self):
        for used, renewable in ((SCRIPTED_USAGE.model_copy(update={"input_tokens": 15}), True), (None, False)):
            with self.subTest(renewable=renewable):
                self.start = self.start.model_copy(update={"max_tokens": 4})
                self.run = replace(self.run, start=self.start)
                self.worker = lambda lane, caller: Outcome("ran", {"lane": lane}, usage=used)
                ready = self.prepare(self.state(beta="commit"))
                settled = self.execute(ready)
                [row] = settled["attempts"]
                self.assertEqual(row.get("work_charge"), None if renewable else 4)
                self.assertEqual(settled["lane_build"].cursors["alpha"].next.slice, 1)
                drain = self.prepare(settled)
                self.assertEqual([(turn.lane, turn.step, turn.call) for turn in drain["lane_build"].wave],
                                 [("beta", "publish", None)])
                published = self.execute(drain)
                self.assertEqual(published["lane_build"].cursors["beta"].next.slice, 1)
                halt = self.prepare(published)
                self.assertEqual(halt["halt"], Halt.budget_exceeded)
                self.assertEqual(reservation_with_known_charges(4, self.start.max_budget_usd,
                                                                halt["attempts"], halt["halt_detail"]), renewable)
                self.assertNotIn("gamma", self.advanced)

    def test_crash_before_send_reuses_reservations_and_detaches_finished_receipts(self):
        ready = self.prepare(self.state())
        reserved = [turn.call.reservation["id"] for turn in ready["lane_build"].wave]
        with SqliteSaver.from_conn_string(str(self.root / "checkpoint.sqlite")) as saver:
            saver.serde = checkpoint_serializer()
            graph = StateGraph(DeliveryState)
            graph.add_node("lane_wave", lambda state: run_wave(state, self.run, PLAN, self.steps))
            graph.add_edge(START, "lane_wave").add_edge("lane_wave", END)
            compiled = graph.compile(checkpointer=saver, interrupt_before=["lane_wave"])
            config = {"configurable": {"thread_id": "wave"}}
            compiled.invoke(ready, config, durability="sync")
            saved = compiled.get_state(config)
            self.assertEqual([call.reservation for call in calls_under_way(saved, PLAN)], reserved)
            self.assertEqual([call.running.child for call in calls_under_way(saved, PLAN)], [11, 12])
            self.assertEqual(self.calls, [])
            result = compiled.invoke(None, config, durability="sync")
            self.assertEqual([row["attempt_id"] for row in result["attempts"]], reserved)
            again = compiled.invoke(None, config, durability="sync")
            self.assertEqual(again["attempts"], result["attempts"])
            self.assertEqual(len(self.calls), 2)

    def test_unsent_reservation_is_deferred_when_a_sibling_used_more_than_its_share(self):
        ready = self.prepare(self.state())
        alpha, beta = [turn.call for turn in ready["lane_build"].wave]
        first = PLAN.lanes[0]
        fingerprint = self.dispatch(first, {"work": WorkState()}, "implement").fingerprint()
        self.journal.send(alpha.reservation["id"])
        self.journal.finish(alpha.reservation["id"], WorkerResult(Outcome("ran", {"lane": "alpha"},
                            usage=SCRIPTED_USAGE.model_copy(update={"input_tokens": 20})), fingerprint))
        replayed = self.execute(ready)
        self.assertEqual(self.calls, [])
        self.assertIs(self.journal.read(beta.reservation["id"]), True)
        self.assertEqual(self.advanced, ["alpha"])
        self.assertEqual(self.prepare(replayed)["halt"], Halt.budget_exceeded)

    def test_recovery_charges_sent_and_durable_results_once(self):
        state = self.prepare(self.state())
        alpha, beta = [turn.call for turn in state["lane_build"].wave]
        for call in (alpha, beta):
            self.journal.send(call.reservation["id"])
        lane = PLAN.lanes[1]
        fingerprint = self.dispatch(lane, {"work": WorkState()}, "implement").fingerprint()
        self.journal.finish(beta.reservation["id"], WorkerResult(Outcome("ran", {"lane": "beta"}, usage=SCRIPTED_USAGE), fingerprint))
        result = self.execute(state)
        self.assertEqual(self.calls, [])
        self.assertEqual([(row["outcome"], row["slice_issue"]) for row in result["attempts"]], [("interrupted", 11), ("ran", 12)])
        self.assertEqual(result["attempts"][0]["work_charge"], 6)
        self.assertEqual(self.advanced, ["beta"])
        self.assertFalse(result["lane_build"].wave)
        self.assertEqual(result["halt"], Halt.budget_exceeded)
        raised_tokens = self.start.model_copy(update={"max_tokens": 20})
        raised_both = raised_tokens.model_copy(update={"max_budget_usd": "1"})
        self.assertIsNotNone(resume_lane_build(result["lane_build"], raised_tokens).cursors["alpha"].halt)
        self.assertIsNone(resume_lane_build(result["lane_build"], raised_both).cursors["alpha"].halt)
        self.assertEqual(len(self.execute(result)["attempts"]), 2)

    def test_interrupted_reservation_accepts_caps_raised_before_replay(self):
        ready = self.prepare(self.state())
        alpha, beta = [turn.call for turn in ready["lane_build"].wave]
        self.journal.send(alpha.reservation["id"])
        self.start = self.start.model_copy(update={"max_tokens": 20, "max_budget_usd": "1"})
        self.run = replace(self.run, start=self.start)
        replayed = self.execute(ready)
        self.assertIsNone(replayed.get("halt"))
        self.assertEqual(replayed["attempts"][0]["work_charge"], 6)
        self.assertEqual(self.calls, [])
        self.assertIs(self.journal.read(beta.reservation["id"]), True)
        self.assertEqual([turn.lane for turn in self.prepare(replayed)["lane_build"].wave], ["alpha", "beta"])

    def test_ready_saves_settled_sibling_offset_once_even_after_a_scheduling_crash(self):
        self.worker = lambda lane, caller: Outcome("ran", {"lane": lane},
            usage=SCRIPTED_USAGE.model_copy(update={"input_tokens": 5}))
        halted_wave = self.prepare(self.execute(self.prepare(self.state())))
        self.assertEqual(halted_wave["halt"], Halt.budget_exceeded)
        attempts = halted_wave["attempts"]
        self.assertEqual([row["slice_issue"] for row in attempts], [11, 12])
        caps = self.start.model_copy(update={"human_login": "fixture-owner"})
        thread = "example/engine#7"
        config = {"configurable": {"thread_id": thread}}
        checkpoint = self.root / "ready.sqlite"
        dispatcher = Mock(side_effect=AssertionError("Ready replay should not reach a worker before stream resumes."))
        forge = FakeGitHub(labels=["Ready"])
        forge.settings.update(FOREMAN_MAX_TOKENS=str(caps.max_tokens), FOREMAN_MAX_BUDGET_USD=caps.max_budget_usd)
        run = LiveRun(forge, self.dry)

        with skill_fixture() as (pinned, _), SqliteSaver.from_conn_string(str(checkpoint)) as saver:
            saver.serde = checkpoint_serializer()
            compiled = compile_delivery(dispatcher, pinned, run=run, checkpointer=saver)
            seed = {**halted_wave, "halt": None, "halt_detail": "", "stop": "", "schema_version": SCHEMA_VERSION,
                    "start": caps, "pstack_pin": pinned.pstack.model_dump(), "matt_skills_pin": pinned.matt_skills.model_dump(),
                    "run": halted_wave["run"].model_copy(update={"repo": "Example/Engine", "workspace": str(self.dry.root.resolve())})}
            before_halt = compiled.update_state(config, seed, as_node="spec")
            detail = budget_stop(caps.max_tokens, caps.max_budget_usd, attempts)
            compiled.update_state(before_halt, {"stop": Halt.budget_exceeded, "halt": Halt.budget_exceeded,
                                                "halt_detail": detail}, as_node="implement")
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
            with patch("foreman.runner.compile_delivery", side_effect=compile_at_ready), \
                 patch("foreman.runner.pinned_lanes", return_value=report_plan), \
                 patch("foreman.runner.load_config", return_value=pinned), \
                 patch("foreman.runner._reported_heads", return_value=[]):
                for _ in range(2):
                    forge.ready_again(7)
                    with self.assertRaisesRegex(RuntimeError, "after scheduling Ready"):
                        run_live_delivery(repo="Example/Engine", issue=7, checkpoint=checkpoint, run=run, dispatcher=dispatcher)
                    record = saved_run(checkpoint, thread)
                    self.assertTrue(record.waiting)
                    self.assertEqual(record.result["start"].budget_attempt_offset, len(attempts))
                    self.assertEqual(record.result["attempts"], attempts)
            self.assertEqual(seen, [len(attempts), len(attempts)])
            dispatcher.assert_not_called()

    def test_provider_stop_requires_raising_its_cap_before_any_more_calls(self):
        self.worker = lambda lane, caller: Outcome("budget_exhausted" if lane == "alpha" else "ran",
                                                  {"lane": lane}, usage=SCRIPTED_USAGE)
        halted = self.execute(self.prepare(self.state()))
        self.assertEqual(halted["halt"], Halt.budget_exceeded)
        self.assertEqual(self.advanced, ["beta"])
        self.assertFalse(self.prepare(halted)["lane_build"].wave)
        same = resume_lane_build(halted["lane_build"], self.start)
        raised = resume_lane_build(same, self.start.model_copy(update={"max_budget_usd": "1"}))
        self.assertIsNotNone(same.cursors["alpha"].halt)
        self.assertIsNone(raised.cursors["alpha"].halt)
        self.assertEqual(len(self.calls), 2)

    def test_pending_questions_pause_one_at_a_time_without_another_launch(self):
        self.worker = lambda lane, caller: Outcome("ran", {"question": f"Question for {lane}?"}, usage=SCRIPTED_USAGE)
        state = self.execute(self.prepare(self.state()))
        self.assertEqual([row["slice_issue"] for row in state["attempts"]], [11, 12])
        self.assertFalse(self.prepare(state)["lane_build"].wave)
        with SqliteSaver.from_conn_string(str(self.root / "question.sqlite")) as saver:
            saver.serde = checkpoint_serializer()
            graph = StateGraph(DeliveryState).add_node("lane_wave", lambda state: run_wave(state, self.run, PLAN, self.steps))
            graph.add_edge(START, "lane_wave").add_conditional_edges("lane_wave",
                lambda updated: "lane_wave" if any(cursor.question for cursor in updated["lane_build"].cursors.values()) else END)
            compiled = graph.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": "question"}}
            compiled.invoke(state, config)
            first = HumanPrompt.model_validate(compiled.get_state(config).interrupts[0].value)
            compiled.invoke(None, config)
            pending = compiled.get_state(config).interrupts[0]
            self.assertEqual(first, HumanPrompt.model_validate(pending.value))
            self.assertEqual(first.question, "Question for alpha?")
            self.assertIsNone(first.answer_in("a reply without its marker"))
            compiled.invoke(Command(resume={"answer": "alpha answer", "interrupt": pending.id}), config)
            second = HumanPrompt.model_validate(compiled.get_state(config).interrupts[0].value)
            self.assertEqual(second.question, "Question for beta?")
            self.assertIsNone(second.answer_in(f"{first.reply} alpha answer"))
            self.assertEqual(len(self.calls), 2)

    def test_terminal_check_cap_preserves_active_sibling(self):
        def fail(lane, state, cursor, result):
            advanced = self.advance(lane, state, cursor, result)
            return advanced.model_copy(update={"checks": ChecksState(verify_failures=2),
                                               "halt": LaneHalt(code=Halt.failed_check_cap, detail="cap") if lane.id == "alpha" else None})

        self.steps = LaneSteps(self.dispatch, fail)
        result = self.execute(self.prepare(self.state()))
        self.assertEqual(result["halt"], Halt.failed_check_cap)
        self.assertEqual(result["checks"].verify_failures, 4)
        self.assertEqual(result["lane_build"].cursors["beta"].next.slice, 1)
        self.assertEqual([row["slice_issue"] for row in result["attempts"]], [11, 12])
        self.assertFalse(self.prepare(result)["lane_build"].wave)
        self.assertIsNone(self.dry.pull_request)


class GitWaveTest(TestCase):
    def test_commit_and_lost_push_recover_through_saved_wave(self):
        test_lane_workspace.LaneWorkspaceTest.setUp(self)
        plan = LanePlan((PLAN.lanes[0], replace(PLAN.lanes[1], prerequisites=PLAN.lanes[0].slices)), PLAN.integration)
        branch = test_lane_workspace.PARENT_BRANCH
        lane = LaneWorkspace(self.parent, branch, "alpha")
        lane.open(self.base)
        (lane.root / "alpha.txt").write_text("approved")
        work = WorkState(branch=lane.branch, base="main", attempt_head=self.base)
        checks = ChecksState(checked_tree=lane.tree(None))
        state = {**state_for(plan, base=self.base), "lane_build": LaneBuild(cursors={
            "alpha": LaneCursor(next=LaneNext(step="commit"), work=work, checks=checks, model=GPT),
            "beta": LaneCursor()})}
        dry = DryRun()
        with sqlite3.connect(":memory:") as connection:
            journal = AttemptJournal(connection)
            local = StageRun(lane, dry, None, 3, Mock(return_value=Mock(journal=journal)), Mock())
            run = replace(local, workspace=self.parent, start=StartSettings(human_login="owner", max_tokens=10, max_budget_usd="1"),
                          for_lane=lambda branch, name: local)
            steps = lane_steps(run, plan, branch)
            saved = applied(state, prepare_wave(state, run, plan, steps))
            first = run_wave(saved, run, plan, steps)["lane_build"].cursors["alpha"].work.head_sha
            committed = applied(saved, run_wave(saved, run, plan, steps))
            self.assertEqual(committed["lane_build"].cursors["alpha"].work.head_sha, first)
            pushing = applied(committed, prepare_wave(committed, run, plan, steps))
            push = lane.push

            def lost(*args, **kwargs):
                push(*args, **kwargs)
                raise WorkspaceError("response lost")

            with patch.object(lane, "push", side_effect=lost) as request:
                run_wave(pushing, run, plan, steps)
                published = applied(pushing, run_wave(pushing, run, plan, steps))
            self.assertEqual(request.call_count, 1)
            self.assertEqual(published["lane_build"].cursors["alpha"].work.published_head, first)
            self.assertEqual(lane.remote_head(lane.branch), first)
            self.assertEqual(lane.slice_history(self.base, first), [(first, self.base, "#11")])
            self.assertEqual(published["attempts"], [])
            heads = _reported_heads(self.parent, published, plan)
            self.assertEqual(heads, [(11, lane.branch, first)])
            self.assertIn(f"Lane head: #11 on `{lane.branch}` [{first}]", run_report(published, run.start, lane_heads=heads))
            self.assertIsNone(dry.pull_request)
