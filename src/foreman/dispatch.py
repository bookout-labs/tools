"""Durably reserve and reconcile paid worker invocations."""

import operator
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cached_property
from typing import Annotated, Protocol, TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from foreman import budget as budget_policy
from foreman import stage_output
from foreman import workspace as worktrees
from foreman._raw import is_dict, is_list
from foreman.adapters import Outcome, Session
from foreman.config import ModelDependencyMissing, ModelSpec
from foreman.contracts import InvalidOutput as InvalidOutput
from foreman.dispatch_outcome import settle
from foreman.finding import findings_to_weigh, weighing_prompt
from foreman.github import ForgeError, ReviewMoved
from foreman.outcomes import Halt
from foreman.redaction import redact
from foreman.skill_rules import SkillMissing
from foreman.stage_output import Attempt
from foreman.stages import STAGES
from foreman.state import BuilderSession, DeliveryState, StartSettings
from foreman.usd import BudgetUsd, usd_text
from foreman.worker import AttemptJournal, WorkerResult


class Handler(Protocol):
    def __call__(
        self,
        node: str,
        model: ModelSpec | None,
        state: Mapping[str, object],
        instruction: str,
        /,
    ) -> Outcome: ...


class DispatchInput(stage_output.DispatchResume):
    caller: DeliveryState
    stage: str


class DispatchResult(stage_output.DispatchContinuation, total=False):
    attempts: Annotated[list[stage_output.AttemptRecord], operator.add]
    output: dict[str, object]
    halt: Halt
    detail: str
    # The native session of an accepted builder answer, kept for the PR, or None to end it (D5).
    session: Session | None


class DispatchState(DispatchInput, DispatchResult):
    pass


class DispatchUpdate(DispatchResult, total=False):
    reservation: stage_output.Reservation | None


class DispatchFailure(TypedDict):
    halt: Halt
    detail: str


@dataclass(frozen=True)
class DispatchQuote:
    plan: stage_output.DispatchPlanRecord
    index: int
    fingerprint: str


@dataclass(frozen=True)
class DispatchRun:
    handler: Handler
    workspace: worktrees.Workspace
    journal: AttemptJournal | None
    commit: str
    edits: bool
    prepare: Callable[[], stage_output.DispatchPlanRecord]
    validate: Callable[
        [stage_output.DispatchPlanRecord, str, dict[str, object]], None
    ]  # The stage's schema and own checks of an answer.
    start: StartSettings  # The login and caps of the run's start, for every call, in-flight or new.
    owned: str = ""
    with_skills: (
        Callable[
            [stage_output.DispatchPlanRecord, BuilderSession | None],
            stage_output.DispatchPlanRecord,
        ]
        | None
    ) = None

    @cached_property
    def plan(self) -> stage_output.DispatchPlanRecord:
        return self.prepare()

    @cached_property
    def worker_plan(self) -> stage_output.DispatchPlanRecord:
        if self.with_skills is None:
            return self.plan
        return self.with_skills(self.plan, None)

    def fingerprint(self, tree: worktrees.WorktreeState | None = None) -> str:
        if not self.edits:
            return ""
        tree = tree or self.workspace.inspect()
        return stage_output.spec_digest(
            [tree.branch, tree.head, self.workspace.fingerprint()]
        )

    @staticmethod
    def clean(outcome: Outcome) -> Outcome:
        def scrub(value: object) -> object:
            if isinstance(value, str):
                return redact(value, credentials_only=True)
            if is_dict(value):
                return {key: scrub(item) for key, item in value.items()}
            if is_list(value):
                return [scrub(item) for item in value]
            return value

        return replace(
            outcome,
            output={key: scrub(value) for key, value in outcome.output.items()},
            detail=str(scrub(outcome.detail)),
        )

    def resume(
        self,
        state: DispatchState,
        reservation: stage_output.Reservation,
        model: ModelSpec,
    ) -> stage_output.DispatchPlanRecord:
        """Resume a follow-up or the builder's conversation on its saved checkout (D5)."""
        if (turn := state.get("followup")) and turn["session"]:
            answer = turn["answer"]
            plan: stage_output.DispatchPlanRecord = {
                **self.worker_plan,
                "resume": turn["session"],
            }
            return (
                {**plan, "repair": answer}
                if isinstance(answer, str)
                else {
                    **plan,
                    "weigh": weighing_prompt(findings_to_weigh(state["stage"], answer)),
                }
            )
        if (
            self.edits
            and turn is None
            and all(
                attempt["outcome"] != "interrupted"
                for attempt in state.get("attempts", [])
            )
            and (saved := state["caller"].get("builder_session"))
            and (saved["model"], saved["fingerprint"])
            == (model.name, reservation["fingerprint"])
        ):
            plan = self.plan
            if self.with_skills is not None:
                plan = self.with_skills(plan, saved)
            return {**plan, "resume": saved["session"]}
        return self.worker_plan.copy()

    def prepare_launch(
        self,
        state: DispatchState,
        reservation: stage_output.Reservation,
        model: ModelSpec,
    ) -> Callable[[], WorkerResult] | DispatchFailure:
        """Check a reservation before send and return the worker call without journal access."""
        stage, plan = state["stage"], state.get("plan")
        assert plan is not None
        try:
            if (
                (saved := plan["target"])
                and (current := self.plan["target"])
                and (saved["number"], saved["headRefOid"], saved["baseRefOid"])
                != (current["number"], current["headRefOid"], current["baseRefOid"])
            ):
                raise ReviewMoved()
            allowance = reservation["dollar_allowance"]
            worker_plan: stage_output.DispatchPlanRecord = {
                **self.resume(state, reservation, model),
                "budget_usd": allowance if allowance != "0" else None,
            }
            worker_state, _ = STAGES[stage].project(
                {**state["caller"], "dispatch_plan": worker_plan}, self.workspace
            )
            if reservation["fingerprint"] != self.fingerprint():
                return {
                    "halt": Halt.dirty_worktree,
                    "detail": worktrees.dirty_report(
                        self.workspace.root,
                        "The checkout differs from the tree saved on the reservation of a call never sent. Restore it to that tree, then add Ready.",
                        (),
                    ),
                }
        except InvalidOutput as exc:
            return {"halt": Halt.invalid_output, "detail": str(exc)}
        except ReviewMoved:
            raise
        except (SkillMissing, ForgeError, worktrees.WorkspaceError) as exc:
            return {
                "halt": Halt.skill_missing
                if isinstance(exc, SkillMissing)
                else Halt.dirty_worktree
                if isinstance(exc, worktrees.UnrecognizedCheckout)
                else Halt.git_failed,
                "detail": str(exc),
            }

        def invoke() -> WorkerResult:
            outcome = self.clean(
                self.handler(
                    stage,
                    model,
                    worker_state,
                    worker_plan.get("weigh") or worker_plan["instruction"],
                )
            )
            try:
                fingerprint: str | None = self.fingerprint()
            except worktrees.WorkspaceError:
                fingerprint = None
            return WorkerResult(outcome, fingerprint)

        return invoke

    def launch(
        self,
        state: DispatchState,
        reservation: stage_output.Reservation,
        model: ModelSpec,
    ) -> WorkerResult | DispatchFailure:
        invoke = self.prepare_launch(state, reservation, model)
        if not callable(invoke):
            return invoke
        if self.journal is not None:
            self.journal.send(reservation["id"])
        result = invoke()
        if self.journal is not None:
            self.journal.finish(reservation["id"], result)
        return result

    def charge(
        self,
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
            commit=self.commit,
            methods=plan["methods"],
            outcome=outcome.kind if outcome else "interrupted",
            prompt_bytes=outcome.prompt_bytes if outcome else None,
            native_usage=outcome.native_usage if outcome else None,
            usage=stage_output.AttemptUsage(
                input=usage.input_tokens,
                output=usage.output_tokens,
                cache_read=usage.cache_read_input_tokens,
                cache_creation=usage.cache_creation_input_tokens,
                cost_usd=usage.total_cost_usd,
            )
            if usage is not None
            else None,
        ).record()
        record["attempt_id"] = reservation["id"]
        if outcome and outcome.kind in {"quota", "cli_missing"}:
            record["detail"] = f"{model.name}: {outcome.kind}. {outcome.detail}".strip()
        if record["outcome"] == "cli_missing":
            return record
        if budget_policy.work_tokens([record]) is None:
            record["work_charge"] = max(
                usage.input_tokens + usage.output_tokens if usage else 0,
                reservation["work_allowance"],
            )
        if model.family == "claude" and (usage is None or usage.total_cost_usd is None):
            record["dollar_charge"] = reservation["dollar_allowance"]
        if outcome is None:
            caps = (
                "FOREMAN_MAX_TOKENS and FOREMAN_MAX_BUDGET_USD are"
                if "dollar_charge" in record
                else "FOREMAN_MAX_TOKENS is"
            )
            record["detail"] = (
                f"usage_unknown: {state['stage']} {model.name} was interrupted, so its spend is unknown and it was charged "
                f"in full, the allowance saved on its reservation. Ready makes the call again once {caps} raised."
            )
        elif "work_charge" in record or "dollar_charge" in record:
            record["detail"] = (
                f"usage_unknown: {state['stage']} {model.name} did not report usage; charged the remaining allowance."
            )
        return record

    def quote(self, state: DispatchState) -> DispatchQuote | DispatchFailure | None:
        caller, stage = state["caller"], state["stage"]
        attempts = caller.get("attempts", []) + state.get("attempts", [])
        index = state.get("index", 0)
        try:
            plan = state.get("plan") or self.plan
            if index >= len(plan["models"]):
                return (
                    None
                    if plan["models"]
                    else {
                        "halt": Halt.model_dependency_missing,
                        "detail": f"No model is configured for {stage}. Fix models.toml.",
                    }
                )
            _ = self.plan  # Validate today's plan before preparing its methods.
            fingerprint = self.fingerprint()
            # A checkout this dispatch or the attempt already owns continues as it is, worker commits included.
            if self.edits and fingerprint not in (
                saved := {state.get("fingerprint"), self.owned} - {None, ""}
            ):
                worktree = self.workspace.inspect()
                if detail := caller.get("work", worktrees.WorkState()).misplaced(
                    self.workspace.root, worktree
                ):
                    return {"halt": Halt.dirty_worktree, "detail": detail}
                if not worktree.clean and not budget_policy.cut_off(attempts, stage):
                    detail = (
                        "The worktree edits differ from the saved attempt."
                        if saved
                        else "Unowned edits exist before this attempt."
                    )
                    return {"halt": Halt.dirty_worktree, "detail": detail}
        except ModelDependencyMissing as exc:
            return {"halt": Halt.model_dependency_missing, "detail": str(exc)}
        except InvalidOutput as exc:
            return {"halt": Halt.invalid_output, "detail": str(exc)}
        except ReviewMoved:
            raise
        except (ForgeError, worktrees.WorkspaceError) as exc:
            return {
                "halt": Halt.dirty_worktree
                if isinstance(exc, worktrees.UnrecognizedCheckout)
                else Halt.git_failed,
                "detail": str(exc),
            }
        return DispatchQuote(plan, index, fingerprint)

    def skill_quote(self, quote: DispatchQuote) -> DispatchQuote | DispatchFailure:
        try:
            return replace(
                quote,
                plan={
                    **self.worker_plan,
                    "models": quote.plan["models"],
                    "target": quote.plan["target"],
                    "scope": quote.plan["scope"],
                },
            )
        except (SkillMissing, worktrees.WorkspaceError) as exc:
            return {
                "halt": Halt.skill_missing
                if isinstance(exc, SkillMissing)
                else Halt.git_failed,
                "detail": str(exc),
            }

    def reserve_share(
        self,
        state: DispatchState,
        plan: stage_output.DispatchPlanRecord,
        index: int,
        fingerprint: str,
        tokens: int,
        budget: str,
    ) -> stage_output.Reservation:
        caller, model = state["caller"], plan["models"][index]
        limits = caller["run"]
        identity = stage_output.spec_digest(
            [
                uuid4().hex,
                limits.repo.lower(),
                limits.issue,
                state["stage"],
                limits.base_sha,
                caller["plan"].spec_candidate,
                plan["target"],
                str(self.workspace.root.resolve()),
                model,
                tokens,
                budget,
                fingerprint,
            ]
        )
        if self.journal is not None:
            self.journal.reserve(identity)
        return stage_output.Reservation(
            id=identity,
            model=model,
            work_allowance=tokens,
            dollar_allowance=budget,
            fingerprint=fingerprint,
        )


def reserve(state: DispatchState, runtime: Runtime[DispatchRun]) -> DispatchUpdate:
    run, caps = runtime.context, runtime.context.start
    if state.get("reservation") is not None:
        return {}  # This call already has its saved allowance.
    charged = (state["caller"].get("attempts", []) + state.get("attempts", []))[
        caps.budget_attempt_offset :
    ]
    if detail := budget_policy.budget_stop(
        caps.max_tokens, caps.max_budget_usd, charged
    ):
        return {"halt": Halt.budget_exceeded, "detail": detail}
    prepared = run.quote(state)
    if prepared is None:
        return {"reservation": None}
    prepared = (
        run.skill_quote(prepared) if isinstance(prepared, DispatchQuote) else prepared
    )
    if not isinstance(prepared, DispatchQuote):
        return {**prepared}
    plan, index = prepared.plan, prepared.index
    assert (work := budget_policy.work_tokens(charged)) is not None
    dollars = budget_policy.dollar_admission(
        BudgetUsd(Decimal(caps.max_budget_usd)), charged
    )
    assert isinstance(dollars, budget_policy.Remaining)
    reservation = run.reserve_share(
        state,
        plan,
        index,
        prepared.fingerprint,
        caps.max_tokens - work,
        usd_text(BudgetUsd(dollars.usd)),
    )
    return {"reservation": reservation, "index": index, "plan": plan}


def reconcile(state: DispatchState, runtime: Runtime[DispatchRun]) -> DispatchUpdate:
    run, stage = runtime.context, state["stage"]
    if (reservation := state.get("reservation")) is None:
        tried = "; ".join(
            a.get("detail") or ""
            for a in state.get("attempts", [])
            if a["outcome"] in {"quota", "cli_missing"}
        )
        return {
            "halt": Halt.worker_unavailable,
            "detail": f"No qualified worker available for {stage}. {tried}".strip(),
        }
    evidence = run.journal.read(reservation["id"]) if run.journal is not None else True
    if evidence is True:
        evidence = run.launch(state, reservation, ModelSpec.parse(reservation["model"]))
        if not isinstance(evidence, WorkerResult):
            return (
                {**evidence}
                if evidence["halt"] == Halt.skill_missing
                else {**evidence, "reservation": None}
            )
    return settle(
        state,
        run,
        reservation,
        evidence if isinstance(evidence, WorkerResult) else None,
    )


def compile_dispatch() -> CompiledStateGraph[
    DispatchState, DispatchRun, DispatchInput, DispatchResult
]:
    def after_reconcile(state: DispatchState) -> str:
        continuation = (turn := state.get("followup")) and turn["session"]
        return (
            "halted"
            if "halt" in state
            else "accepted"
            if "output" in state
            else "followup_turn"
            if continuation
            else "eligible_fallback"
        )

    return (
        StateGraph(
            DispatchState,
            input_schema=DispatchInput,
            output_schema=DispatchResult,
            context_schema=DispatchRun,
        )
        .add_node("reserve", reserve)
        .add_node("reconcile", reconcile)
        .add_edge(START, "reserve")
        .add_conditional_edges(
            "reserve",
            lambda state: "halted" if "halt" in state else "admitted",
            {"admitted": "reconcile", "halted": END},
        )
        .add_conditional_edges(
            "reconcile",
            after_reconcile,
            {
                "eligible_fallback": "reserve",
                "followup_turn": "reserve",
                "accepted": END,
                "halted": END,
            },
        )
        .compile()
        .with_config(
            {
                "metadata": {
                    "contract_id": "dispatch",
                    "stage_declarations": DECLARATIONS,
                }
            }
        )
    )


DECLARATIONS = {
    "halts": [
        Halt.budget_exceeded,
        Halt.worker_unavailable,
        Halt.invalid_output,
        Halt.git_failed,
        Halt.model_dependency_missing,
        Halt.dirty_worktree,
        Halt.skill_missing,
    ],
    "retries": {
        "provider_fallback": "eligible configured model order and remaining allowance",
        "quota_resume": "Ready added again once a qualified model is available, and remaining allowance",
        "invalid_answer": "one repair turn in the same session with the exact validation error",
        "budget_resume": "Ready after a qualifying large-plan reservation halt, or after the operator raises the blocking caps",
    },
}
DISPATCH = compile_dispatch()
