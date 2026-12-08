"""Delivery graph state channels and their reducers."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal, NotRequired

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel, NonNegativeInt, PlainValidator
from typing_extensions import TypedDict

from foreman.adapters import Session
from foreman.check_output import TestReport
from foreman.config import ReviewFamily
from foreman.outcomes import Halt
from foreman.proof import MutationRecord
from foreman.readiness import MergeState
from foreman.skill_rules import SkillFailureReason
from foreman.stage_output import (
    AttemptRecord,
    CandidateAssertion,
    DispatchContinuation,
    DispatchPlanRecord,
    DispatchStage,
    Reservation,
    SpecTarget,
)
from foreman.stage_output import (
    PlanState as PlanState,
)
from foreman.stage_output import (
    ReviewState as ReviewState,
)
from foreman.stage_output import (
    VerifyState as VerifyState,
)
from foreman.workspace import BaseMerge, RelatedCheckout
from foreman.workspace import WorkState as WorkState


class RunState(BaseModel, frozen=True, extra="forbid"):
    repo: str = ""
    issue: int | None = None
    request: str = ""
    workspace: str = ""
    base_branch: str = ""
    base_sha: str = ""
    # The commit of Foreman's code that started the run, saved at its first start and never replaced. Empty: that code ran no commit.
    release: str = ""
    model_orders: dict[str, tuple[str, ...]] | None = None
    review_family: ReviewFamily = "prefer_different"

    def target(self) -> SpecTarget:
        """The admitted repository, issue and pinned base that every candidate binds."""
        assert self.issue is not None
        return {"repo": self.repo.lower(), "issue": self.issue, "base": self.base_sha}


class StartSettings(BaseModel, frozen=True, extra="forbid"):
    """The last Ready start's repository settings, consumed event and round baselines.

    Answers and stops count only from this login. Dispatch applies the budget caps to the saved ledger.
    """

    human_login: str
    max_tokens: int
    max_budget_usd: str
    budget_attempt_offset: int = 0
    spec_rejections_at_start: NonNegativeInt = 0
    failed_checks_at_start: NonNegativeInt = 0
    review_round_offset: NonNegativeInt = 0
    ready_event_id: int | None = None


# A failed check, weakened checks and a surviving mutation each return to the builder with their evidence.
FAILED = ("fail", "weakened", "survived")


class SliceProof(BaseModel, frozen=True, extra="forbid"):
    tree: str
    tests: list[CandidateAssertion]
    paths: list[str] = []


class ChecksState(BaseModel, frozen=True, extra="forbid"):
    # Failed checks cannot be recovered after attempt observations are reset.
    verify_failures: int = 0
    check: str = ""
    # The contract's verify skill path and the JUnit XML reports its check writes, read at the pinned base.
    verify_skill: str = ""
    test_report: list[str] = []
    # The base head Foreman last merged and the check report for the candidate's base.
    merged_base: str = ""
    base_tests: TestReport | None = None
    # The acceptance tests the writer reported, and their content digest once Foreman proved them (IM5).
    acceptance_tests: list[str] = []
    accepted_digest: str = ""
    # The contract's mutation command and sample cap, read at the pinned base, and the mutations the builder named equivalent
    # by id, with its reason, while no review finding rejects the claim (item 15).
    mutation: str = ""
    sample_cap: int = 0
    equivalent_mutations: dict[str, str] = {}
    # The latest sample's mutations, each with its result, so the mutation check can be read after the run.
    mutations: list[MutationRecord] = []
    check_exit_code: int | None = None
    verify: Literal["", "pass", "fail", "weakened", "survived"] = ""
    failure_output: str = ""
    checked_tree: str = ""
    candidate_tests: list[str] = []
    slice_proofs: dict[int, SliceProof] = {}
    verified_head: str = ""

    def candidate_base(self, pinned: str) -> str:
        return self.merged_base or pinned

    def for_attempt(self) -> "ChecksState":
        return ChecksState(
            check=self.check,
            verify_skill=self.verify_skill,
            test_report=self.test_report,
            merged_base=self.merged_base,
            base_tests=self.base_tests,
            acceptance_tests=self.acceptance_tests,
            accepted_digest=self.accepted_digest,
            slice_proofs=self.slice_proofs,
            verify_failures=self.verify_failures,
            mutation=self.mutation,
            sample_cap=self.sample_cap,
            equivalent_mutations=self.equivalent_mutations,
            verify=self.verify if self.verify in FAILED else "",
            check_exit_code=self.check_exit_code if self.verify in FAILED else None,
            failure_output=self.failure_output if self.verify in FAILED else "",
        )


SCHEMA_VERSION = 54


def checkpoint_serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(
        allowed_msgpack_modules=[
            Halt,
            MergeState,
            WorkState,
            BaseMerge,
            RelatedCheckout,
            RunState,
            StartSettings,
            ChecksState,
            PlanState,
            ReviewState,
            VerifyState,
            LaneBuild,
        ]
    )


class CheckpointVersionError(ValueError):
    """The issue's saved run was written under another delivery state schema, which this release cannot read."""

    def __init__(self, version: object, thread: str):
        self.thread = thread
        found = "missing" if version is None else repr(version)
        release = (
            "an older"
            if version is None or (type(version) is int and version < SCHEMA_VERSION)
            else "another"
        )
        super().__init__(
            f"The run saved for {thread} was written by {release} Foreman release (schema_version {found}; "
            f"this release reads {SCHEMA_VERSION}). This release cannot read, wake or resume it, and it started nothing. "
            "To continue that run, use the release that saved it. "
            "This release cannot start a new run for this issue while that record is in its store. "
            "The record is left untouched, never deleted or migrated."
        )


def readable(values: Mapping[str, object]) -> bool:
    """Whether this release can read a saved record, by its schema_version alone."""
    version = values.get("schema_version")
    return type(version) is int and version == SCHEMA_VERSION


def require_schema_version(values: Mapping[str, object], thread: str) -> None:
    if not readable(values):
        raise CheckpointVersionError(values.get("schema_version"), thread)


def state_home() -> Path:
    """The host's XDG state home. Foreman keeps its runs, checkouts and checkpoint store in its foreman directory there."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def checkpoint_store() -> Path:
    """The store every run on this host saves in by default, the receiver's runs included."""
    return state_home() / "foreman" / "checkpoints.sqlite3"


def extend_attempts(
    current: list[AttemptRecord], update: list[AttemptRecord]
) -> list[AttemptRecord]:
    """Append attempts. A nested stage returns the attempts it was given, then its own."""
    if current and update[: len(current)] == current:
        update = update[len(current) :]
    return current + update


class BuilderSession(TypedDict):
    """The builder's one conversation for the PR (D5): the session its latest accepted answer returned, and that checkout."""

    model: str
    session: Session
    fingerprint: str


LaneStep = Literal["prepare", "edit", "mutate", "commit", "publish"]


class LaneNext(BaseModel, frozen=True, extra="forbid"):
    slice: int = 0
    step: LaneStep = "prepare"


class LaneHalt(BaseModel, frozen=True, extra="forbid"):
    code: Halt
    detail: str
    # The reserving start's affected caps, when Ready must raise them.
    max_tokens: int | None = None
    max_budget_usd: str | None = None


class LaneCursor(BaseModel, frozen=True, extra="forbid"):
    next: LaneNext = LaneNext()
    work: WorkState = WorkState()
    checks: ChecksState = ChecksState()
    model: str | None = None
    builder_session: BuilderSession | None = None
    dispatch: DispatchContinuation = {}
    question: str = ""
    halt: LaneHalt | None = None


class LaneCall(BaseModel, frozen=True, extra="forbid"):
    stage: DispatchStage
    reservation: Reservation
    dispatch: DispatchContinuation
    start: StartSettings


class LaneTurn(BaseModel, frozen=True, extra="forbid"):
    lane: str
    step: LaneStep
    call: LaneCall | None = None


class TraceTurn(BaseModel, frozen=True, extra="forbid"):
    kind: Literal["trace"] = "trace"
    call: LaneCall

    @property
    def lane(self) -> str:
        return ""


class TraceCursor(BaseModel, frozen=True, extra="forbid"):
    dispatch: DispatchContinuation = {}
    question: str = ""
    halt: LaneHalt | None = None
    writer_receipt: str = ""
    checker_receipt: str = ""
    digest: str = ""


class LaneBuild(BaseModel, frozen=True, extra="forbid"):
    cursors: dict[str, LaneCursor] = {}
    wave: list[LaneTurn | TraceTurn] = []
    trace: TraceCursor | None = None


class ScoreRecord(TypedDict):
    """One scorer's grade of the run's recorded work (target.yaml scorers): its label, None when no qualified model was
    available, the reason, the model, the dollars its calls reported outside the run's budget, and the escapes it saw."""

    scorer: Literal["task_compliance", "review_quality"]
    label: str | None
    reason: str
    model: str
    spend_usd: str | None
    escapes: int


class DeliveryFields(TypedDict, total=False):
    schema_version: int
    dispatch_plan: DispatchPlanRecord
    pstack_pin: dict[str, str]
    matt_skills_pin: dict[str, str]
    # The related repositories admission pinned. Every worker reads their checkouts; only the instructions' pins differ by procedure.
    related: list[RelatedCheckout]
    skill_reason: SkillFailureReason
    attempts: Annotated[list[AttemptRecord], extend_attempts]
    # The drawn steps the run has started, as stage.step in order. The run report names them and the last one.
    steps: list[str]
    research: str
    work: WorkState
    lane_build: LaneBuild
    implementation: str
    merge: MergeState
    human_question: str
    human_answers: list[str]
    models_used: dict[str, str]
    implement_models: list[str]
    builder_session: BuilderSession | None
    verify: VerifyState
    # Issues the run returns to admission as OWNER/NAME#N: open dependents after its merge, or the children it filed.
    released: list[str]
    scores: list[ScoreRecord]
    halt: Annotated[str, PlainValidator(lambda code: Halt(code).value)] | None
    halt_detail: str


class DeliveryUpdate(DeliveryFields, total=False):
    review: ReviewState
    plan: PlanState
    checks: ChecksState
    run: RunState
    stop: str


class DeliveryState(DeliveryFields):
    """What a stage and its steps hold. The run's start is not among it: steps read the login and caps from the run context."""

    review: ReviewState
    plan: PlanState
    checks: ChecksState
    run: RunState
    stop: NotRequired[str]


class CutOffCall(TypedDict):
    """The report facts of the call a stop cut off after it was sent, from its saved reservation. Only the report reads them."""

    stage: str
    model: str
    methods: list[str]


def latest(current: StartSettings, update: StartSettings) -> StartSettings:
    """Each start supersedes the one before, however many reach one saved record."""
    return update


class DeliveryGraphState(DeliveryState):
    """The delivery graph's state. Its start is the one owner of the run's login and caps."""

    start: Annotated[StartSettings, latest]
    cut_off: NotRequired[CutOffCall]


class DeliveryGraphUpdate(DeliveryUpdate, total=False):
    start: StartSettings
    cut_off: CutOffCall


class DeliveryResult(DeliveryFields):
    review: ReviewState
    plan: PlanState
    checks: ChecksState
    run: RunState
    # A refused new run keeps nothing, so its result has no start.
    start: NotRequired[StartSettings]
    cut_off: NotRequired[CutOffCall]
    stop: str


def pull_request_number(state: DeliveryState) -> int | None:
    """The number of the pull request the run's review dispatched on, which is not the issue's number."""
    target = (state.get("dispatch_plan") or {}).get("target")
    return target["number"] if target else None
