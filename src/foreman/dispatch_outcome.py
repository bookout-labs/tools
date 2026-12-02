"""Apply Dispatch's outcome and continuation rules to one durable worker receipt."""

from __future__ import annotations

from typing import TYPE_CHECKING

from foreman.budget import budget_stop, dollar_detail
from foreman.config import ModelSpec
from foreman.contracts import InvalidOutput
from foreman.finding import apply_weights, reported_findings
from foreman.outcomes import Halt
from foreman.stage_output import Followup
from foreman.workspace import WorkspaceError

if TYPE_CHECKING:
    from foreman.dispatch import DispatchRun, DispatchState, DispatchUpdate
    from foreman.stage_output import Reservation
    from foreman.worker import WorkerResult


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
    if (
        outcome and outcome.kind == "failed"
    ):  # Invalid output stays stopped, charged like any attempt.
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
        if evidence.fingerprint != run.fingerprint():
            return {
                **update,
                "halt": Halt.dirty_worktree,
                "detail": "The worktree differs from the saved result.",
            }
        if outcome.kind in {"quota", "cli_missing"}:
            sessions = dict(held)
            if run.edits and not (turn and turn["session"]) and outcome.session:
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
        if not isinstance(original, dict) and reported_findings(stage, output):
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
