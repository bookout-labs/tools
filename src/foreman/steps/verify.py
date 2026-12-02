"""Verify: drive the published head with the target repository's own verify skill and post the evidence for review."""

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from foreman.dispatch import DISPATCH
from foreman.github import ForgeError
from foreman.outcomes import Halt, stopped
from foreman.redaction import register_public_shas
from foreman.verify_evidence import (
    checked_trace,
    pinned_rig,
    post_evidence,
    replay_mode,
    replay_summary,
)
from foreman.stage_output import (
    LARGE_PLAN_TRACE,
    SyntheticReceipt,
    VerifyCriterionRecord,
    VerifyState,
)
from foreman.state import DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, hand_fixes, human_stop
from foreman.workspace import LargePlan, ContainerUnavailable, WorkState, WorkspaceError

HALTS = [
    Halt.dirty_worktree,
    Halt.env_unavailable,
    Halt.git_failed,
    Halt.publish_failed,
    Halt.publication_unreconciled,
    Halt.criterion_unverified,
]
HEAD_MOVED = "head_moved"


def drive(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    work, verify = state.get("work", WorkState()), state.get("verify", VerifyState())
    head = work.published_head
    if head and verify.outcome == "driven" and verify.tested_head == head:
        # A resumed stage posts the evidence it reached for this head; post marks it stale if the head moved.
        return {"stop": ""}
    try:
        if not head or state["checks"].verified_head != head:
            raise WorkspaceError("Verify needs the published checked head.")
        before = run.workspace.inspect()
        if before.head != head:
            # As in Review, Implement checks the checkout's current head again.
            return {"stop": HEAD_MOVED, "checks": state["checks"].for_attempt()}
        if not before.clean or before.branch != work.branch:
            return stopped(
                Halt.dirty_worktree,
                "Verify needs the clean delivery branch at the published head.",
            )
        pr = run.forge.pull_request_for(state["run"].repo, work.branch)
        if pr is None:
            raise ForgeError("The delivery branch has no pull request.")
        if pr.headRefOid != head:
            return {
                "stop": HEAD_MOVED,
                "work": work.moved_to(pr.headRefOid),
                "checks": state["checks"].for_attempt(),
                "merge": hand_fixes(
                    state.get("merge"),
                    run.forge,
                    state["run"].repo,
                    head,
                    pr.headRefOid,
                ),
            }
    except (WorkspaceError, ForgeError) as exc:
        return stopped(Halt.git_failed, str(exc))
    try:
        # A resumed dispatch can reuse its saved prompt and read roots.
        if path := state["checks"].verify_skill:
            run.workspace.pin_verify_skill(
                state["checks"].candidate_base(state["run"].base_sha), path
            )
        # The verifier drives in the run's container, built again from the contract at the pinned base when the run has none.
        run.workspace.prepare_container(base=state["run"].base_sha, log=run.check_log)
    except ContainerUnavailable as exc:
        return stopped(Halt.env_unavailable, str(exc))
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    replay = None
    if "lane_build" in state:
        trace, admission = state["lane_build"].trace, state["review"].review_run_id
        if not trace or not trace.digest or not admission:
            return stopped(
                Halt.env_unavailable,
                "Verify needs the accepted checked trace and its admission.",
            )
        try:
            journal = run.dispatch("trace_check", state, "").journal
            checked = checked_trace(journal, trace.checker_receipt, trace.digest)
            replay = pinned_rig(state, run.workspace).replay(
                admission, head, trace.digest, checked, replay_mode(state)
            )
        except (ContainerUnavailable, OSError, ValueError) as exc:
            return stopped(Halt.env_unavailable, str(exc))
        except WorkspaceError as exc:
            return stopped(Halt.git_failed, str(exc))
    result = run.call(DISPATCH, "verify", state)
    update = run.apply("verify", state, result)
    if update.get("halt"):
        return {**update, "stop": update.get("halt") or ""}
    # Evidence from a drive that left the checkout changed or unreadable is never saved, so a resume can't post it.
    unchecked: DeliveryUpdate = {**update}
    unchecked.pop("verify", None)
    try:
        after = run.workspace.inspect()
    except WorkspaceError as exc:
        return {**unchecked, **stopped(Halt.git_failed, str(exc))}
    if after != before:
        return {
            **unchecked,
            **stopped(
                Halt.dirty_worktree,
                "The verifier changed the checkout. It is kept as evidence.",
            ),
        }
    if replay is not None:
        assert "verify" in update
        accepted = update["verify"]
        receipt = SyntheticReceipt(
            report=replay.report.identity.filename, digest=replay.digest
        )
        audit: VerifyCriterionRecord = {
            "criterion": LARGE_PLAN_TRACE,
            "result": "passed" if replay.report.passed else "unverified",
            "observation": replay_summary(replay.report),
            "evidence": f"Foreman replay seal {replay.digest}.",
        }
        update["verify"] = accepted.model_copy(
            update={"synthetic": receipt, "criteria": [*accepted.criteria, audit]}
        )
    return {**update, "stop": ""}


def post(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    verify, work, repo = (
        state.get("verify", VerifyState()),
        state.get("work", WorkState()),
        state["run"].repo,
    )
    try:
        pr = run.forge.pull_request_for(repo, work.branch)
    except ForgeError as exc:
        return stopped(Halt.git_failed, str(exc))
    if pr is None or pr.state != "OPEN":
        return stopped(
            Halt.publish_failed,
            "The pull request is closed or missing, so the evidence was not posted.",
        )
    register_public_shas((pr.headRefOid, pr.baseRefOid, verify.tested_head))
    posted = post_evidence(state, run, pr, verify)
    if not isinstance(posted, VerifyState):
        return posted
    if posted.stale:
        try:
            merge = hand_fixes(
                state.get("merge"), run.forge, repo, verify.tested_head, pr.headRefOid
            )
        except ForgeError as exc:
            return {**stopped(Halt.git_failed, str(exc)), "verify": posted}
        return {
            "stop": HEAD_MOVED,
            "work": work.moved_to(pr.headRefOid),
            "checks": state["checks"].for_attempt(),
            "verify": posted,
            "merge": merge,
        }
    # The verdict routes (verify A): a failed criterion goes back to Implement and counts once toward the failed-check cap, and
    # a drivable criterion that is unverified stops the run. Missing proof is unverified, never passed.
    checks, plan = state["checks"], state["plan"]
    if any(item["result"] == "failed" for item in verify.criteria):
        failures = checks.verify_failures + int(verify.outcome != "posted")
        return {
            "stop": "failed",
            "verify": posted,
            "checks": checks.model_copy(update={"verify_failures": failures}),
        }
    reported, blocked = (
        {item["criterion"]: item for item in verify.criteria},
        list[str](),
    )
    if LargePlan.from_request(state["run"].request):
        # The synthetic audit is head-bound evidence. The saved slice criteria still decide Verify's route.
        reported.pop(LARGE_PLAN_TRACE, None)
    for label, criterion in plan.build_criteria():
        proof, item = criterion["proof"], reported.get(label)
        # A criterion the plan marked not drivable, with its reason, does not block.
        if (proof["kind"] == "drive" and proof["not_drivable"]) or (
            item is not None and item["result"] == "passed"
        ):
            continue
        blocked.append(
            f"{label}: "
            + (
                f"{item['observation']} Blocker: {item['evidence']}"
                if item is not None
                else "the verifier reported no result for it."
            )
        )
    if blocked:
        return {
            **stopped(
                Halt.criterion_unverified,
                "Verify could not prove each drivable criterion at "
                f"{verify.tested_head}.\n" + "\n".join(f"- {line}" for line in blocked),
            ),
            "verify": posted,
        }
    return {"stop": "posted", "verify": posted}


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def ended(state: DeliveryState, success: str) -> str:
        return "halted" if state.get("halt") else state.get("stop") or success

    declarations: dict[str, object] = {
        "halts": [halt.value for halt in HALTS],
        "retries": {},
    }
    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("drive", run.bind(drive))
        .add_node("post", run.bind(post))
        .add_conditional_edges(
            "drive",
            lambda state: ended(state, "driven"),
            {"driven": "post", HEAD_MOVED: END, "cancelled": END, "halted": END},
        )
        .add_conditional_edges(
            "post",
            lambda state: (
                "unverified"
                if state.get("halt") == Halt.criterion_unverified
                else ended(state, "posted")
            ),
            {
                "posted": END,
                "failed": END,
                "unverified": END,
                HEAD_MOVED: END,
                "halted": END,
            },
        )
    )
    return run.compile("verify", graph, declarations)
