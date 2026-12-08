"""The adapters and worker conversation that every stage's steps share."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import wraps

from langgraph.graph import START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt

from foreman.budget import cut_off
from foreman.check_output import TestReport
from foreman.container import ContainerUnavailable
from foreman.dispatch import DispatchInput, DispatchResult, DispatchRun, DispatchState
from foreman.doctor import GreenChecks
from foreman.github import (
    Forge,
    ForgeError,
    ProductionConfirmation,
    human_comment_records,
)
from foreman.lane_workspace import LaneCheckKey
from foreman.outcomes import (
    ESCAPE as ESCAPE,
)
from foreman.outcomes import (
    STOP as STOP,
)
from foreman.outcomes import (
    Halt,
    stopped,
)
from foreman.outcomes import (
    is_escape as is_escape,
)
from foreman.outcomes import (
    is_stop as is_stop,
)
from foreman.readiness import Escape, MergeState, MergeWait, Observation
from foreman.report import Rewrite, no_rewrite
from foreman.review_round import ReviewRound
from foreman.stage_output import (
    LARGE_PLAN_TRACE,
    AttemptRecord,
    DispatchResume,
    DispatchStage,
    GateReply,
    GateStage,
    HumanAnswer,
    HumanPrompt,
    PlanState,
    ReviewState,
    VerifyState,
    spec_digest,
)
from foreman.state import (
    ChecksState,
    DeliveryFields,
    DeliveryState,
    DeliveryUpdate,
    RunState,
    StartSettings,
)
from foreman.verify_evidence import replay_summary, saved_replay
from foreman.workspace import (
    CheckLog,
    UnrecognizedCheckout,
    Workspace,
    WorkspaceError,
    WorkState,
)

DispatchGraph = CompiledStateGraph[
    DispatchState, DispatchRun, DispatchInput, DispatchResult
]
CANCELLATION = "Foreman cancelled this run, so it closed this pull request. The branch stays in place."
TOO_LATE = "The human's stop came after GitHub merged the pull request, too late to cancel the run."
# A wake restarts merge at arm and passes back to the step its saved wait is in, which reads GitHub again.
RESUMES = {
    "merge.arm": ("merge.arm", "merge.observe"),
    "merge.observe": ("merge.observe",),
}
SPEC_ENTRIES = {"supplied_slice": "validate", "plan": "draft"}
STAGE_ENTRIES = {
    "triage": "admit",
    "research": "answer",
    "implement": "prepare",
    "verify": "drive",
    "review": "inspect",
    "merge": "arm",
}


# The merge commit of the saved Foreman run that recorded the repository's issue as its revert, or None (triage.admit, TR8).
Reverts = Callable[[str, int], str | None]


def no_reverts(repo: str, issue: int) -> str | None:
    """A run outside the host's run store sees no recorded revert."""
    return None


def no_production_confirmation(
    repo: str, parent: int, child: int | None
) -> bool | None:
    return None


def resumed(step: str, steps: Sequence[str]) -> bool:
    """Whether a restart passes back through the step to the saved step it resumes, which the run's steps end with."""
    return bool(steps) and steps[-1] in RESUMES.get(step, ())


class StageInput(DeliveryFields, total=False):
    """The state carried into a stage."""

    review: ReviewState
    plan: PlanState
    checks: ChecksState
    run: RunState
    stop: str


@dataclass(frozen=True)
class StepResume:
    name: str
    steps: tuple[str, ...]
    attempts: int
    dispatch: DispatchResume


@dataclass(frozen=True)
class StageRun:
    """The live adapters and delivery callbacks that the stage steps share."""

    workspace: Workspace
    forge: Forge
    check_log: CheckLog | None
    max_rounds: int
    dispatch: Callable[[DispatchStage, DeliveryState, str], DispatchRun]
    apply: Callable[[DispatchStage, DeliveryState, DispatchResult], DeliveryUpdate]
    rewrite: Rewrite = no_rewrite
    start: StartSettings | None = (
        None  # The run context's login and caps (LiveRun.start).
    )
    greens: GreenChecks | None = None  # The host's green full checks (LiveRun.greens).
    reverts: Reverts = (
        no_reverts  # The reverts the host's saved runs recorded (LiveRun.reverts).
    )
    production_confirmation: ProductionConfirmation = no_production_confirmation
    resumed_step: StepResume | None = None
    merged_pr: int | None = None
    for_lane: Callable[[str, str], "StageRun"] | None = None
    lane_checks: dict[LaneCheckKey, TestReport] = field(
        default_factory=dict[LaneCheckKey, TestReport]
    )

    def failed_checks(self, checks: ChecksState) -> int:
        return checks.verify_failures - (
            self.start.failed_checks_at_start if self.start else 0
        )

    def compile(
        self,
        stage: str,
        graph: StateGraph[DeliveryState, None, StageInput, DeliveryState],
        declarations: Mapping[str, object],
    ) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
        entries = SPEC_ENTRIES if stage == "spec" else {"entry": STAGE_ENTRIES[stage]}
        name, steps = (
            (self.resumed_step.name, self.resumed_step.steps)
            if self.resumed_step
            else ("", ())
        )
        saved_stage, _, step = name.partition(".")

        def entry(state: DeliveryState) -> str:
            return state["plan"].triage if stage == "spec" else "entry"

        if saved_stage == stage:
            # A later visit to this stage uses its ordinary entry.
            graph.add_conditional_edges(
                START,
                lambda state: (
                    "resume" if tuple(state.get("steps", [])) == steps else entry(state)
                ),
                {**entries, "resume": step},
            )
        elif stage == "spec":
            graph.add_conditional_edges(START, entry, entries)
        else:
            graph.add_edge(START, entries["entry"])
        return graph.compile().with_config(
            {"metadata": {"contract_id": stage, "stage_declarations": declarations}}
        )

    def reconcile_attempt(self, state: DeliveryState) -> DeliveryUpdate:
        work, workspace = state.get("work", WorkState()), self.workspace
        if (
            (saved := self.resumed_step)
            and saved.steps == tuple(state.get("steps", []))
            and saved.dispatch.get("reservation")
        ):
            return {}  # Dispatch owns the saved call and checks its checkout before using it.
        # A rejected reconciliation or cut-off call leaves the edits for Edit and Dispatch to reconcile.
        if (work.built and work.candidate is None) or cut_off(
            state.get("attempts", []), "implement"
        ):
            return {}
        try:
            tree = workspace.inspect()
            descends = tree.head == work.attempt_head or workspace.contains_commit(
                tree.head, work.attempt_head
            )
            if (
                tree.branch == work.branch
                and descends
                and (
                    tree.clean
                    or self.dispatch("implement", state, work.owned).fingerprint()
                    == work.owned
                )
            ):
                return {}
        except (WorkspaceError, ForgeError) as exc:
            code = (
                Halt.dirty_worktree
                if isinstance(exc, UnrecognizedCheckout)
                else Halt.git_failed
            )
            return stopped(code, str(exc))
        return stopped(
            Halt.dirty_worktree,
            f"The checkout differs from the saved attempt on {work.branch}. It is preserved.",
        )

    def bind(
        self,
        step: Callable[[DeliveryState, "StageRun"], DeliveryUpdate],
        *,
        reconcile: Callable[[DeliveryState], DeliveryUpdate] | None = None,
    ) -> Callable[[DeliveryState], DeliveryUpdate]:
        """The step as a graph node. The node keeps the step's identity, so introspection names the step as its owner.

        The node records the drawn step it starts and rewrites the run report then. A step that reads the human's stop
        rewrites it after that read instead, so nothing is written before the read (rules.reporting). A restart that passes
        back through the node to a saved step it resumes starts no step: the saved step is still the step under way, so the
        node records nothing and writes nothing (ME14)."""
        name = f"{step.__module__.rpartition('.')[2]}.{step.__name__}"
        reads_stop = human_stop.__name__ in step.__code__.co_names

        @wraps(step)
        def node(state: DeliveryState) -> DeliveryUpdate:
            steps = state.get("steps", [])
            if resumed(name, steps):
                return step(state, replace(self, rewrite=no_rewrite))
            if (
                reconcile is not None
                and self.resumed_step
                and (self.resumed_step.name, self.resumed_step.steps)
                == (name, tuple(steps))
                and (halt := reconcile(state))
            ):
                return halt
            state = {**state, "steps": [*steps, name]}
            if not reads_stop:
                self.rewrite(state, None)
            return {**step(state, self), "steps": state["steps"]}

        return node

    def call(
        self,
        graph: DispatchGraph,
        name: DispatchStage,
        state: DeliveryState,
        owned: str = "",
    ) -> DispatchResult:
        """One dispatch for the step. Its calls' records are saved when it returns, so the run report is rewritten then."""
        attempts = state.get("attempts", [])
        inputs: DispatchInput = {"caller": state, "stage": name}
        # The resumed step can dispatch again after this call, with a longer ledger.
        if (
            (saved := self.resumed_step)
            and tuple(state.get("steps", [])) == (*saved.steps, saved.name)
            and len(attempts) == saved.attempts
        ):
            inputs = {**inputs, **saved.dispatch}
        result = graph.invoke(inputs, context=self.dispatch(name, state, owned))
        self.rewrite(
            {**state, "attempts": [*attempts, *result.get("attempts", [])]}, None
        )
        return result

    def consult(
        self,
        graph: DispatchGraph,
        name: GateStage,
        state: DeliveryState,
        scope: Callable[[DeliveryState], list[object]],
        *,
        owned: str = "",
        answered: Callable[
            [DeliveryState, str], DeliveryUpdate
        ] = lambda state, answer: {},
    ) -> tuple[DeliveryUpdate, str]:
        """Dispatch a worker until it returns no question. Each question waits at the stage's gate for the human.

        The scope reads the Delivery state the worker's answer left and binds the question to its subject, so the question
        posts its reply marker and only the human's reply to that question resumes the step (rules.gates.checkpoint).
        Returns the applied update and the fingerprint of the edits the worker owns."""
        update: DeliveryUpdate = {}
        attempts: list[AttemptRecord] = []
        current: DeliveryState = state
        while True:
            # A resumed step replays its earlier calls from their checkpoints.
            result = self.call(graph, name, current, owned)
            applied = self.apply(name, current, result)
            attempts += applied.pop("attempts", [])
            update.update(applied)
            owned = result.get("fingerprint", owned)
            if halt := update.get("halt"):
                # The stage ends with the named halt.
                return {**update, "stop": halt, "attempts": attempts}, owned
            question = update.get("human_question")
            if not question:
                return {**update, "attempts": attempts}, owned
            current = {**current, **update}
            plan = current["plan"]
            revision = spec_digest([name, *scope(current), question])
            reply: GateReply = interrupt(
                HumanPrompt(
                    stage=name,
                    question=question,
                    revision=revision,
                    attempts=attempts,
                    models_used=update.get("models_used", {}),
                ).model_dump()
            )
            answer = reply["answer"]
            if answer == "cancel":
                return {
                    **update,
                    "human_question": "",
                    "attempts": attempts,
                    **cancel(current, self),
                }, owned
            asked: HumanAnswer = {
                "stage": name,
                "question": question,
                "answer": answer,
                "revision": revision,
            }
            if name == "spec_check" and plan.spec_candidate is not None:
                asked["candidate"] = plan.spec_candidate["revision"]
            update.update(
                human_question="",
                human_answers=[
                    *update.get("human_answers", state.get("human_answers", [])),
                    answer,
                ],
                plan=plan.model_copy(update={"human_qa": [*plan.human_qa, asked]}),
            )
            current = {
                **current,
                **update,
                "attempts": [*state.get("attempts", []), *attempts],
            }
            update.update(answered(current, answer))
            current = {**current, **update}


def merge_authorization_revision(
    state: DeliveryState, number: int, head: str, base: str
) -> str:
    review = state["review"]
    receipt = review.review_receipt
    return spec_digest(
        [
            "large plan merge",
            review.review_run_id,
            state["run"].repo.lower(),
            number,
            head,
            base,
            receipt["id"] if receipt else None,
            len(review.review_findings),
        ]
    )


def merge_authorized(state: DeliveryState, number: int, head: str, base: str) -> bool:
    revision = merge_authorization_revision(state, number, head, base)
    return any(
        answer["stage"] == "merge"
        and answer.get("revision") == revision
        and answer["answer"] == f"merge {head}"
        for answer in state["plan"].human_qa
    )


def merge_authorization(
    state: DeliveryState, run: StageRun, observation: Observation, report: ReviewRound
) -> HumanPrompt | MergeWait | str | None:
    pr, repo = observation.pr, observation.repo
    number, head, base = pr.number, pr.head.sha, report.base
    verify = state.get("verify", VerifyState())
    if "lane_build" in state:
        try:
            replay = saved_replay(state, run.workspace, head).report
        except ContainerUnavailable as exc:
            return str(exc)
        if not replay.passed:
            return replay_summary(replay)
    trace = next(
        (row for row in verify.criteria if row["criterion"] == LARGE_PLAN_TRACE), None
    )
    if (
        verify.outcome != "posted"
        or verify.stale
        or verify.tested_head != head
        or not verify.evidence_url
        or trace is None
        or trace["result"] != "passed"
    ):
        return (
            "The reviewed head needs head-bound Verify evidence of unaided completion."
        )
    if not run.forge.approved_for_merge(repo, number, head, base):
        return MergeWait(
            step="arm",
            detail="Waiting for repository approval at the reviewed head and base.",
        )
    if merge_authorized(state, number, head, base):
        return None
    checks = ", ".join(
        f"{check.context}: {check.state}" for check in observation.checks
    )
    notes = "\n".join(
        f"- {finding.summary}" for finding in report.findings if not finding.blocking
    )
    receipt = state["review"].review_receipt
    assert receipt is not None
    review_url = (
        f"https://github.com/{repo}/pull/{number}#pullrequestreview-{receipt['id']}"
    )
    question = (
        f"Authorize this reviewed large-plan head?\n\nPR #{number} at {head}. Review base: {base}.\n"
        f"Review: {review_url}\nRequired checks: {checks}\nUnaided Verify evidence: {verify.evidence_url}\n"
        f"Remaining notes:\n{notes or 'None.'}\n\nReply with `merge {head}` or `cancel`."
    )
    return HumanPrompt(
        stage="merge",
        question=question,
        revision=merge_authorization_revision(state, number, head, base),
    )


def human_stop(
    state: DeliveryState,
    run: StageRun,
    failure: Halt = Halt.git_failed,
    *,
    merging: bool = False,
    comments: list[str] | None = None,
) -> DeliveryUpdate:
    """Each stage's first step reads the issue for the human's stop before any paid call or write (rules.gates.continuation).

    A stop is a comment under the human's identity whose first line is exactly foreman stop. It ends the run as cancel does.
    It counts only when GitHub created it after the issue's latest Ready label event, so re-adding Ready starts clean. The
    event comes from GitHub, since release admits a dependent without a new one, and an edit to an older comment is no stop."""
    target, start = state["run"], run.start
    assert target.issue is not None and start is not None
    issue = target.issue

    def requested() -> bool:
        stopped, read = read_stop(run.forge, start.human_login, target.repo, issue)
        if comments is not None:
            comments.extend(read)
        return stopped

    if not (update := cancel(state, run, failure, requested, merging=merging)):
        run.rewrite(state, None)
    return update


def read_stop(
    forge: Forge, login: str, repo: str, issue: int
) -> tuple[bool, list[str]]:
    records = human_comment_records(forge, login, repo, issue)
    stops = [comment for comment in records if is_stop(comment.body or "")]
    ready = forge.ready_labeled_at(repo, issue) if stops else None
    counted = any(
        ready is None or (comment.created_at is not None and comment.created_at > ready)
        for comment in stops
    )
    return counted, [(comment.body or "").strip() for comment in records]


def cancel(
    state: DeliveryState,
    run: StageRun,
    failure: Halt = Halt.git_failed,
    requested: Callable[[], bool] = lambda: True,
    *,
    merging: bool = False,
) -> DeliveryUpdate:
    """End the run cancelled when requested, or halt when GitHub cannot settle it."""
    update, failed = settle_cancellation(state, run.forge, requested, merging=merging)
    if failed is not None:
        _, exc = failed
        return stopped(failure, f"GitHub could not settle the cancellation ({exc}).")
    return update


def settle_cancellation(
    state: DeliveryState,
    forge: Forge,
    requested: Callable[[], bool],
    *,
    merging: bool,
) -> tuple[DeliveryUpdate, tuple[str, ForgeError] | None]:
    """Read the PR before the issue in merge. If a close races a merge, observed merge wins."""
    repo, branch = state["run"].repo, state.get("work", WorkState()).branch

    def read_pr():
        return forge.pull_request_for(repo, branch)

    failed = "The read of the pull request"
    try:
        pr = read_pr() if merging and branch else None
        failed = "The read of the issue"
        if not requested():
            return {}, None
        if not merging and branch:
            failed = "The read of the pull request"
            pr = read_pr()
        if pr is not None and pr.state == "OPEN":
            failed = "The close of the pull request"
            forge.close_pull_request(repo, pr.number, CANCELLATION)
            pr = read_pr()
    except ForgeError as exc:
        return {}, (failed, exc)
    if not merging:
        return {"stop": "cancelled"}, None
    return (
        {"halt_detail": TOO_LATE}
        if pr is not None and pr.state == "MERGED"
        else {"stop": "cancelled"}
    ), None


def hand_fixes(
    merge: MergeState | None, forge: Forge, repo: str, head: str, moved: str
) -> MergeState:
    """The run's merge record with each commit the PR's branch gained after the head Foreman published that the App did not
    make, recorded once as a hand fix when Foreman reads the moved PR (scorers.escape_input). Raises ForgeError."""
    merge = merge or MergeState()
    known = {escape.key for escape in merge.escapes}
    return merge.model_copy(
        update={
            "escapes": [
                *merge.escapes,
                *(
                    Escape(
                        kind="hand_fix",
                        key=sha,
                        evidence=f"Commit {sha} by {author} on the pull request's branch.",
                    )
                    for sha, author in forge.foreign_commits(repo, head, moved)
                    if sha not in known
                ),
            ]
        }
    )


def follow(state: DeliveryState, before: str, after: str) -> DeliveryUpdate:
    """Foreman moved the checkout without changing the builder's tree, so its saved conversation moves too (D5)."""
    saved = state.get("builder_session")
    return (
        {"builder_session": {**saved, "fingerprint": after}}
        if saved and saved["fingerprint"] == before
        else {}
    )
