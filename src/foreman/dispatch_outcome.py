"""Apply Dispatch's outcome and continuation rules to one durable worker receipt."""

from __future__ import annotations

from typing import TYPE_CHECKING

from foreman import budget as budget_policy
from foreman import stage_output
from foreman.adapters import NativeAdapter, Outcome
from foreman.budget import attempt_cost_usd, budget_stop, dollar_detail
from foreman.config import ModelSpec
from foreman.contracts import InvalidOutput
from foreman.finding import apply_weights, findings_to_weigh
from foreman.outcomes import Halt
from foreman.stage_output import Attempt, Followup
from foreman.worker import ADAPTERS, CliWorker, WorkerResult
from foreman.workspace import WorkspaceError, WorkState

if TYPE_CHECKING:
    from foreman.dispatch import (
        DispatchFailure,
        DispatchRun,
        DispatchState,
        DispatchUpdate,
    )
    from foreman.stage_output import Reservation


def _interrupted(outcome: Outcome | None) -> bool:
    return (
        outcome is not None
        and outcome.kind == "failed"
        and outcome.detail.strip().casefold() == "interrupted"
    )


def settle(
    state: DispatchState,
    run: DispatchRun,
    reservation: Reservation,
    evidence: WorkerResult | None,
) -> DispatchUpdate:
    stage, caps = state["stage"], run.start
    model, plan = ModelSpec.parse(reservation["model"]), state.get("plan")
    assert plan is not None
    outcome = evidence.outcome if evidence is not None else None
    record = run.charge(state, reservation, model, outcome)
    # A returned call keeps the fingerprint of what the worker left, so even a halt hands the caller its edits.
    # Held sessions saw the reserved tree. A call that changed it ends them all, whatever it answered, and a cut-off builder call ends the builder's own (D5).
    fingerprint = evidence.fingerprint if evidence else None
    moved = fingerprint is not None and fingerprint != reservation["fingerprint"]
    held = {} if moved else state.get("sessions", {})
    update: DispatchUpdate = {"attempts": [record], "reservation": None}
    if fingerprint is not None:
        update["fingerprint"] = fingerprint
    if moved:
        update["sessions"] = held
    if run.edits and evidence is None:
        update["session"] = None
    interrupted = _interrupted(outcome)
    if outcome and outcome.kind == "failed" and not interrupted:
        return {
            **update,
            "halt": Halt.invalid_output,
            "detail": f"{stage} output from {model.name}: {outcome.detail}",
        }
    attempts = (
        state["caller"].get("attempts", []) + state.get("attempts", []) + [record]
    )[caps.budget_attempt_offset :]
    if outcome and outcome.kind == "budget_exhausted":
        parts = (
            f"{stage} {model.name} exhausted its dollar budget.",
            dollar_detail(caps.max_budget_usd, attempts),
            record.get("detail"),
            outcome.detail,
        )
        return {
            **update,
            "halt": Halt.budget_exceeded,
            "detail": " ".join(part for part in parts if part),
        }
    turn = state.get("followup")
    if evidence is None or outcome is None:
        if detail := budget_stop(caps.max_tokens, caps.max_budget_usd, attempts):
            return {**update, "halt": Halt.budget_exceeded, "detail": detail}
        return {
            **update,
            "sessions": {},
            "followup": None if turn and turn["session"] else turn,
        }
    try:
        if evidence.fingerprint is None:
            return {
                **update,
                "halt": Halt.git_failed,
                "detail": "Could not read the worker's resulting worktree.",
            }
        fingerprint_stage = stage if reservation["fingerprint"] else ""
        if evidence.fingerprint != run.fingerprint(stage=fingerprint_stage):
            return {
                **update,
                "halt": Halt.dirty_worktree,
                "detail": "The worktree differs from the saved result.",
            }
        if interrupted and (
            moved or (stage == "implement_tests" and not fingerprint_stage)
        ):
            return {
                **update,
                "halt": Halt.dirty_worktree,
                "detail": "The interrupted worker left an unverified worktree. Its edits are preserved.",
            }
        if interrupted or outcome.kind in {"quota", "cli_missing"}:
            sessions = dict(held)
            if interrupted:
                sessions.pop(model.name, None)
            elif run.edits and not (turn and turn["session"]) and outcome.session:
                sessions[model.name] = outcome.session
            # A stopped continuation never resumes. The next model receives the original instruction.
            return {
                **update,
                "index": state.get("index", 0) + 1,
                "sessions": sessions,
                "followup": {**turn, "session": None}
                if turn and isinstance(turn["answer"], str)
                else None,
            }
        original = turn["answer"] if turn and turn["session"] else None
        output = (
            apply_weights(stage, original, outcome.output)
            if isinstance(original, dict)
            else outcome.output
        )
        run.validate(plan, model.name, output)
        if not isinstance(original, dict) and findings_to_weigh(stage, output):
            if outcome.session is None:
                raise InvalidOutput(
                    "Findings were returned without a session to weigh them."
                )
            return {
                **update,
                "followup": Followup(session=outcome.session, answer=output),
            }
    except InvalidOutput as exc:
        if turn is not None or not outcome.session:
            return {
                **update,
                "halt": Halt.invalid_output,
                "detail": f"{stage} output from {model.name}: {exc}",
            }
        sessions = {
            name: session for name, session in held.items() if name != model.name
        }
        return {
            **update,
            "sessions": sessions,
            "followup": Followup(session=outcome.session, answer=str(exc)),
        }
    except WorkspaceError as exc:
        return {**update, "halt": Halt.git_failed, "detail": str(exc)}
    update["output"] = output
    if run.edits:
        update["session"] = outcome.session
    return update


def charge(
    run: DispatchRun,
    state: DispatchState,
    reservation: stage_output.Reservation,
    model: ModelSpec,
    outcome: Outcome | None,
) -> stage_output.AttemptRecord:
    plan, usage = state.get("plan"), outcome.usage if outcome else None
    assert plan is not None
    record = Attempt(
        stage=state["stage"],
        model=model.name,
        commit=run.commit,
        methods=plan["methods"],
        outcome=outcome.kind if outcome else "interrupted",
        prompt_bytes=outcome.prompt_bytes if outcome else None,
        native_usage=outcome.native_usage if outcome else None,
        usage=stage_output.AttemptUsage.from_usage(usage)
        if usage is not None
        else None,
    ).record()
    record["attempt_id"] = reservation["id"]
    if outcome and (outcome.kind in {"quota", "cli_missing"} or _interrupted(outcome)):
        record["detail"] = f"{model.name}: {outcome.kind}. {outcome.detail}".strip()
    if record["outcome"] == "cli_missing":
        return record
    if budget_policy.work_tokens([record]) is None:
        record["work_charge"] = max(
            usage.input_tokens + usage.output_tokens if usage else 0,
            reservation["work_allowance"],
        )
    # Schema-53 lane reservations for non-Claude calls could have no dollar share.
    if reservation["dollar_allowance"] != "0" and attempt_cost_usd(record) is None:
        record["dollar_charge"] = reservation["dollar_allowance"]
    if missing := budget_policy.estimated_figures([record]):
        cause = "was interrupted" if outcome is None else "did not report all usage"
        figures = " and ".join(missing)
        estimate = (
            f"usage_unknown: {state['stage']} {model.name} {cause}; "
            f"charged the saved allowance for {figures}."
        )
        record["detail"] = (
            f"{estimate} {outcome.detail}"
            if outcome and _interrupted(outcome)
            else estimate
        )
    return record


def read_evidence(
    state: DispatchState, run: DispatchRun, reservation: Reservation
) -> WorkerResult | bool | None | DispatchFailure:
    journal = run.journal
    if journal is None:
        return True
    evidence = journal.disposition(reservation["id"])
    files = run.files(reservation)
    if evidence is not False:
        if evidence is not True and files is not None:
            files.discard()
        return evidence

    if files is not None:
        model = ModelSpec.parse(reservation["model"])
        adapter = ADAPTERS[model.family](model)
        if (
            isinstance(adapter, NativeAdapter)
            and adapter.recovers_answer
            and (answer := files.read()) is not None
        ):
            assert (plan := state.get("plan")) is not None
            try:
                worker_state, instruction = run.invocation(
                    state, reservation, model, plan
                )
                worker = CliWorker(
                    run.workspace.root, scratch_root=files.attempt.parent
                )
                outcome = worker.recover(
                    state["stage"],
                    model,
                    worker_state,
                    instruction,
                    files,
                    adapter,
                    answer,
                )
                if outcome is not None:
                    edits = run.edits or state["stage"] == "implement_tests"
                    tree = run.workspace.inspect() if edits else None
                    if tree is not None and (
                        detail := state["caller"]
                        .get("work", WorkState())
                        .misplaced(run.workspace.root, tree)
                    ):
                        return {"halt": Halt.dirty_worktree, "detail": detail}
                    stage = state["stage"] if reservation["fingerprint"] else ""
                    evidence = WorkerResult(
                        run.clean(outcome), run.fingerprint(tree, stage=stage)
                    )
            except (InvalidOutput, WorkspaceError) as exc:
                return {"halt": Halt.git_failed, "detail": str(exc)}
    result = evidence if isinstance(evidence, WorkerResult) else None
    run.finish(reservation, result)
    return result
