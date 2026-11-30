"""Select, execute and settle one checkpointed Implement batch."""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from decimal import Decimal
import os

from langgraph.types import interrupt

from foreman.budget import budget_stop, claude_spend, work_tokens
from foreman.config import ModelSpec
from foreman.dispatch import DispatchQuote, DispatchResult, DispatchRun, DispatchState, DispatchUpdate
from foreman.dispatch_outcome import settle
from foreman.lanes import BuildLane, LanePlan
from foreman.outcomes import RESUMABLE_HALTS, Halt, stopped
from foreman.stage_output import AttemptRecord, DispatchContinuation, DispatchStage, GateReply, HumanAnswer, HumanPrompt, spec_digest
from foreman.state import DeliveryState, DeliveryUpdate, LaneBuild, LaneCall, LaneCursor, LaneHalt, LaneTurn, StartSettings
from foreman.report import no_rewrite
from foreman.slices import only
from foreman.steps import StageRun, cancel, human_stop
from foreman.workspace import ContainerUnavailable, WorkspaceError
from foreman.usd import BudgetUsd, usd_text
from foreman.worker import WorkerResult


@dataclass(frozen=True)
class LaneSteps:
    dispatch: Callable[[BuildLane, DeliveryState, DispatchStage], DispatchRun]
    advance: Callable[[BuildLane, DeliveryState, LaneCursor, DispatchResult | None], LaneCursor]
    prepare: Callable[[BuildLane, DeliveryState, LaneCursor], Callable[[], LaneCursor]]


def lane_state(state: DeliveryState, lane: BuildLane, cursor: LaneCursor) -> DeliveryState:
    children = {item.issue for item in lane.slices}
    models = {name: model for name, model in state.get("models_used", {}).items() if name != "implement"}
    child = lane.slices[cursor.next.slice].issue
    original = state["plan"]
    qa = [answer for index, answer in enumerate(original.human_qa) if answer["stage"] != "implement" or
          answer.get("revision") == _revision(state, lane, cursor, answer["question"], index)]
    scoped = only(original, child).model_copy(update={"human_qa": qa})
    return {**state, "plan": scoped, "work": cursor.work, "checks": cursor.checks, "builder_session": cursor.builder_session,
            "human_answers": [answer["answer"] for answer in qa], "models_used": {**models, **({"implement": cursor.model} if cursor.model else {})},
            "attempts": [row for row in state.get("attempts", []) if row.get("slice_issue") in children]}


def paid_stage(cursor: LaneCursor) -> DispatchStage | None:
    if cursor.next.step == "tests":
        return "implement_tests"
    if cursor.next.step == "edit" and (not cursor.work.built or cursor.checks.verify in {"fail", "weakened", "survived"}):
        return "implement"
    return None


def _partition(value: int, count: int) -> list[int]:
    share, extra = divmod(value, count)
    return [share + (i < extra) for i in range(count)]


def _boundary(state: DeliveryState, run: StageRun, build: LaneBuild) -> DeliveryUpdate:
    if stop := human_stop(state, replace(run, rewrite=no_rewrite)):
        return stop
    failures = state["checks"].verify_failures
    if failures >= run.max_rounds:
        return stopped(Halt.failed_check_cap, f"The checks failed {failures} times.")
    halts = [cursor.halt for cursor in build.cursors.values() if cursor.halt]
    blocking = next((halt for halt in halts if halt.code not in RESUMABLE_HALTS), None) or next(iter(halts), None)
    return stopped(blocking.code, blocking.detail) if blocking else {}


def prepare_wave(state: DeliveryState, run: StageRun, plan: LanePlan, steps: LaneSteps) -> DeliveryUpdate:
    """Return the wave to checkpoint before execution, or its boundary outcome."""
    build = state.get("lane_build", LaneBuild())
    if build.wave:
        return {"lane_build": build}
    initial = LaneCursor(checks=state["checks"].model_copy(update={"verify_failures": 0}))
    cursors = {lane.id: build.cursors.get(lane.id, initial) for lane in plan.lanes}
    build = build.model_copy(update={"cursors": cursors})
    if boundary := _boundary(state, run, build):
        return {"lane_build": build, **boundary}
    run.rewrite(state, None)
    if any(cursor.question for cursor in cursors.values()):
        return {"lane_build": build}
    cap = int(os.environ.get("FOREMAN_MAX_ACTIVE_LANES", "2"))
    if cap <= 0:
        raise ValueError("FOREMAN_MAX_ACTIVE_LANES must be positive.")
    assert run.start is not None
    start = run.start
    charged = state.get("attempts", [])[start.budget_attempt_offset:]
    blocked = budget_stop(start.max_tokens, start.max_budget_usd, charged)
    tokens, dollars = work_tokens(charged), claude_spend(charged)
    work_left = start.max_tokens - tokens if tokens is not None else 0
    cash = Decimal(start.max_budget_usd) - dollars if dollars is not None else Decimal(0)
    # Honor the precision of the active allowance, with at least one cent of granularity for whole-dollar limits.
    unit = Decimal(1).scaleb(min(-2, int(cash.as_tuple().exponent))) if cash.is_finite() else Decimal(".01")
    cents = int(cash / unit)
    confirmed = {item for lane in plan.lanes for item in lane.slices[:cursors[lane.id].next.slice]}
    paid: list[tuple[int, DispatchStage, DispatchRun, DispatchState, DispatchQuote]] = []
    wave: list[LaneTurn] = []
    metered = 0
    for lane in plan.lanes:
        cursor = cursors[lane.id]
        if cursor.next.slice == len(lane.slices) or not confirmed.issuperset(lane.prerequisites):
            continue
        turn = LaneTurn(lane=lane.id, step=cursor.next.step)
        if (stage := paid_stage(cursor)) is not None:
            if blocked or len(paid) == work_left:
                continue
            local = lane_state(state, lane, cursor)
            dispatch = steps.dispatch(lane, local, stage)
            inputs: DispatchState = {"caller": local, "stage": stage, **cursor.dispatch}
            offer = dispatch.quote(inputs)
            if not isinstance(offer, DispatchQuote):
                halt = LaneHalt(code=offer["halt"], detail=offer["detail"]) if offer else LaneHalt(
                    code=Halt.worker_unavailable, detail=f"No qualified worker available for {stage}.")
                held = next(iter(cursor.dispatch.get("sessions", {}).items()), None)
                if held and stage == "implement":
                    cursor = cursor.model_copy(update={"builder_session": {"model": held[0], "session": held[1],
                                                                           "fingerprint": cursor.dispatch.get("fingerprint", "")}})
                next_build = build.model_copy(update={"cursors": {**cursors, lane.id: cursor.model_copy(update={"halt": halt})}})
                return {"lane_build": next_build, **stopped(halt.code, halt.detail)}
            claude = ModelSpec.parse(offer.plan["models"][offer.index]).family == "claude"
            if claude and metered == cents:
                continue
            metered += claude
            paid.append((len(wave), stage, dispatch, inputs, offer))
        wave.append(turn)
        if len(wave) == cap:
            break
    if not wave and blocked and any(cursors[lane.id].next.slice < len(lane.slices) for lane in plan.lanes):
        return {"lane_build": build, **stopped(Halt.budget_exceeded, blocked)}
    shares = iter(_partition(cents, metered) if metered else [])
    for (position, stage, dispatch, inputs, offer), tokens in zip(paid, _partition(work_left, len(paid)) if paid else [], strict=True):
        chosen, index = offer.plan, offer.index
        budget = usd_text(BudgetUsd(next(shares) * unit)) if ModelSpec.parse(chosen["models"][index]).family == "claude" else "0"
        reserve = dispatch.reserve_share(inputs, chosen, index, offer.fingerprint, tokens, budget)
        continuation: DispatchContinuation = {**build.cursors[wave[position].lane].dispatch, "plan": chosen, "index": index}
        call = LaneCall(stage=stage, reservation=reserve, dispatch=continuation, start=start)
        wave[position] = wave[position].model_copy(update={"call": call})
    return {"lane_build": build.model_copy(update={"wave": wave})}


def _revision(state: DeliveryState, lane: BuildLane, cursor: LaneCursor, question: str, ordinal: int) -> str:
    child = lane.slices[cursor.next.slice].issue
    return spec_digest(["implement", state["review"].review_run_id, state["run"].target(),
                        lane.id, child, cursor.work.attempt_head, question, ordinal])


def _question(state: DeliveryState, run: StageRun, plan: LanePlan, build: LaneBuild) -> DeliveryUpdate:
    for lane in plan.lanes:
        cursor = build.cursors[lane.id]
        if not cursor.question:
            continue
        revision = _revision(state, lane, cursor, cursor.question, len(state["plan"].human_qa))
        reply: GateReply = interrupt(HumanPrompt(stage="implement", question=cursor.question, revision=revision).model_dump())
        answer = reply["answer"]
        if answer == "cancel":
            return cancel(state, run)
        asked = HumanAnswer(stage="implement", question=cursor.question, answer=answer, revision=revision)
        cursors = {**build.cursors, lane.id: cursor.model_copy(update={"question": ""})}
        return {"lane_build": build.model_copy(update={"cursors": cursors}),
                "human_answers": [*state.get("human_answers", []), answer],
                "plan": state["plan"].model_copy(update={"human_qa": [*state["plan"].human_qa, asked]})}
    return {}


def _cap_halt(call: LaneCall, result: DispatchUpdate, record: AttemptRecord) -> LaneHalt:
    interrupted = record["outcome"] == "interrupted"
    dollar = ModelSpec.parse(call.reservation["model"]).family == "claude"
    detail = record.get("detail") if interrupted else result.get("detail")
    return LaneHalt(code=Halt.budget_exceeded, detail=detail or "The reserved call requires a higher allowance.",
                    max_tokens=call.start.max_tokens if interrupted or not dollar else None,
                    max_budget_usd=call.start.max_budget_usd if dollar else None)


def _can_resume(halt: LaneHalt, start: StartSettings) -> bool:
    return (halt.code in RESUMABLE_HALTS
            and (halt.max_tokens is None or start.max_tokens > halt.max_tokens)
            and (halt.max_budget_usd is None or Decimal(start.max_budget_usd) > Decimal(halt.max_budget_usd)))


def resume_lane_build(build: LaneBuild, start: StartSettings) -> LaneBuild:
    """Clear the retryable lane halts that this new start can resume."""
    cursors = dict(build.cursors)
    for lane, cursor in cursors.items():
        if (halt := cursor.halt) is None or not _can_resume(halt, start):
            continue
        dispatch = cursor.dispatch
        if halt.code in {Halt.worker_unavailable, Halt.invalid_output}:
            dispatch = {"fingerprint": dispatch.get("fingerprint", ""), "sessions": dispatch.get("sessions", {})}
        cursors[lane] = cursor.model_copy(update={"halt": None, "dispatch": dispatch})
    return build.model_copy(update={"cursors": cursors})


def run_wave(state: DeliveryState, run: StageRun, plan: LanePlan, steps: LaneSteps) -> DeliveryUpdate:
    """Execute the saved wave and return one update containing every settled cursor and charge."""
    build = state.get("lane_build")
    assert build is not None
    if not build.wave:
        return _boundary(state, run, build) or _question(state, run, plan, build)
    assert run.start is not None
    lanes = {lane.id: lane for lane in plan.lanes}
    cursors = dict(build.cursors)
    calls: dict[str, tuple[LaneCall, DispatchRun, DispatchState, WorkerResult | bool]] = {}
    for turn in build.wave:
        if (call := turn.call) is None:
            continue
        lane, cursor = lanes[turn.lane], cursors[turn.lane]
        local = lane_state(state, lane, cursor)
        dispatch = replace(steps.dispatch(lane, local, call.stage), start=call.start)
        assert dispatch.journal is not None
        inputs: DispatchState = {"caller": local, "stage": call.stage, **call.dispatch}
        evidence = dispatch.journal.read(call.reservation["id"])
        calls[turn.lane] = call, dispatch, inputs, evidence

    # A partial batch is recovered first. Any unsent sibling then competes again against the settled allowance.
    recover = any(evidence is not True for _, _, _, evidence in calls.values())
    boundary = _boundary(state, run, build)
    results: dict[str, DispatchUpdate] = {}
    launches: dict[str, Callable[[], WorkerResult]] = {}
    if not recover and not boundary:
        for lane, (call, dispatch, inputs, _) in calls.items():
            if call.start != run.start:
                continue
            model = ModelSpec.parse(call.reservation["model"])
            try:
                dispatch.workspace.prepare_container(base=state["run"].base_sha, log=run.check_log)
                launch = dispatch.prepare_launch(inputs, call.reservation, model)
            except (ContainerUnavailable, WorkspaceError) as exc:
                reason = Halt.env_unavailable if isinstance(exc, ContainerUnavailable) else Halt.git_failed
                results[lane] = {"halt": reason, "detail": str(exc)}
            else:
                if callable(launch):
                    launches[lane] = launch
                else:
                    results[lane] = {**launch}
    if results:
        launches.clear()
    if launches:
        run.rewrite(state, None)
    charges: list[AttemptRecord] = []
    failures = state["checks"].verify_failures
    with ThreadPoolExecutor(max_workers=len(build.wave)) as pool:
        checked: dict[str, tuple[LaneCursor, Future[LaneCursor]]] = {}
        for turn in build.wave:
            if turn.call is None and turn.step in {"edit", "mutate"} and not boundary:
                lane, cursor = lanes[turn.lane], cursors[turn.lane]
                local = lane_state(state, lane, cursor)
                checked[lane.id] = cursor, pool.submit(copy_context().run, steps.advance, lane, local, cursor, None)
        pending: dict[str, Future[WorkerResult]] = {}
        for lane, launch in launches.items():
            call, dispatch, _, _ = calls[lane]
            assert dispatch.journal is not None
            dispatch.journal.send(call.reservation["id"])
            pending[lane] = pool.submit(copy_context().run, launch)
        errors: list[Exception] = []
        for lane, task in pending.items():
            call, dispatch, inputs, _ = calls[lane]
            assert dispatch.journal is not None
            try:
                evidence = task.result()
            except Exception as exc:
                errors.append(exc)
                continue
            dispatch.journal.finish(call.reservation["id"], evidence)
            calls[lane] = call, dispatch, inputs, evidence
        if errors:
            raise errors[0]
        for turn in build.wave:
            lane, cursor = lanes[turn.lane], cursors[turn.lane]
            local: DeliveryState = lane_state(state, lane, cursor)
            result = results.get(lane.id)
            if turn.call is not None:
                call, dispatch, inputs, evidence = calls[lane.id]
                if evidence is not True:
                    caller: DeliveryState = {**inputs["caller"], "attempts": state.get("attempts", [])}
                    result = settle({**inputs, "caller": caller}, dispatch, call.reservation,
                                    evidence if isinstance(evidence, WorkerResult) else None)
                if result is None:
                    continue
                for record in result.get("attempts", []):
                    child = lane.slices[cursor.next.slice].issue
                    assert child is not None
                    record["slice_issue"] = child
                    charges.append(record)
                continuation: DispatchContinuation = {
                    **call.dispatch, "index": result.get("index", call.dispatch.get("index", 0)),
                    "followup": result.get("followup", call.dispatch.get("followup")),
                    "fingerprint": result.get("fingerprint", call.reservation["fingerprint"]),
                    "sessions": result.get("sessions", call.dispatch.get("sessions", {})),
                }
                cursor = cursor.model_copy(update={"dispatch": continuation})
                last = result.get("attempts", [])
                if last and last[-1]["outcome"] in {"interrupted", "budget_exhausted"}:
                    if last[-1]["outcome"] == "interrupted":
                        continuation["followup"] = None
                        try:
                            dispatch.workspace.remove_leftover_containers()
                        except ContainerUnavailable:
                            pass  # The next prepare retries cleanup before a paid call can start.
                    halt = _cap_halt(call, result, last[-1])
                    cursors[lane.id] = cursor.model_copy(update={"halt": None if _can_resume(halt, run.start) else halt,
                                                                 "builder_session": None if "session" in result else cursor.builder_session,
                                                                 "dispatch": continuation})
                    continue
                if "halt" in result:
                    cursors[lane.id] = cursor.model_copy(update={"halt": LaneHalt(code=result["halt"], detail=result.get("detail", "Dispatch could not start the call."))})
                    continue
                if "output" not in result:
                    continue
                dispatch_plan = call.dispatch.get("plan")
                assert dispatch_plan is not None
                result["plan"] = dispatch_plan
            elif boundary:
                if boundary.get("stop") != "cancelled" or turn.step not in {"commit", "publish"}:
                    continue
                local = {**local, "stop": "cancelled"}
            if lane.id in checked:
                continue
            if turn.step == "prepare":
                check = steps.prepare(lane, local, cursor)
                checked[lane.id] = cursor, pool.submit(copy_context().run, check)
            elif turn.step in {"tests", "edit"}:
                checked[lane.id] = cursor, pool.submit(copy_context().run, steps.advance, lane, local, cursor, result)
            else:
                advanced = steps.advance(lane, local, cursor, result)
                failures += advanced.checks.verify_failures - cursor.checks.verify_failures
                cursors[lane.id] = advanced
        for turn in build.wave:
            if pending_check := checked.get(turn.lane):
                cursor, task = pending_check
                advanced = task.result()
                failures += advanced.checks.verify_failures - cursor.checks.verify_failures
                cursors[turn.lane] = advanced
    build = build.model_copy(update={"cursors": cursors, "wave": []})
    base = state["run"].base_sha
    baseline = state["checks"].base_tests
    if baseline is None:
        baseline = next((cursor.checks.base_tests for cursor in cursors.values()
                         if cursor.work.attempt_head == base and cursor.checks.base_tests is not None), None)
    checks = state["checks"].model_copy(update={"verify_failures": failures, "base_tests": baseline})
    update: DeliveryUpdate = {"lane_build": build, "attempts": charges, "checks": checks}
    settled: DeliveryState = {**state, **update, "attempts": [*state.get("attempts", []), *charges]}
    return {**update, **(_boundary(settled, run, build) or boundary)}
