"""Run the existing Implement checks against a lane's exact slice parent."""

from collections.abc import Callable

from foreman.check_output import CheckOutput, ReportUnreadable
from foreman.dispatch import DispatchResult, DispatchRun
from foreman.lane_tree import prerequisite_start
from foreman.lane_wave import LaneSteps
from foreman.lane_workspace import (
    LaneProof,
    LaneWorkspace,
    NoChangeProof,
    confirmed_heads,
    visible_tests,
)
from foreman.lanes import BuildLane, LanePlan
from foreman.outcomes import Halt, stopped
from foreman.proof import needs_tests
from foreman.publication import commit_message
from foreman.stage_output import DispatchStage, ImplementOutput
from foreman.state import (
    DeliveryState,
    DeliveryUpdate,
    LaneBuild,
    LaneCursor,
    LaneHalt,
    LaneNext,
    LaneStep,
)
from foreman.steps import StageRun
from foreman.steps.implement import edit, mutate, tests
from foreman.workspace import (
    ContainerUnavailable,
    ImplementationRejected,
    LargePlan,
    LiveWorkspace,
    UnrecognizedCheckout,
    WorkspaceError,
    WorkState,
    ended,
)


def lane_steps(run: StageRun, plan: LanePlan, branch: str) -> LaneSteps:
    assert run.for_lane is not None
    stages = {lane.id: run.for_lane(branch, lane.id) for lane in plan.lanes}

    def dispatch(
        lane: BuildLane, state: DeliveryState, name: DispatchStage
    ) -> DispatchRun:
        work = state.get("work", WorkState())
        if name == "implement_tests":
            state = {**state, "builder_session": None}
        return stages[lane.id].dispatch(name, state, work.owned)

    def confirmed(base: str, build: LaneBuild) -> dict[int, str]:
        return {
            child: head
            for owned in plan.lanes
            for child, head in confirmed_heads(
                run.workspace,
                base,
                owned,
                build.cursors[owned.id].next.slice,
                build.cursors[owned.id].work.published_head,
            ).items()
        }

    def prepare(
        lane: BuildLane, state: DeliveryState, cursor: LaneCursor
    ) -> Callable[[], LaneCursor]:
        workspace = stages[lane.id].workspace
        assert isinstance(workspace, LaneWorkspace)
        base, work = state["run"].base_sha, cursor.work
        parent = work.published_head
        report = None
        try:
            if parent is None:
                assert (
                    isinstance(run.workspace, LiveWorkspace) and "lane_build" in state
                )
                earlier = (
                    confirmed(base, state["lane_build"]) if lane.prerequisites else {}
                )
                parent = prerequisite_start(run.workspace, base, plan, lane, earlier)
                if parent in earlier.values():
                    report = next(
                        (
                            saved
                            for stage in stages.values()
                            if isinstance(stage.workspace, LaneWorkspace)
                            and (saved := stage.workspace.checked_report(parent))
                            is not None
                        ),
                        None,
                    )
            workspace.open(parent)
        except WorkspaceError as exc:
            failed = cursor.model_copy(update={"halt": _lane_halt(exc)})
            return lambda: failed

        def check_base() -> LaneCursor:
            try:
                observed = workspace.inspect()
                if not observed.clean or observed.head != parent:
                    raise UnrecognizedCheckout(
                        f"The lane checkout must be clean at {parent}. The checkout is preserved."
                    )
                if selection := LargePlan.from_request(state["run"].request):
                    selection.export(workspace, base)
                workspace.prepare_container(base=base, log=run.check_log)
                baseline = report
                if baseline is None:
                    output = CheckOutput(run.check_log)
                    evidence = workspace.check(base=base, log=output)
                    if evidence.exit:
                        return cursor.model_copy(
                            update={
                                "halt": LaneHalt(
                                    code=Halt.base_check_failed,
                                    detail=f"The check {ended(evidence.exit)} at attempt parent {parent}.\n\n"
                                    f"{output.failure(evidence)}",
                                )
                            }
                        )
                    baseline = evidence.report()
                after = workspace.inspect()
                if not after.clean or after.head != parent:
                    raise UnrecognizedCheckout(
                        "The lane setup or check changed its attempt parent. The checkout is preserved."
                    )
            except (ContainerUnavailable, WorkspaceError, ReportUnreadable) as exc:
                return cursor.model_copy(update={"halt": _lane_halt(exc)})
            checked = cursor.checks.for_attempt().model_copy(
                update={"base_tests": baseline}
            )
            next_step = (
                "tests" if any(map(needs_tests, state["plan"].build_slices)) else "edit"
            )
            return cursor.model_copy(
                update={
                    "next": LaneNext(slice=cursor.next.slice, step=next_step),
                    "checks": checked,
                    "dispatch": {},
                    "question": "",
                    "work": WorkState(
                        branch=workspace.branch,
                        base=state["run"].base_branch,
                        attempt_head=after.head,
                        published_head=work.published_head,
                    ),
                }
            )

        return check_base

    def advance(
        lane: BuildLane,
        state: DeliveryState,
        cursor: LaneCursor,
        receipt: DispatchResult | None,
    ) -> LaneCursor:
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
        cancelled = state.get("stop") == "cancelled"
        update: DeliveryUpdate
        try:
            if step == "publish":
                update = workspace.publish_slice(
                    work, item, cursor.checks, recover_only=cancelled
                )
                if not update:
                    return cursor
                next_step = "prepare"
            elif step == "mutate":
                update = mutate(state, local, attempt_parent=work.attempt_head)
                next_step = (
                    "edit"
                    if update.get("checks", cursor.checks).verify == "survived"
                    else "commit"
                )
            else:
                receipts = {
                    key: value
                    for saved in build.cursors.values()
                    for key, value in saved.accepted_receipts.items()
                }
                prior = visible_tests(
                    workspace,
                    work.attempt_head,
                    confirmed(base, build),
                    receipts,
                    journal,
                )
                current = visible_tests(
                    workspace,
                    work.attempt_head,
                    {child: work.attempt_head},
                    accepted,
                    journal,
                ).declarations
                proof = LaneProof(item, prior, current)
                if step == "tests":
                    assert receipt is not None
                    update = tests(state, local, receipt=receipt, lane=proof)
                    checked = update.get("checks", cursor.checks)
                    if (
                        not update.get("halt")
                        and checked.accepted_digest
                        and not checked.failure_output
                    ):
                        attempt_id = receipt.get("attempts", [])[-1].get("attempt_id")
                        assert attempt_id is not None
                        accepted[child] = attempt_id
                        next_step = "edit"
                elif step == "edit":
                    update = edit(state, local, receipt=receipt, lane=proof)
                    if (
                        not update.get("human_question")
                        and update.get("checks", cursor.checks).verify == "pass"
                    ):
                        next_step = "mutate"
                elif cursor.model is None:
                    update = stopped(
                        Halt.publication_model_missing,
                        "Publication needs the accepted builder model.",
                    )
                else:
                    if cancelled and workspace.inspect().head == work.attempt_head:
                        return cursor
                    no_change = None
                    if workspace.tree(work.attempt_head) == cursor.checks.checked_tree:
                        attempt = next(
                            row
                            for row in reversed(state.get("attempts", []))
                            if row["stage"] == "implement"
                            and row.get("slice_issue") == child
                            and row["outcome"] == "ran"
                        )
                        receipt_id = attempt.get("attempt_id")
                        assert receipt_id is not None
                        durable = journal.read(receipt_id)
                        if not isinstance(durable, bool):
                            no_change = NoChangeProof(
                                work.attempt_head,
                                ImplementOutput.model_validate(durable.outcome.output),
                            )
                    head = workspace.commit_slice(
                        work,
                        item,
                        cursor.checks,
                        commit_message(state, cursor.model),
                        prior.paths,
                        proof=no_change,
                    )
                    update = {
                        "work": work.model_copy(update={"head_sha": head}),
                        "checks": cursor.checks.model_copy(
                            update={"verified_head": head}
                        ),
                    }
                    next_step = "publish"
        except (ContainerUnavailable, WorkspaceError, ReportUnreadable) as exc:
            return cursor.model_copy(update={"halt": _lane_halt(exc)})
        if halt := update.get("halt"):
            return cursor.model_copy(
                update={
                    "work": update.get("work", work),
                    "checks": update.get("checks", cursor.checks),
                    "halt": LaneHalt(
                        code=Halt(halt), detail=update.get("halt_detail", "")
                    ),
                }
            )
        checks = update.get("checks", cursor.checks)
        published = step == "publish"
        if published:
            checks = checks.model_copy(
                update={
                    "accepted_digest": "",
                    "acceptance_tests": [],
                    "verify": "",
                    "failure_output": "",
                    "check_exit_code": None,
                }
            )
        return cursor.model_copy(
            update={
                "next": LaneNext(
                    slice=cursor.next.slice + int(published), step=next_step
                ),
                "work": update.get("work", work),
                "checks": checks,
                "accepted_receipts": accepted,
                "dispatch": {},
                "question": update.get("human_question", ""),
                "model": update.get("models_used", {}).get("implement", cursor.model),
                "builder_session": update.get("builder_session", cursor.builder_session)
                if step == "edit"
                else None
                if published
                else cursor.builder_session,
            }
        )

    return LaneSteps(dispatch, advance, prepare)


def _lane_halt(
    exc: ContainerUnavailable | WorkspaceError | ReportUnreadable,
) -> LaneHalt:
    code = (
        Halt.env_unavailable
        if isinstance(exc, ContainerUnavailable)
        else Halt.dirty_worktree
        if isinstance(exc, UnrecognizedCheckout)
        else Halt.implementation_rejected
        if isinstance(exc, ImplementationRejected)
        else Halt.base_check_failed
        if isinstance(exc, ReportUnreadable)
        else Halt.git_failed
    )
    return LaneHalt(code=code, detail=str(exc))
