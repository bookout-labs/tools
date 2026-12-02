"""Arm, observe and confirm the reviewed head, then release dependents or file the revert."""

from dataclasses import dataclass
from datetime import UTC, datetime
import time
from typing import NoReturn

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from foreman.contract import CONTRACT_PATH, parse_contract, run_production_check
from foreman.github import (
    MERGE_HOLD_VARIABLE,
    READY_LABEL,
    SLICE_LABEL,
    ForgeError,
    HandoffChanged,
    VariablesUnreadable,
    MergeNotArmed,
    QueueRejected,
    find_or_create_issue,
    merge_command,
    open_dependents,
)
from foreman.outcomes import Halt, stopped
from foreman.readiness import (
    Escape,
    MergeReceipt,
    MergeState,
    MergeWait,
    Observation,
    ProductionCheckRun,
)
from foreman.review_round import ReviewRound, history
from foreman.stage_output import HumanPrompt, StoredSlice, merge_marker, spec_digest
from foreman.state import (
    DeliveryState,
    DeliveryUpdate,
    ReviewState,
    WorkState,
    pull_request_number,
)
from foreman.steps import (
    StageInput,
    StageRun,
    cancel,
    hand_fixes,
    human_stop,
    merge_authorization,
    merge_authorized,
)
from foreman.studio.production import pending_release
from foreman.workspace import LargePlan

HALTS = [
    Halt.merge_held,
    Halt.merge_not_armed,
    Halt.readiness_unavailable,
    Halt.merged_unreviewed,
    Halt.production_unconfirmed,
]
REPAIRS = ("red", "conflict", "queue_rejected")
# GitHub sends no event when it has computed mergeability, so the step that read the PR reads it again for up to a minute.
MERGEABILITY_SECONDS, REREAD_SECONDS = 60, 5
UNAVAILABLE = ("policy", "uncomputed")  # Adding Ready again re-reads GitHub.
EVIDENCE_CHARACTERS = (
    20_000  # Keep the regression issue under GitHub's 65,536-character body limit.
)


@dataclass(frozen=True)
class Reviewed:
    """The reviewed pull request that each merge step decides on, and the updates the steps share."""

    state: DeliveryState
    run: StageRun

    @property
    def target(self) -> tuple[str, int | None, str, str]:
        run, state = self.state["run"], self.state
        return (
            run.repo,
            run.issue,
            state.get("work", WorkState()).branch,
            state["checks"].verified_head,
        )

    @property
    def report(self) -> tuple[ReviewRound | None, int | None]:
        rounds = history({"rounds": self.state["review"].review_findings}).rounds
        return (rounds[-1] if rounds else None), pull_request_number(self.state)

    @property
    def answers(
        self,
    ) -> list[
        str
    ]:  # The human's saved answers at the head_unverified gate. The last one may cancel the run.
        return [
            saved["answer"]
            for saved in self.state["plan"].human_qa
            if saved["stage"] == "merge"
        ]

    @property
    def large_plan(self) -> bool:
        return LargePlan.from_request(self.state["run"].request) is not None

    def observe(self, merge: MergeState) -> tuple[Observation, MergeState]:
        repo, issue, branch, head = self.target
        assert issue is not None
        deadline = time.monotonic() + MERGEABILITY_SECONDS
        forge, number = self.run.forge, self.run.merged_pr
        observation = (
            forge.readiness(repo, issue, branch, head, merged_pr=number)
            if number is not None and number == pull_request_number(self.state)
            else forge.readiness(repo, issue, branch, head)
        )
        while (
            observation.outcome == "uncomputed"
            and (left := deadline - time.monotonic()) > 0
        ):
            time.sleep(min(REREAD_SECONDS, left))
            observation = forge.readiness(repo, issue, branch, head)
        return observation, merge.model_copy(
            update={"observation": observation.model_dump(mode="json")}
        )

    @staticmethod
    def wait(pause: MergeWait | HumanPrompt) -> NoReturn:
        """Pause for a GitHub event or the human's answer. The runner restarts the stage with the answer saved, so a wake reads GitHub once."""
        interrupt(pause.model_dump())
        raise AssertionError("A paused merge stage restarts instead of resuming.")

    @staticmethod
    def halt(merge: MergeState, code: Halt, detail: str) -> DeliveryUpdate:
        return {**stopped(code, detail), "merge": merge}

    def repair(
        self,
        merge: MergeState,
        detail: str,
        moved: str | None = None,
        *,
        conflict: bool = False,
        fresh_base: bool = False,
    ) -> DeliveryUpdate:
        """Route GitHub's evidence to implementation, which fetches a moved head or merges a conflicting base."""
        if self.large_plan and (conflict or fresh_base):
            return self.halt(
                merge,
                Halt.merge_not_armed,
                f"{detail} Cancel and reconcile a fresh base before admitting the plan again.",
            )
        work, review = self.state.get("work", WorkState()), self.state["review"]
        checks = (
            self.state["checks"]
            .for_attempt()
            .model_copy(
                update={"verify": "fail", "failure_output": f"GitHub: {detail}"}
            )
        )
        return {
            "stop": "repair",
            "merge": merge.model_copy(update={"status": "not_armed", "receipt": None}),
            "checks": checks,
            "work": work.moved_to(moved, conflict=conflict),
            "review": ReviewState(
                review_findings=review.review_findings,
                settled_rulings=review.settled_rulings,
                review_run_id=review.review_run_id,
            ),
        }


def arm(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if late := human_stop(state, run, Halt.readiness_unavailable, merging=True):
        return {
            "stop": "closed_or_merged",
            **late,
            "merge": state.get("merge", MergeState()),
        }
    pull, receipt, forge, saved_merge = (
        Reviewed(state, run),
        state["review"].review_receipt,
        run.forge,
        state.get("merge", MergeState()),
    )
    (repo, issue, branch, head), (report, number) = pull.target, pull.report
    merge = MergeState(
        status="not_armed",
        receipt=saved_merge.receipt,
        command=merge_command("<node-id>", head or "<sha>"),
        escapes=saved_merge.escapes,
    )
    if (
        not head
        or issue is None
        or not branch
        or report is None
        or number is None
        or report.blockers
        or report.reviewed_head != head
        or not receipt
        or receipt["state"] != "COMMENTED"
        or receipt["commit_id"] != head
    ):
        return pull.halt(
            merge,
            Halt.merge_not_armed,
            "Renew review and its posted receipt at the verified head.",
        )
    if pull.answers[-1:] == [
        "cancel"
    ]:  # A cancellation saved at the head_unverified gate ends the run there.
        return {"stop": "head_unverified", "merge": merge}
    if (
        merge.receipt
        and (saved := MergeReceipt.model_validate(merge.receipt)).source_head == head
        and (saved.repo, saved.pr) == (repo, number)
    ):
        if saved_merge.status == "armed":
            return {"stop": "already_armed", "merge": saved_merge}
        try:
            confirmed = forge.reconcile_merge(saved)
        except QueueRejected as exc:
            return pull.repair(merge, str(exc), fresh_base=True)
        except HandoffChanged:
            merge = merge.model_copy(update={"receipt": None})
        except MergeNotArmed as exc:
            return pull.halt(merge, Halt.merge_not_armed, str(exc))
        else:
            return {
                "stop": "already_armed",
                "merge": merge.model_copy(
                    update={
                        "status": "armed",
                        "receipt": confirmed.model_dump(mode="json"),
                    }
                ),
            }
    try:
        hold = forge.variables(repo).get(MERGE_HOLD_VARIABLE)
    except VariablesUnreadable as exc:
        return pull.halt(
            merge, Halt.merge_held, f"could not read {MERGE_HOLD_VARIABLE}: {exc}"
        )
    if hold:
        return pull.halt(
            merge,
            Halt.merge_held,
            f"{MERGE_HOLD_VARIABLE} is set" + (f": {hold}" if hold.strip() else "."),
        )
    try:
        observation, merge = pull.observe(merge)
    except ForgeError as exc:
        return pull.halt(
            merge,
            Halt.readiness_unavailable,
            f"GitHub merge readiness could not be read. {exc}",
        )
    pr = observation.pr
    if pr.merged or observation.outcome == "closed":
        return {"stop": "closed_or_merged", "merge": merge}
    if observation.outcome == "head_changed":
        return {"stop": "head_unverified", "merge": merge}
    if observation.outcome == "retargeted" or pr.number != number:
        return pull.halt(merge, Halt.merge_not_armed, observation.detail())
    if observation.outcome in UNAVAILABLE:
        return pull.halt(merge, Halt.readiness_unavailable, observation.detail())
    # A failure goes to its repair before a moved base buys a review that the repair would discard.
    if observation.outcome in REPAIRS:
        return pull.repair(
            merge,
            observation.detail(),
            conflict=observation.outcome == "conflict",
            fresh_base=observation.outcome == "queue_rejected"
            or pr.base.sha != report.base,
        )
    if pr.base.sha != report.base:
        return {"stop": "reviewable_head", "merge": merge}
    if observation.outcome == "pending":
        pull.wait(MergeWait(step="arm", detail=observation.detail()))
    if pull.large_plan:
        try:
            gate = merge_authorization(state, run, observation, report)
        except ForgeError as exc:
            return pull.halt(
                merge,
                Halt.readiness_unavailable,
                f"GitHub could not confirm repository approval: {exc}",
            )
        if isinstance(gate, str):
            return pull.halt(merge, Halt.merge_not_armed, gate)
        if gate:
            pull.wait(gate)
    try:
        armed = forge.arm_auto_merge(repo, issue, branch, head, observation)
    except QueueRejected as exc:
        return pull.repair(merge, str(exc), fresh_base=True)
    except MergeNotArmed as exc:
        return pull.halt(merge, Halt.merge_not_armed, str(exc))
    update = (
        {"status": "skipped"}
        if armed is None
        else {"status": "armed", "receipt": armed.model_dump(mode="json")}
    )
    return {"stop": "armed", "merge": merge.model_copy(update=update)}


def observe(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    pull, forge, merge = (
        Reviewed(state, run),
        run.forge,
        state.get("merge", MergeState()),
    )
    (repo, _, _, head), (report, number) = pull.target, pull.report
    late: DeliveryUpdate = (
        cancel(state, run, Halt.readiness_unavailable, merging=True)
        if pull.answers[-1:] == ["cancel"]
        else {}
    )
    if late.get("stop"):
        return {**late, "merge": merge}
    try:
        observation, merge = pull.observe(merge)
    except ForgeError as exc:
        return pull.halt(
            merge,
            Halt.readiness_unavailable,
            f"GitHub could not report the pull request. {exc}",
        )
    pr = observation.pr
    if pr.merged:
        if (pr.number, pr.head.sha) != (number, head):
            return pull.halt(
                merge.model_copy(update={"observed_head": pr.head.sha}),
                Halt.merged_unreviewed,
                f"GitHub merged PR #{pr.number} at {pr.head.sha}, not the reviewed head {head}. No delivery credit or dependent release.",
            )
        if pull.large_plan and (
            report is None
            or not report.complete
            or report.blockers
            or report.reviewed_head != head
            or not merge_authorized(state, pr.number, head, report.base)
        ):
            return pull.halt(
                merge.model_copy(update={"observed_head": pr.head.sha}),
                Halt.merged_unreviewed,
                f"GitHub merged PR #{pr.number} at {pr.head.sha} without the required review and authorization.",
            )
        sha = pr.merge_commit_sha or ""
        if pending_release(state["run"], run.workspace, sha):
            pull.wait(
                MergeWait(
                    step="observe",
                    detail=f"PR #{pr.number} merged at {sha}. Waiting for the Studio release.",
                )
            )
        return {
            **late,
            "stop": "merged",
            "merge": merge.model_copy(
                update={"status": "merged", "merge_commit_sha": sha}
            ),
        }
    if observation.outcome == "closed":
        return {
            "stop": "closed",
            "merge": merge.model_copy(update={"status": "closed"}),
        }
    if observation.outcome == "retargeted" or pr.number != number:
        return pull.halt(merge, Halt.merge_not_armed, observation.detail())
    if observation.outcome == "head_changed":
        try:
            if owned := forge.descends(repo, head, pr.head.sha):
                merge = hand_fixes(merge, forge, repo, head, pr.head.sha)
        except ForgeError as exc:
            return pull.halt(
                merge,
                Halt.readiness_unavailable,
                f"GitHub could not compare {pr.head.sha} with {head}: {exc}",
            )
        if owned:
            return pull.repair(
                merge, f"The owned pull request moved to {pr.head.sha}.", pr.head.sha
            )
        # A saved answer belongs to its own question, so a new question needs a new answer.
        question = (
            f"PR #{pr.number} moved to {pr.head.sha}, which does not descend from the checked head {head}. "
            "Make the PR head descend from it, or cancel."
        )
        revision = spec_digest(["merge", repo, pr.number, pr.head.sha, *pull.answers])
        pull.wait(HumanPrompt(stage="merge", question=question, revision=revision))
    if observation.outcome in REPAIRS:
        return pull.repair(
            merge,
            observation.detail(),
            conflict=observation.outcome == "conflict",
            fresh_base=observation.outcome == "queue_rejected"
            or report is None
            or pr.base.sha != report.base,
        )
    if observation.outcome in UNAVAILABLE:
        return pull.halt(merge, Halt.readiness_unavailable, observation.detail())
    if merge.receipt is None:
        if merge.status != "skipped":
            return pull.halt(
                merge, Halt.merge_not_armed, f"PR #{pr.number} is open and not armed."
            )
        status = "dry run, so Foreman did not arm it"
    else:
        # The queue tests the head on top of the latest base, so the head and queue entry bind the receipt now.
        try:
            receipt = MergeReceipt.model_validate(merge.receipt).model_copy(
                update={"base": pr.base.sha}
            )
            status = forge.reconcile_merge(receipt).status
        except QueueRejected as exc:
            return pull.repair(merge, str(exc), fresh_base=True)
        except HandoffChanged as exc:
            status = str(exc)
        except MergeNotArmed as exc:
            return pull.halt(merge, Halt.readiness_unavailable, str(exc))
    pull.wait(
        MergeWait(
            step="observe",
            detail=f"PR #{pr.number} at {head}: {status}. Waiting for GitHub to report the merge.",
        )
    )


def confirm(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    merge, target = state.get("merge", MergeState()), state["run"]
    text = run.workspace.tracked_file(target.base_sha, CONTRACT_PATH)
    assert text is not None, "Admission validated the contract at the pinned base."
    check, sha = parse_contract(text).production_check, merge.merge_commit_sha
    code, output = run_production_check(check, sha, run.workspace.root)
    merge = merge.model_copy(
        update={
            "production_check": ProductionCheckRun(
                command=check.command,
                exit_code=code,
                at=datetime.now(UTC).isoformat(timespec="seconds"),
            )
        }
    )
    if code == 0:
        return {"stop": "confirmed", "merge": merge}
    if code is None or code == check.not_deployed_exit:
        ended = output if code is None else f"reported it not deployed (exit {code})"
        return Reviewed.halt(
            merge,
            Halt.production_unconfirmed,
            f"The production check {check.command!r} {ended} for merge commit {sha}. Foreman filed no revert.",
        )
    evidence = f"The production check {check.command!r} exited {code} for merge commit {sha}.\n\n```\n{output[-EVIDENCE_CHARACTERS:]}\n```"
    # A resumed confirm runs the check again, and its failure stays one escape.
    failed = merge.model_copy(
        update={
            "production_failure": evidence,
            "escapes": [
                *(
                    escape
                    for escape in merge.escapes
                    if (escape.kind, escape.key) != ("production_check", sha)
                ),
                Escape(kind="production_check", key=sha, evidence=evidence),
            ],
        }
    )
    if (state["plan"].slice or {}).get("kind") == "revert":
        return Reviewed.halt(
            failed,
            Halt.production_unconfirmed,
            f"{evidence}\n\nThis run is a revert, so Foreman files no further revert.",
        )
    return {"stop": "production_failed", "merge": failed}


def revert(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    """File a regression issue with the failed check's evidence and a Ready revert issue for the merge commit, which admission
    starts as release starts a dependent. No dependent is released."""
    merge, (repo, issue), forge = (
        state.get("merge", MergeState()),
        (state["run"].repo, state["run"].issue),
        run.forge,
    )
    sha = merge.merge_commit_sha

    regression_marker, revert_marker = (
        merge_marker(kind, repo, sha) for kind in ("regression", "revert")
    )
    criterion = {
        "text": f"The default branch no longer carries the changes of merge commit {sha}, and the repository's check passes.",
        "proof": {"kind": "drive", "not_drivable": None},
    }
    item = StoredSlice.model_validate(
        {
            "kind": "revert",
            "merge_commit_sha": sha,
            "title": f"Revert merge commit {sha} of #{issue}",
            "stateful": False,
            "criteria": [criterion],
            "non_goals": [],
            "removed_tests": [],
            "files": [],
        }
    )
    try:
        regressions = find_or_create_issue(
            forge,
            repo,
            f"Regression from merge commit {sha} of #{issue}",
            merge.production_failure,
            [],
            marker=regression_marker,
        )
        reverts = (
            find_or_create_issue(
                forge,
                repo,
                item.title,
                f"The production check failed for Foreman's merge of #{issue}. Regression: #{regressions[0]}.",
                [SLICE_LABEL, READY_LABEL],
                marker=revert_marker,
                child=item,
            )
            if len(regressions) == 1
            else []
        )
    except ForgeError as exc:
        return Reviewed.halt(
            merge,
            Halt.readiness_unavailable,
            f"The revert and regression issues could not be filed: {exc}",
        )
    if len(reverts) != 1:
        return Reviewed.halt(
            merge,
            Halt.readiness_unavailable,
            f"GitHub shows no single regression and revert issue for merge commit {sha}. Adding Ready reads them again.",
        )
    reverted, regression = reverts[0], regressions[0]
    escape = Escape(
        kind="revert",
        key=sha,
        evidence=f"Revert issue #{reverted} and regression issue #{regression} for merge commit {sha}.",
    )
    return {
        "stop": "reverted",
        "released": [f"{repo}#{reverted}"],
        "merge": merge.model_copy(
            update={
                "revert_issue": reverted,
                "regression_issue": regression,
                "escapes": [*merge.escapes, escape],
            }
        ),
    }


def release(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    repo, issue = state["run"].repo, state["run"].issue
    assert issue is not None
    batch = state["plan"].batch_issues
    children = {f"{repo}#{number}".casefold() for number in batch}
    try:
        released = list(
            dict.fromkeys(
                dependent
                for number in [issue, *batch]
                for dependent in open_dependents(run.forge, repo, number)
                if dependent.casefold() not in children
            )
        )
    except ForgeError as exc:
        return Reviewed.halt(
            state.get("merge", MergeState()),
            Halt.readiness_unavailable,
            f"Dependent release could not read GitHub: {exc}",
        )
    return {"released": released, "stop": "released"}


def report(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    return {"stop": "merged"} if state.get("stop") == "released" else {}


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def route(state: DeliveryState) -> str:
        return "halted" if state.get("halt") else state.get("stop", "")

    declarations: dict[str, object] = {
        "halts": [halt.value for halt in HALTS],
        "retries": {},
    }
    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("arm", run.bind(arm))
        .add_node("observe", run.bind(observe))
        .add_node("confirm", run.bind(confirm))
        .add_node("release", run.bind(release))
        .add_node("revert", run.bind(revert))
        .add_node("report", run.bind(report))
        .add_conditional_edges(
            "arm",
            route,
            {
                "halted": "report",
                "cancelled": "report",
                "reviewable_head": "report",
                "repair": "report",
                "armed": "observe",
                "already_armed": "observe",
                "closed_or_merged": "observe",
                "head_unverified": "observe",
            },
        )
        .add_conditional_edges(
            "observe",
            route,
            {
                "halted": "report",
                "cancelled": "report",
                "closed": "report",
                "reviewable_head": "report",
                "repair": "report",
                "merged": "confirm",
            },
        )
        .add_conditional_edges(
            "confirm",
            route,
            {"confirmed": "release", "production_failed": "revert", "halted": "report"},
        )
        .add_conditional_edges(
            "release", route, {"released": "report", "halted": "report"}
        )
        .add_conditional_edges(
            "revert", route, {"reverted": "report", "halted": "report"}
        )
        .add_edge("report", END)
    )
    return run.compile("merge", graph, declarations)
