"""Review: assess the full current pull request, post one exact-head report and route on its evidence."""

from dataclasses import replace
from functools import partial
from typing import Literal

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import TypeAdapter

from foreman.contracts import InvalidOutput
from foreman.dispatch import DISPATCH
from foreman.finding import CHECK_EVIDENCE, Weight, blocks, describe_weight
from foreman.github import (
    CommandTimedOut,
    ForgeError,
    PullRequest,
    ReviewComment,
    ReviewMoved,
)
from foreman.lanes import pinned_lanes
from foreman.outcomes import Halt, stopped
from foreman.proof import is_test_file
from foreman.redaction import register_public_shas
from foreman.review_round import history
from foreman.stage_output import Finding, names_mutation
from foreman.stages import HEAD_MOVED, review_checkout, review_head_moved
from foreman.state import DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, human_stop
from foreman.verify_evidence import review_dispatch
from foreman.workspace import (
    ContainerUnavailable,
    LargePlan,
    ReviewScope,
    TimedOut,
    UnrecognizedCheckout,
    WorkspaceError,
    WorktreeInspectionFailed,
)

HALTS = [
    Halt.review_cap,
    Halt.review_not_posted,
    Halt.dirty_worktree,
    Halt.env_unavailable,
    Halt.git_failed,
    Halt.publication_unreconciled,
]
# Foreman's own advisory finding, which names each changed file outside the plan's file list and the tests.
OUTSIDE_PLAN = "foreman-outside-plan"


def inspect(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    review = state["review"]
    try:
        rounds = history({"rounds": review.review_findings}).rounds
    except InvalidOutput as exc:
        return stopped(Halt.invalid_output, str(exc))
    head = state["checks"].verified_head
    target = (state.get("dispatch_plan") or {}).get("target")
    last = rounds[-1] if rounds else None
    try:
        if not head:
            raise WorktreeInspectionFailed("The run did not record a verified HEAD.")
        worktree = run.workspace.inspect()
        if worktree.head != head:
            return review_head_moved(state)
        review_checkout(state, run.workspace, worktree)
        if (
            last
            and last.complete
            and not review.review_receipt
            and target
            and last.reviewed_head == head
            and (target["headRefOid"], target["baseRefOid"]) == (head, last.base)
        ):
            return {"stop": ""}
        # The reviewer runs its commands in the run's container, built again when the run has none, as Verify does.
        run.workspace.prepare_container(base=state["run"].base_sha, log=run.check_log)
    except ContainerUnavailable as exc:
        return stopped(Halt.env_unavailable, str(exc))
    except UnrecognizedCheckout as exc:
        return stopped(Halt.dirty_worktree, str(exc))
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    if "lane_build" in state:
        run = replace(run, dispatch=partial(review_dispatch, run))

    def settle(current: DeliveryState, answer: str) -> DeliveryUpdate:
        # The human's ruling on a disputed scope or rule settles it for the fresh review of this head.
        current_review = current["review"]
        past = history(
            {
                "rounds": current_review.review_findings,
                "settled": current_review.settled_rulings,
            }
        )
        rulings = [ruling.model_dump() for ruling in past.settled] + [
            {"id": f"design:{len(past.rounds)}", "text": answer}
        ]
        return {
            "review": current_review.model_copy(update={"settled_rulings": rulings})
        }

    def bound(current: DeliveryState) -> list[object]:
        # The question binds the verified head and the findings of the round that asked it (item 18).
        asked = history({"rounds": current["review"].review_findings}).rounds[-1]
        return [
            current["checks"].verified_head,
            [[finding.id, finding.location] for finding in asked.findings],
        ]

    # One round is three fresh sessions, one per fixed question, that post together as one report (item 17).
    update: DeliveryUpdate = {}
    current: DeliveryState = state
    while True:
        try:
            answered, _ = run.consult(
                DISPATCH, "review", current, bound, answered=settle
            )
        except ReviewMoved as exc:
            return {
                **update,
                **review_head_moved(
                    current, exc.head or current["checks"].verified_head
                ),
            }
        except ContainerUnavailable as exc:
            return {**update, **stopped(Halt.env_unavailable, str(exc))}
        attempts = [*update.get("attempts", []), *answered.pop("attempts", [])]
        update = {**update, **answered, "attempts": attempts}
        if update.get("halt") or update.get("stop") == "cancelled":
            return update
        current = {
            **current,
            **update,
            "attempts": [*state.get("attempts", []), *attempts],
        }
        if history({"rounds": current["review"].review_findings}).rounds[-1].complete:
            # The round's own result replaces the route an earlier round left.
            return {**update, "stop": ""}


def demonstrate(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    """Run each blocking pass (a) or (b) finding's demonstration at the reviewed head. One that does not fail leaves the
    finding advisory. Add Foreman's advisory finding for the changed files outside the plan's list and the tests."""
    review, head = state["review"], state["checks"].verified_head
    report = history({"rounds": review.review_findings}).rounds[-1]
    claims = state["checks"].equivalent_mutations

    def demonstrated(finding: Finding) -> Finding:
        demonstration = finding.demonstration
        if (
            finding.kind == CHECK_EVIDENCE
            or finding.review_pass not in ("a", "b")
            or finding.ruling_id is not None
            or not blocks(finding.weight)
            or (finding.review_pass == "b" and finding.cites is not None)
        ):
            return finding
        if demonstration is None:
            # A pass (b) finding that rejects an equivalent-mutation claim needs no demonstration. Foreman's mutation run
            # already showed that no test notices the mutation, so the finding cites the line it rejects (IM12).
            rejects = finding.review_pass == "b" and any(
                names_mutation(finding.record(), mutation) for mutation in claims
            )
            return (
                finding.model_copy(update={"cites": finding.location})
                if rejects
                else finding
            )
        files = (
            {demonstration["file"]["path"]: demonstration["file"]["content"]}
            if demonstration["file"]
            else {}
        )
        result = run.workspace.demonstrate(
            demonstration["command"],
            files,
            base=state["run"].base_sha,
            log=run.check_log,
        )
        # A demonstration that ran out of time did not fail, so its finding stays advisory.
        return finding.model_copy(
            update={
                "demonstration_exit": None if isinstance(result, TimedOut) else result
            }
        )

    listed = {path for item in state["plan"].build_slices for path in item["files"]}
    try:
        if "lane_build" in state and (plan := pinned_lanes(run.workspace, state)):
            listed.update(plan.integration.generated_files)
        worktree = run.workspace.inspect()
        if worktree.head != head:
            return review_head_moved(state)
        review_checkout(state, run.workspace, worktree)
        findings = [
            demonstrated(finding)
            for finding in report.findings
            if finding.id != OUTSIDE_PLAN
        ]
        context = run.workspace.review_context(report.base, report.reviewed_head)
    except ContainerUnavailable as exc:
        return stopped(Halt.env_unavailable, str(exc))
    except UnrecognizedCheckout as exc:
        return stopped(Halt.dirty_worktree, str(exc))
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    if outside := sorted(
        path
        for path in context.head.changed | context.base.changed
        if path not in listed and not is_test_file(path)
    ):
        side: Literal["head", "base"] = (
            "head" if outside[0] in context.head.files else "base"
        )
        findings.append(
            Finding(
                id=OUTSIDE_PLAN,
                kind="scope",
                ruling_id=None,
                weight=Weight(
                    path="The current diff changes an unlisted file outside tests.",
                    likelihood="every run",
                    cost="misleading text",
                ),
                summary="The change touches files outside the plan's list.",
                location={"side": side, "path": outside[0], "line": None},
                impact="These files are not in the plan's file list.",
                evidence=", ".join(outside),
                demonstration=None,
                cites=None,
            )
        )
    report = report.model_copy(update={"findings": findings})
    blockers = report.blockers
    return {
        "review": review.model_copy(
            update={
                "review": "changes" if blockers else "approve",
                "detail": "\n".join(finding.summary for finding in blockers),
                "review_findings": [
                    *review.review_findings[:-1],
                    report.model_dump(mode="json"),
                ],
                "findings": [finding.record() for finding in blockers],
            }
        )
    }


def post(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    review = state["review"]
    if review.review_receipt:
        return {}
    assert "dispatch_plan" in state and review.review_run_id
    plan = state["dispatch_plan"]
    assert plan["target"] is not None and plan["scope"] is not None
    rounds = history({"rounds": review.review_findings}).rounds
    report = rounds[-1]
    target = PullRequest.model_validate(plan["target"])
    repo = state["run"].repo
    if report.reviewed_head != state["checks"].verified_head or (
        report.reviewed_head,
        report.base,
    ) != (target.headRefOid, target.baseRefOid):
        return review_head_moved(state)
    register_public_shas((target.headRefOid, target.baseRefOid))
    scope = TypeAdapter(ReviewScope).validate_python(plan["scope"])
    route = "blocking" if report.blockers else "none"
    body = [
        f"Review route: {route}. Head: {report.reviewed_head}. Base ref: {report.base}."
    ]
    for review_pass, provenance in report.provenance.items():
        reason = (provenance.reason or "not needed").replace("_", " ")
        body.append(
            f"Pass ({review_pass}) reviewer {provenance.reviewer}; implemented by {', '.join(provenance.contributors)}; "
            f"same-family fallback: {reason}."
        )
    if scope.inline is None:
        body.append(
            "The review patch could not be parsed, so every finding is listed here instead of inline."
        )
    comments: list[ReviewComment] = []
    for finding in sorted(report.findings, key=lambda item: not item.blocking):
        if finding.kind == CHECK_EVIDENCE:
            body.append(f"### Check evidence\n\n{finding.evidence}")
            continue
        location = finding.location
        path, line = location["path"], location["line"]
        label = (
            f"Note, settled by {finding.ruling_id}"
            if finding.ruling_id
            else "Blocking"
            if finding.blocking
            else "Note"
        )
        message = (
            f"[{label}, pass ({finding.review_pass})] {finding.summary}\n\n"
            f"{describe_weight(finding.weight)}\n\nImpact: {finding.impact}\n\nEvidence: {finding.evidence}"
        )
        if (
            location["side"] == "head"
            and line is not None
            and scope.inline is not None
            and (path, line) in scope.inline
        ):
            comments.append(
                {"path": path, "line": line, "side": "RIGHT", "body": message}
            )
        else:
            body.append(
                f"{location['side']} {f'{path}:{line}' if line is not None else path} {message}"
            )
    marker = (
        f"{review.review_run_id}:{len(rounds)}:{report.base}:{report.reviewed_head}"
    )
    try:
        # The forge rechecks the PR, head and base, and adopts the report that carries this marker before it writes another.
        receipt = run.forge.post_review(
            repo, target, "\n\n".join(body), comments, marker=marker
        )
    except ReviewMoved as exc:
        return review_head_moved(state, exc.head or report.reviewed_head)
    except CommandTimedOut as exc:
        return stopped(
            Halt.publication_unreconciled,
            f"The review may have posted ({exc}). Foreman reconciles it by its marker.",
        )
    except ForgeError as exc:
        return stopped(Halt.review_not_posted, str(exc))
    if receipt["state"] != "COMMENTED" or receipt["commit_id"] != report.reviewed_head:
        return stopped(
            Halt.review_not_posted,
            "The review receipt does not match the submitted COMMENT.",
        )
    return {"review": review.model_copy(update={"review_receipt": receipt})}


def route(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    review = state["review"]
    past = history({"rounds": review.review_findings})
    blocked = bool(past.rounds and past.rounds[-1].blockers)
    large_plan = LargePlan.from_request(state["run"].request)
    cap = min(2, run.max_rounds) if large_plan else run.max_rounds
    offset = run.start.review_round_offset if run.start else 0
    blocking = sum(
        round.complete and bool(round.blockers) for round in past.rounds[offset:]
    )
    if blocked and blocking >= cap:
        return stopped(
            Halt.review_cap,
            f"Review requested changes after {blocking} rounds. Last review: {review.detail}",
        )
    if blocked and large_plan:
        return {"stop": "blocking", "builder_session": None}
    return {"stop": "blocking" if blocked else "none"}


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def ended(state: DeliveryState) -> str | None:
        if state.get("halt"):
            return "halted"
        stop = state.get("stop")
        return stop if stop in {HEAD_MOVED, "cancelled"} else None

    declarations: dict[str, object] = {
        "halts": [halt.value for halt in HALTS],
        "retries": {"blocking_rounds": "src/foreman/models.toml#max_review_rounds"},
    }
    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("inspect", run.bind(inspect))
        .add_node("demonstrate", run.bind(demonstrate))
        .add_node("post", run.bind(post))
        .add_node("route", run.bind(route))
        .add_conditional_edges(
            "inspect",
            lambda state: ended(state) or "assessed",
            {
                "assessed": "demonstrate",
                HEAD_MOVED: END,
                "cancelled": END,
                "halted": END,
            },
        )
        .add_conditional_edges(
            "demonstrate",
            lambda state: ended(state) or "demonstrated",
            {"demonstrated": "post", HEAD_MOVED: END, "halted": END},
        )
        .add_conditional_edges(
            "post",
            lambda state: ended(state) or "posted",
            {"posted": "route", HEAD_MOVED: END, "halted": END},
        )
        .add_conditional_edges(
            "route",
            lambda state: "halted" if state.get("halt") else state.get("stop", ""),
            {"blocking": END, "none": END, "halted": END},
        )
    )
    return run.compile("review", graph, declarations)
