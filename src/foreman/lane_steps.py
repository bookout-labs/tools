"""Run the existing Implement checks against a lane's exact slice parent."""

from collections.abc import Callable
from functools import partial

from foreman.check_output import CheckOutput, ReportUnreadable
from foreman.dispatch import DispatchResult, DispatchRun
from foreman.lane_wave import LaneSteps
from foreman.lane_workspace import LaneProof, LaneWorkspace, NoChangeProof, confirmed_heads, lane_start, visible_tests
from foreman.lanes import BuildLane, LanePlan
from foreman.outcomes import Halt, stopped
from foreman.proof import needs_tests
from foreman.stage_output import DispatchStage, ImplementOutput
from foreman.state import DeliveryState, DeliveryUpdate, LaneCursor, LaneHalt, LaneNext, LaneStep
from foreman.steps import StageRun
from foreman.publication import commit_message
from foreman.steps.implement import edit, mutate, tests
from foreman.workspace import (ContainerUnavailable, ImplementationRejected, LargePlan, UnrecognizedCheckout, WorkState,
                               WorkspaceError, ended)


def lane_steps(run: StageRun, plan: LanePlan, branch: str, *,
               assemble: Callable[[BuildLane, tuple[str, ...]], str] | None = None) -> LaneSteps:
    assert run.for_lane is not None
    stages = {lane.id: run.for_lane(branch, lane.id) for lane in plan.lanes}

    def dispatch(lane: BuildLane, state: DeliveryState, name: DispatchStage) -> DispatchRun:
        work = state.get("work", WorkState())
        if name == "implement_tests":
            state = {**state, "builder_session": None}
        return stages[lane.id].dispatch(name, state, work.owned)

    def advance(lane: BuildLane, state: DeliveryState, cursor: LaneCursor,
                receipt: DispatchResult | None) -> LaneCursor:
        local = stages[lane.id]
        workspace = local.workspace
        assert isinstance(workspace, LaneWorkspace)
        item = lane.slices[cursor.next.slice]
        child, base, work = item.issue, state["run"].base_sha, cursor.work
        assert child is not None
        step = cursor.next.step
        next_step: LaneStep = step
        accepted = cursor.accepted_receipts.copy()
        build = state.get("lane_build")
        assert build is not None
        journal = dispatch(lane, state, "implement").journal
        assert journal is not None
        def confirmed() -> dict[int, str]:
            return {required: head for owned in plan.lanes for required, head in confirmed_heads(
                run.workspace, base, owned, build.cursors[owned.id].next.slice,
                build.cursors[owned.id].work.published_head).items()}

        cancelled = state.get("stop") == "cancelled"
        try:
            if step == "prepare":
                parent = work.published_head
                if parent is None:
                    earlier = confirmed() if lane.prerequisites else {}
                    pins = [earlier[required.issue] for required in lane.prerequisites if required.issue is not None]
                    merge = partial(assemble, lane) if assemble else None
                    parent = lane_start(run.workspace, base, pins, assemble=merge)
                workspace.open(parent)
                observed = workspace.inspect()
                if not observed.clean or observed.head != parent:
                    raise UnrecognizedCheckout(f"The lane checkout must be clean at {parent}. The checkout is preserved.")
                if selection := LargePlan.from_request(state["run"].request):
                    selection.export(workspace, base)
                workspace.prepare_container(base=base, log=run.check_log)
                output = CheckOutput(run.check_log)
                evidence = workspace.check(base=base, log=output)
                if evidence.exit:
                    return cursor.model_copy(update={"halt": LaneHalt(code=Halt.base_check_failed,
                        detail=f"The check {ended(evidence.exit)} at attempt parent {parent}.\n\n{output.text}")})
                after = workspace.inspect()
                if not after.clean or after.head != parent:
                    raise UnrecognizedCheckout("The lane setup or check changed its attempt parent. The checkout is preserved.")
                checked = cursor.checks.for_attempt().model_copy(update={"base_tests": evidence.report()})
                update: DeliveryUpdate = {"work": WorkState(branch=workspace.branch, base=state["run"].base_branch,
                                                            attempt_head=parent, published_head=work.published_head),
                                          "checks": checked}
                next_step = "tests" if any(map(needs_tests, state["plan"].build_slices)) else "edit"
            elif step == "publish":
                update = workspace.publish_slice(work, item, cursor.checks, recover_only=cancelled)
                if not update:
                    return cursor
                next_step = "prepare"
            elif step == "mutate":
                update = mutate(state, local, attempt_parent=work.attempt_head)
                next_step = "edit" if update.get("checks", cursor.checks).verify == "survived" else "commit"
            else:
                receipts = {key: value for saved in build.cursors.values() for key, value in saved.accepted_receipts.items()}
                prior = visible_tests(workspace, work.attempt_head, confirmed(), receipts, journal)
                current = visible_tests(workspace, work.attempt_head, {child: work.attempt_head}, accepted, journal).declarations
                proof = LaneProof(item, prior, current)
                if step == "tests":
                    assert receipt is not None
                    update = tests(state, local, receipt=receipt, lane=proof)
                    checked = update.get("checks", cursor.checks)
                    if not update.get("halt") and checked.accepted_digest and not checked.failure_output:
                        attempt_id = receipt.get("attempts", [])[-1].get("attempt_id")
                        assert attempt_id is not None
                        accepted[child] = attempt_id
                        next_step = "edit"
                elif step == "edit":
                    update = edit(state, local, receipt=receipt, lane=proof)
                    if not update.get("human_question") and update.get("checks", cursor.checks).verify == "pass":
                        next_step = "mutate"
                elif cursor.model is None:
                    update = stopped(Halt.publication_model_missing, "Publication needs the accepted builder model.")
                else:
                    if cancelled and workspace.inspect().head == work.attempt_head:
                        return cursor
                    no_change = None
                    if workspace.tree(work.attempt_head) == cursor.checks.checked_tree:
                        attempt = next(row for row in reversed(state.get("attempts", []))
                                       if row["stage"] == "implement" and row.get("slice_issue") == child and row["outcome"] == "ran")
                        receipt_id = attempt.get("attempt_id")
                        assert receipt_id is not None
                        durable = journal.read(receipt_id)
                        if not isinstance(durable, bool):
                            no_change = NoChangeProof(work.attempt_head, ImplementOutput.model_validate(durable.outcome.output))
                    head = workspace.commit_slice(work, item, cursor.checks, commit_message(state, cursor.model),
                                                  prior.paths, proof=no_change)
                    update = {"work": work.model_copy(update={"head_sha": head}),
                              "checks": cursor.checks.model_copy(update={"verified_head": head})}
                    next_step = "publish"
        except (ContainerUnavailable, WorkspaceError, ReportUnreadable) as exc:
            code = (Halt.env_unavailable if isinstance(exc, ContainerUnavailable) else
                    Halt.dirty_worktree if isinstance(exc, UnrecognizedCheckout) else
                    Halt.implementation_rejected if isinstance(exc, ImplementationRejected) else
                    Halt.base_check_failed if isinstance(exc, ReportUnreadable) else Halt.git_failed)
            update = stopped(code, str(exc))
        if halt := update.get("halt"):
            return cursor.model_copy(update={"work": update.get("work", work), "checks": update.get("checks", cursor.checks),
                                             "halt": LaneHalt(code=halt, detail=update.get("halt_detail", ""))})
        checks = update.get("checks", cursor.checks)
        published = step == "publish"
        if published:
            checks = checks.model_copy(update={"accepted_digest": "", "acceptance_tests": [],
                                               "verify": "", "failure_output": "", "check_exit_code": None})
        return cursor.model_copy(update={"next": LaneNext(slice=cursor.next.slice + int(published), step=next_step),
                                         "work": update.get("work", work), "checks": checks, "accepted_receipts": accepted,
                                         "dispatch": {}, "question": update.get("human_question", ""),
                                         "model": update.get("models_used", {}).get("implement", cursor.model),
                                         "builder_session": update.get("builder_session", cursor.builder_session)
                                         if step == "edit" else None if published else cursor.builder_session})

    return LaneSteps(dispatch, advance)
