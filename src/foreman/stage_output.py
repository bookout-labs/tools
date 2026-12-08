"""Worker output contracts shared by the CLI prompts and delivery graph."""

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, ClassVar, Generic, Literal, NotRequired, Self, TypeVar

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PositiveInt,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
    with_config,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import ErrorDetails
from typing_extensions import TypedDict, override

from foreman.adapters import NativeUsage, OutcomeKind, Session, Usage
from foreman.config import ModelSpec
from foreman.contract import WORKFLOWS_PATH, under_directory
from foreman.contracts import Contract as Contract
from foreman.contracts import InvalidOutput
from foreman.contracts import Text as Text
from foreman.finding import GLOSSARY_NAMING, PR_EXPLANATION, Weight, blocks
from foreman.github import PullRequest, PullRequestRecord, ReviewReceipt
from foreman.review_context import ReviewContext
from foreman.usd import CostUsd
from foreman.workspace import ReviewScopeRecord, repository_parts

TrimmedText = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"\S")]
Output = TypeVar("Output", bound=BaseModel)
WorkKind = Literal["feature", "bug_fix", "refactoring", "perf_issue"]
# A slice's kind: a feature, or a change to a protected file of the target contract (item 20).
SliceKind = Literal["feature", "protected"]
# A stored slice's kind. Only merge.revert files a revert, so the spec worker's schema never emits one.
StoredKind = Literal["feature", "protected", "revert"]
FindingKind = Literal["correctness", "security", "scope", "other"]
ReviewFindingKind = Literal[FindingKind, "check_evidence"]
# Review's three fixed questions, each answered in its own fresh session (item 17).
ReviewPass = Literal["a", "b", "c"]


@with_config(ConfigDict(extra="forbid"))
class SpecAuthorRecord(TypedDict):
    stage: Literal["triage", "spec"]
    model: str
    family: str


@with_config(ConfigDict(extra="forbid"))
class SliceProvenanceRecord(TypedDict):
    author: SpecAuthorRecord
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


@with_config(ConfigDict(extra="forbid"))
class TestProofRecord(TypedDict):
    kind: Literal["test"]


@with_config(ConfigDict(extra="forbid"))
class ContractProofRecord(TypedDict):
    kind: Literal["contract"]
    repository: str
    assumption: str


@with_config(ConfigDict(extra="forbid"))
class DriveProofRecord(TypedDict):
    kind: Literal["drive"]
    not_drivable: str | None


@with_config(ConfigDict(extra="forbid"))
class CriterionRecord(TypedDict):
    text: str
    proof: Annotated[
        TestProofRecord | ContractProofRecord | DriveProofRecord,
        Field(discriminator="kind"),
    ]


@with_config(ConfigDict(extra="forbid"))
class AssumptionCitationRecord(TypedDict):
    repository: str
    path: str


@with_config(ConfigDict(extra="forbid"))
class AssumptionRecord(TypedDict):
    fact: str
    citation: AssumptionCitationRecord | None


@with_config(ConfigDict(extra="forbid"))
class RemovedTestRecord(TypedDict):
    test: str
    reason: str


@with_config(ConfigDict(extra="forbid"))
class SettledRulingRecord(TypedDict):
    id: str
    text: str


@with_config(ConfigDict(extra="forbid"))
class SliceRecord(TypedDict):
    title: str
    kind: StoredKind
    stateful: bool
    criteria: list[CriterionRecord]
    non_goals: list[str]
    removed_tests: list[RemovedTestRecord]
    files: list[str]
    depends_on: NotRequired[list[str]]
    blocker_numbers: NotRequired[list[int]]
    provenance: NotRequired[SliceProvenanceRecord]
    repository: NotRequired[str | None]
    merge_commit_sha: NotRequired[str]
    assumptions: NotRequired[list[AssumptionRecord]]
    settled_rulings: NotRequired[list[SettledRulingRecord]]


@with_config(ConfigDict(extra="forbid", strict=True))
class CitationRecord(TypedDict):
    side: Literal["head", "base"]
    path: TrimmedText
    line: PositiveInt | None


@with_config(ConfigDict(extra="forbid", strict=True))
class DemonstrationFileRecord(TypedDict):
    path: TrimmedText
    content: str


@with_config(ConfigDict(extra="forbid"))
class DemonstrationRecord(TypedDict):
    command: TrimmedText
    file: DemonstrationFileRecord | None


@with_config(ConfigDict(extra="forbid"))
class FindingRecord(TypedDict):
    id: str
    kind: ReviewFindingKind
    location: CitationRecord
    demonstration: DemonstrationRecord | None
    cites: CitationRecord | None
    demonstration_exit: NotRequired[int | None]
    ruling_id: str | None
    impact: str
    evidence: str
    weight: Weight
    summary: str
    review_pass: NotRequired[ReviewPass]


def names_mutation(finding: FindingRecord, mutation: str) -> bool:
    """Whether a review finding names an equivalent mutation by its id, which rejects the builder's claim (IM12)."""
    return (
        re.search(
            rf"(?<![\w.:-]){re.escape(mutation)}(?![\w.:-])",
            f"{finding['summary']}\n{finding['evidence']}",
        )
        is not None
    )


Record = TypeVar("Record")
# The kinds a slice model takes: a worker's slice is a feature or protected slice, and a stored one may also be a revert.
Kind = TypeVar("Kind", SliceKind, StoredKind)


def scratch_path(value: DemonstrationRecord | None) -> DemonstrationRecord | None:
    """A demonstration's test file lands at its path under the demonstration directory, so the path stays inside it."""
    if (
        value is not None
        and value["file"] is not None
        and repository_parts(value["file"]["path"]) is None
    ):
        raise ValueError(
            "demonstration.file.path must be a relative path without '.' or '..'"
        )
    return value


class RecordContract(Contract, Generic[Record]):
    optional_record_fields: ClassVar[set[str]] = {
        "depends_on",
        "blocker_numbers",
        "provenance",
        "repository",
        "resume",
        "repair",
        "weigh",
        "attempt_id",
        "work_charge",
        "dollar_charge",
        "review_pass",
        "demonstration_exit",
    }

    @classmethod
    @abstractmethod
    def record_adapter(cls) -> TypeAdapter[Record]:
        raise NotImplementedError

    def record(self) -> Record:
        excluded = {
            key
            for key in self.optional_record_fields
            if key not in self.model_fields_set
        }
        excluded.update(
            key
            for key in ("provenance", "repository")
            if getattr(self, key, None) is None
        )
        return self.record_adapter().validate_python(
            self.model_dump(exclude=excluded), strict=True
        )


@with_config(ConfigDict(extra="forbid"))
class AttemptUsageRecord(TypedDict):
    input: NonNegativeInt
    output: NonNegativeInt
    cache_read: NonNegativeInt | None
    cache_creation: NonNegativeInt | None
    cost_usd: CostUsd | None


SelectionReason = Literal[
    "no_other_family_configured",
    "preceding_candidates_unavailable",
    "preference_disabled",
]


@with_config(ConfigDict(extra="forbid"))
class ReviewSelectionRecord(TypedDict):
    reviewer: str
    contributors: list[str]
    same_family: bool
    reason: SelectionReason | None


class ReviewSelection(RecordContract[ReviewSelectionRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[ReviewSelectionRecord]:
        return TypeAdapter(ReviewSelectionRecord)

    reviewer: str
    contributors: list[str]
    same_family: bool
    reason: SelectionReason | None


@with_config(ConfigDict(extra="forbid"))
class AttemptRecord(TypedDict):
    stage: str
    model: str | None
    commit: str
    methods: list[str]
    outcome: OutcomeKind | Literal["interrupted"]
    usage: AttemptUsageRecord | None
    prompt_bytes: NotRequired[NonNegativeInt | None]
    native_usage: NotRequired[NativeUsage | None]
    detail: NotRequired[str | None]
    provenance: NotRequired[ReviewSelectionRecord]
    attempt_id: NotRequired[str]
    slice_issue: NotRequired[PositiveInt]
    work_charge: NotRequired[NonNegativeInt]
    dollar_charge: NotRequired[str]


class AttemptUsage(RecordContract[AttemptUsageRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[AttemptUsageRecord]:
        return TypeAdapter(AttemptUsageRecord)

    @classmethod
    def from_usage(cls, usage: Usage) -> Self:
        return cls(
            input=usage.input_tokens,
            output=usage.output_tokens,
            cache_read=usage.cache_read_input_tokens,
            cache_creation=usage.cache_creation_input_tokens,
            cost_usd=usage.total_cost_usd,
        )

    input: NonNegativeInt
    output: NonNegativeInt
    cache_read: NonNegativeInt | None
    cache_creation: NonNegativeInt | None
    cost_usd: CostUsd | None


class Attempt(RecordContract[AttemptRecord]):
    optional_record_fields: ClassVar[set[str]] = (
        RecordContract.optional_record_fields
        | {"prompt_bytes", "native_usage", "detail", "slice_issue"}
    )

    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[AttemptRecord]:
        return TypeAdapter(AttemptRecord)

    stage: str
    model: str | None
    commit: str
    methods: list[str]
    outcome: OutcomeKind | Literal["interrupted"]
    usage: AttemptUsage | None
    prompt_bytes: NonNegativeInt | None = None
    native_usage: NativeUsage | None = None
    detail: str | None = None
    provenance: ReviewSelection | None = None
    attempt_id: str | None = None
    slice_issue: PositiveInt | None = None
    work_charge: NonNegativeInt | None = None
    dollar_charge: str | None = None


class Reservation(TypedDict):
    id: str
    model: str
    work_allowance: int
    dollar_allowance: str
    fingerprint: str


@with_config(ConfigDict(extra="forbid"))
class DispatchPlanRecord(TypedDict):
    budget_usd: NotRequired[str | None]
    resume: NotRequired[Session | None]
    repair: NotRequired[str | None]
    weigh: NotRequired[str | None]
    models: list[str]
    instruction: str
    methods: list[str]
    read_roots: NotRequired[list[str]]
    target: PullRequestRecord | None
    scope: ReviewScopeRecord | None


class Followup(TypedDict):
    session: Session | None
    answer: (
        str | dict[str, object]
    )  # Validation error for repair, or the original output to weigh.


class DispatchTarget(TypedDict, total=False):
    plan: DispatchPlanRecord
    fingerprint: str


class DispatchContinuation(DispatchTarget, total=False):
    index: int
    followup: Followup | None
    sessions: dict[str, Session]


class DispatchResume(DispatchContinuation, total=False):
    reservation: Reservation | None


class DispatchPlan(RecordContract[DispatchPlanRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[DispatchPlanRecord]:
        return TypeAdapter(DispatchPlanRecord)

    budget_usd: str | None = None
    # The session the call resumes, with the totals its CLI last reported for it, which a Claude call is charged less (#446).
    resume: Session | None = None
    # The exact validation error the repair turn sends as the whole prompt (item 1).
    repair: str | None = None
    weigh: str | None = None
    models: list[str]
    instruction: str
    methods: list[str]
    read_roots: list[str] = Field(default_factory=list)
    target: PullRequest | None
    scope: ReviewScopeRecord | None


class TestProof(Contract):
    kind: Literal["test"] = Field(
        description="An acceptance test proves it. It names behavior the base lacks, so the test fails at the base."
    )


class ContractProof(Contract):
    kind: Literal["contract"] = Field(
        description="A contract proves it. It names behavior the base lacks, so its acceptance test fails at the base."
    )
    repository: TrimmedText = Field(
        description="The related repository, as OWNER/NAME, whose service or recorded contract proves it."
    )
    assumption: TrimmedText = Field(
        description="The fact of the plan's assumption it proves, exactly as that assumption gives it."
    )


class DriveProof(Contract):
    kind: Literal["drive"] = Field(
        description="Driving the real user path proves it. A criterion the base already meets is proven by drive."
    )
    not_drivable: TrimmedText | None = Field(
        description="When the criterion cannot be driven, the reason. Otherwise null."
    )


Proof = Annotated[TestProof | ContractProof | DriveProof, Field(discriminator="kind")]


def _proof_any_of(schema: dict[str, JsonValue]) -> None:
    # The worker CLIs' strict output schemas take anyOf, as every other union here renders. The tag still picks the proof.
    properties = schema.get("properties")
    if isinstance(properties, dict) and isinstance(
        proof := properties.get("proof"), dict
    ):
        proof.pop("discriminator", None)
        proof["anyOf"] = proof.pop("oneOf")


class Criterion(Contract):
    model_config = ConfigDict(json_schema_extra=_proof_any_of)

    text: TrimmedText = Field(
        description="One observable acceptance criterion. Never name a code edit, an expression or a function to write."
    )
    proof: Proof = Field(
        description="How the criterion is proven: by test, drive or contract."
    )


class AssumptionCitation(Contract):
    repository: TrimmedText = Field(description="The related repository as OWNER/NAME.")
    path: TrimmedText = Field(
        description="A Git-tracked regular file in that repository's checkout at its pinned commit, relative to its root."
    )


class Assumption(RecordContract[AssumptionRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[AssumptionRecord]:
        return TypeAdapter(AssumptionRecord)

    fact: TrimmedText = Field(
        description="One fact the plan relies on outside the target checkout."
    )
    citation: AssumptionCitation | None = Field(
        description=(
            "The tracked file in a related repository checkout at its pinned commit that states the fact. When you cannot cite "
            "one, ask a grounded question instead."
        )
    )


JUNIT_TEST_ID = (
    'Use a JSON array encoded as text: [file relative to checkout or "", [enclosing suite names from outermost '
    "to innermost], classname, name]."
)


class RemovedTest(Contract):
    test: TrimmedText = Field(
        description="An existing JUnit test this slice removes or renames. "
        + JUNIT_TEST_ID
    )
    reason: TrimmedText = Field(description="Why the slice removes or renames it.")


def _describe_slice(schema: dict[str, JsonValue]) -> None:
    schema["description"] = "One pull request's outcome and its proof obligations."
    required, properties = schema.get("required"), schema.get("properties")
    if (
        isinstance(required, list)
        and isinstance(properties, dict)
        and isinstance(repository := properties.get("repository"), dict)
    ):
        repository.pop("default", None)
        required.append("repository")
        if "settled_rulings" in properties:
            required.append("settled_rulings")


class SliceContent(RecordContract[Record], Generic[Record, Kind]):
    model_config = ConfigDict(json_schema_extra=_describe_slice)

    title: TrimmedText = Field(description="Name the outcome.")
    kind: Kind = Field(
        description=(
            "protected when the slice changes a file under .foreman/, the pinned verify skill directory or .github/workflows. "
            "Such a change has its own slice, which names each protected file it may change. "
            "The feature that needs it depends on that slice. Use feature for existing repository test updates "
            "that follow an intentional behavior change authorized by the issue, drawing or settled ruling."
        )
    )
    repository: TrimmedText | None = Field(
        default=None,
        description="Explicit slice repository as OWNER/NAME, or null to inherit the admitted repository.",
    )
    stateful: bool = Field(
        description="Set true when the slice changes behavior across states or transitions."
    )
    criteria: list[Criterion] = Field(
        min_length=1,
        description="The slice's acceptance criteria, each with its proof.",
    )
    non_goals: list[TrimmedText] = Field(
        description="What the slice deliberately leaves out. Use an empty list when there is nothing to name."
    )
    removed_tests: list[RemovedTest] = Field(
        description=(
            "Each existing test the slice removes or renames, with the reason. Use an empty list when it removes or renames none."
        )
    )
    files: list[TrimmedText] = Field(
        description=(
            "List the files you expect this slice to touch, as paths relative to the repository root. The list is advisory and "
            "does not limit the builder. A path that exists at the pinned base must be a tracked regular file. A path the slice "
            "adds may be absent there. Never give an absolute path, a path with '..', a directory or a symlink. Use an empty "
            "list only when the issue gives no way to tell."
        )
    )
    depends_on: list[TrimmedText] = Field(
        description=(
            "List the sibling slices this one depends on, using their exact titles. In a feature batch this sets the shared "
            "build order. When slices run separately, these prerequisites merge first. Use an empty list when there are none."
        )
    )

    @property
    def ci_workflow(self) -> bool:
        """A protected slice that changes a CI workflow, which Foreman never builds (protected_rule)."""
        return self.kind == "protected" and any(
            under_directory(path, WORKFLOWS_PATH) for path in self.files
        )


class Slice(SliceContent[SliceRecord, SliceKind]):
    settled_rulings: list[TrimmedText] = Field(
        default_factory=list[str],
        exclude=True,
        description=(
            "For a large plan, use only the settled rulings in the pinned slice. Otherwise, quote the complete issue "
            "lines that settle compatibility, release or interface choices for this slice. "
            "Foreman assigns a ruling ID to each quote. Use an empty list when none apply."
        ),
    )

    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SliceRecord]:
        return TypeAdapter(SliceRecord)


class SpecAuthor(RecordContract[SpecAuthorRecord]):
    stage: Literal["triage", "spec"]
    model: TrimmedText
    family: TrimmedText

    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SpecAuthorRecord]:
        return TypeAdapter(SpecAuthorRecord)


class SliceProvenance(RecordContract[SliceProvenanceRecord]):
    author: SpecAuthor
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SliceProvenanceRecord]:
        return TypeAdapter(SliceProvenanceRecord)


class SettledRuling(RecordContract[SettledRulingRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SettledRulingRecord]:
        return TypeAdapter(SettledRulingRecord)

    id: TrimmedText
    text: Text


@with_config(ConfigDict(extra="forbid"))
class CandidateSliceRecord(TypedDict):
    title: str
    kind: StoredKind
    stateful: bool
    criteria: list[CriterionRecord]
    non_goals: list[str]
    removed_tests: list[RemovedTestRecord]
    files: list[str]
    depends_on: list[str]
    blocker_numbers: list[int]
    repository: NotRequired[str | None]
    merge_commit_sha: NotRequired[str]
    settled_rulings: NotRequired[list[SettledRulingRecord]]


class CandidateSlice(SliceContent[CandidateSliceRecord, StoredKind]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[CandidateSliceRecord]:
        return TypeAdapter(CandidateSliceRecord)

    optional_record_fields: ClassVar[set[str]] = {
        "repository",
        "merge_commit_sha",
        "settled_rulings",
    }
    # A supplied revert keeps its kind and the merge commit it undoes, which only merge.revert files (StoredSlice).
    kind: StoredKind = "feature"
    merge_commit_sha: str = ""
    # A filed slice may leave depends_on out of its stored record.
    depends_on: list[TrimmedText] = Field(default_factory=list[str])
    blocker_numbers: list[PositiveInt] = Field(default_factory=list[int])
    settled_rulings: list[SettledRuling] = Field(default_factory=list[SettledRuling])


@with_config(ConfigDict(extra="forbid"))
class SpecTarget(TypedDict):
    repo: str
    issue: int
    base: str


@with_config(ConfigDict(extra="forbid"))
class SpecCandidateRecord(TypedDict):
    slices: list[CandidateSliceRecord]
    assumptions: list[AssumptionRecord]
    spec: str
    work_kind: WorkKind
    author: SpecAuthorRecord
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    target: NotRequired[SpecTarget | None]


class SpecCandidate(RecordContract[SpecCandidateRecord]):
    slices: list[CandidateSlice] = Field(min_length=1)
    assumptions: list[Assumption] = Field(default_factory=list[Assumption])
    spec: str
    work_kind: WorkKind
    author: SpecAuthor
    target: SpecTarget | None = None
    model_config = ConfigDict(frozen=True)

    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SpecCandidateRecord]:
        return TypeAdapter(SpecCandidateRecord)

    @field_validator("slices")
    @classmethod
    def unique_titles(cls, value: list[CandidateSlice]) -> list[CandidateSlice]:
        if len({s.title for s in value}) != len(value):
            raise ValueError("candidate.slices: titles must be unique")
        return value

    @computed_field
    @property
    def revision(self) -> str:
        return spec_digest(
            self.model_dump(
                exclude={
                    "revision": True,
                    "target" if self.target is None else "author": True,
                    "slices": {
                        index: {"settled_rulings"}
                        for index, item in enumerate(self.slices)
                        if not item.settled_rulings
                    },
                }
            )
        )

    @override
    def record(self) -> SpecCandidateRecord:
        record = self.model_dump(exclude={"target"} if self.target is None else set())
        record["slices"] = [item.record() for item in self.slices]
        record["assumptions"] = [item.record() for item in self.assumptions]
        return self.record_adapter().validate_python(record, strict=True)

    @classmethod
    def from_record(cls, raw: object) -> Self:
        record = cls.record_adapter().validate_python(raw, strict=True)
        candidate = cls.model_validate(
            {k: v for k, v in record.items() if k != "revision"}
        )
        if record["revision"] != candidate.revision:
            raise ValueError("candidate revision does not match its content")
        return candidate

    def update(self, plan: "PlanState", *, single: bool) -> "PlanState":
        provenance: SliceProvenanceRecord = {
            "author": self.author.record(),
            "revision": self.revision,
        }
        slices: list[SliceRecord] = [
            {**item, "provenance": provenance} for item in self.record()["slices"]
        ]
        fields: dict[str, object] = {
            "spec_candidate": self.record(),
            "spec": self.spec,
            "work_kind": self.work_kind,
            "slices": slices,
        }
        if single:
            fields["slice"] = slices[0]
        return plan.model_copy(update=fields)


def spec_digest(content: object) -> str:
    return sha256(
        json.dumps(
            content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def merge_marker(kind: str, repo: str, sha: str) -> str:
    """The marker of the regression or revert issue merge.revert files for a merge commit, which admission reads back (TR8)."""
    return f"<!-- foreman {kind} {spec_digest([repo.lower(), sha])} -->"


class StoredSlice(SliceContent[SliceRecord, StoredKind]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[SliceRecord]:
        return TypeAdapter(SliceRecord)

    optional_record_fields: ClassVar[set[str]] = {
        *RecordContract.optional_record_fields,
        "merge_commit_sha",
        "assumptions",
        "settled_rulings",
    }
    # A stored slice also takes revert, which only merge.revert files, carrying the merge commit it undoes. The worker's
    # slice schema keeps SliceKind, so it cannot emit one.
    kind: StoredKind = "feature"
    merge_commit_sha: str = ""
    # A child issue's slice carries its parent plan's assumptions, which validate checks as it checks a draft's (item 7).
    assumptions: list[Assumption] = Field(default_factory=list[Assumption])
    settled_rulings: list[SettledRuling] = Field(default_factory=list[SettledRuling])
    stateful: bool = False
    work_kind: WorkKind | None = Field(default=None, exclude=True)
    provenance: SliceProvenance | None = None
    files: list[TrimmedText] = Field(default_factory=list[str])
    depends_on: list[TrimmedText] = Field(default_factory=list[str])
    blocker_numbers: list[PositiveInt] = Field(default_factory=list[int])


SLICE_FENCE = re.compile(
    r"^```json[ \t]*\r?\n((?:(?!^```)[^\n]*\n)*)^```[ \t]*\r?$", re.MULTILINE
)
_STATECHART = re.compile(
    r"\r?\n\r?\n(```mermaid[ \t]*\r?\n"
    r"(?:---[ \t]*\r?\n(?:(?!^---[ \t]*\r?$|^```)[^\n]*\n)*^---[ \t]*\r?\n)?"
    r"stateDiagram-v2[ \t]*\r?\n(?:(?!^```)[^\n]*\n)*^```[ \t]*)\Z",
    re.MULTILINE,
)


def split_criterion_statechart(text: str) -> tuple[str, str]:
    """Split the trailing display-only chart from a stateful slice's final criterion."""
    chart = _STATECHART.search(text)
    return (text[: chart.start()].rstrip(), chart[1]) if chart else (text, "")


def load_stored_slice(body: str) -> StoredSlice:
    blocks = SLICE_FENCE.findall(body)
    if not blocks:
        raise InvalidOutput("slice issue needs a fenced JSON object")
    try:
        return StoredSlice.model_validate(json.loads(blocks[-1]))
    except json.JSONDecodeError as exc:
        raise InvalidOutput(str(exc)) from exc
    except ValidationError as exc:
        # The slice is read strictly in this release's shape, so the detail names every key the shape refuses.
        raise InvalidOutput(
            "; ".join(
                f"{error_path(error)}: {error['msg']}"
                for error in exc.errors(include_input=False)
            )
        ) from exc


SpecRejectionKind = Literal[
    "seam_field",
    "criterion_proof",
    "duplicate_title",
    "unknown_dependency",
    "dependency_cycle",
    "file_path",
    "assumption_citation",
    "pinned_slices",
]


class SpecRejection(TypedDict):
    kind: SpecRejectionKind
    detail: str


class InvalidSlicePlan(InvalidOutput):
    def __init__(self, kind: SpecRejectionKind, detail: str):
        super().__init__(detail)
        self.reason: SpecRejection = {"kind": kind, "detail": detail}


GateStage = Literal["triage", "research", "spec", "spec_check", "implement", "review"]
# Verify dispatches a worker but has no gates, so no human question or answer names it.
TraceProcedure = Literal["trace_write", "trace_check"]
DispatchStage = (
    GateStage | TraceProcedure | Literal["verify", "implement_tests", "implement_proof"]
)


@with_config(ConfigDict(extra="forbid"))
class HumanAnswer(TypedDict):
    stage: GateStage | Literal["merge"]
    question: str
    answer: str
    revision: NotRequired[str]
    candidate: NotRequired[str]


class GateReply(TypedDict):
    """The answer a gate's step resumes with. It names the question's interrupt, so a run cut off after it took the answer
    reads that question as closed. A step can ask again after an answer, and the library keeps the earlier answer pending
    beside the new question, so only the name tells which question an answer closed."""

    interrupt: str
    answer: str
    revision: NotRequired[str]


REPLY_INSTRUCTION_PREFIX = (
    "Reply on the issue under the configured GitHub identity. Start with "
)
OPEN_REPLY_PREFIX = f"{REPLY_INSTRUCTION_PREFIX}foreman answer "


class HumanPrompt(Contract):
    # Merge asks without a worker, at its head_unverified gate.
    stage: GateStage | Literal["merge"]
    question: str
    revision: str | None = None
    # The paused step's own attempts and models, which the state records only once the step finishes.
    attempts: list[AttemptRecord] = []
    models_used: dict[str, str] = {}

    @property
    def answer_marker(self) -> str:
        assert self.revision is not None
        return "foreman answer " + "-".join(
            self.revision[i : i + 8] for i in range(0, len(self.revision), 8)
        )

    @property
    def exact_answer(self) -> str | None:
        template = {
            "spec_check": (
                "Approve this drawing and base comparison?",
                r"approve [0-9a-f]{40} [0-9a-f]{40} [0-9a-f]{64}",
            ),
            "merge": (
                "Authorize this reviewed large-plan head?",
                r"merge [0-9a-f]{40}",
            ),
        }.get(self.stage)
        if template and self.question.startswith(template[0]):
            expected = (
                self.question.rsplit("\n", 1)[-1]
                .removeprefix("Reply with `")
                .removesuffix("` or `cancel`.")
            )
            if re.fullmatch(template[1], expected):
                return expected
        return None

    @property
    def reply(self) -> str:
        text = f"{REPLY_INSTRUCTION_PREFIX}{self.answer_marker}"
        if expected := self.exact_answer:
            reply = f"{text}. On the next line, enter `{expected}` or `cancel`."
            if self.stage == "merge" and (
                base := re.search(r"Review base: ([0-9a-f]{40})\.", self.question)
            ):
                reply += f" Review base: `{base[1]}`."
            return reply
        return f"{text} and put the answer on the next line."

    def answer_in(self, comment: str) -> str | None:
        """The answer a comment gives when its first line is this question's reply marker, or None (glossary Reply marker)."""
        marker, _, answer = comment.strip().partition("\n")
        answer = answer.strip()
        if (expected := self.exact_answer) and answer not in (expected, "cancel"):
            return None
        return (
            (answer or None)
            if self.revision is not None and marker.strip() == self.answer_marker
            else None
        )


SpecCitation = TrimmedText | AssumptionCitationRecord


class _SpecFinding(Contract):
    # Worker schemas require a citation or null. Older saved findings can omit it.
    model_config = ConfigDict(
        json_schema_mode_override="serialization",
        json_schema_serialization_defaults_required=True,
    )

    id: TrimmedText
    kind: Literal["proof-obligation", "failure-path", "contract", "scope"]
    summary: TrimmedText = Field(max_length=200)
    weight: Weight
    ruling_id: TrimmedText | None
    cites: SpecCitation | None = Field(
        default_factory=lambda: None,
        description="A verbatim excerpt of the issue text, a file in the pinned target or related repository, or null.",
    )


class SliceFinding(_SpecFinding):
    section: Literal["slice"] = Field(
        description="The finding concerns one candidate slice."
    )
    slice: TrimmedText = Field(description="The exact title of that candidate slice.")


class PlanFinding(_SpecFinding):
    section: Literal["spec", "work_kind"] = Field(
        description="The finding concerns the candidate's spec or work_kind, not one slice."
    )


# A finding about the whole plan names no slice, so the schema itself rules out an invented slice title.
SpecFinding = SliceFinding | PlanFinding


class SpecRound(Contract):
    candidate: SpecCandidateRecord
    findings: list[SpecFinding]
    notes: list[SpecFinding]

    @field_validator("candidate")
    @classmethod
    def valid_candidate(cls, value: SpecCandidateRecord) -> SpecCandidateRecord:
        return SpecCandidate.from_record(value).record()


@with_config(ConfigDict(extra="forbid"))
class SpecHistoryRecord(TypedDict, total=False):
    rounds: list[SpecRound]
    settled: list[SettledRuling]


class PlanState(BaseModel, frozen=True, extra="forbid"):
    triage: Literal["", "question", "plan", "supplied_slice", "needs_human"] = ""
    spec: str = ""
    spec_gate: Literal["", "ready", "needs_human"] = ""
    human_qa: list[HumanAnswer] = Field(default_factory=list[HumanAnswer])
    spec_candidate: SpecCandidateRecord | None = None
    # The draft's assumptions, which validate checks and binds into the candidate.
    assumptions: list[AssumptionRecord] = Field(default_factory=list[AssumptionRecord])
    spec_rejection: SpecRejection | None = None
    rejected_revisions: list[str] = Field(default_factory=list[str])
    spec_history: SpecHistoryRecord = Field(default_factory=SpecHistoryRecord)
    slices: list[SliceRecord] = Field(default_factory=list[SliceRecord])
    slice: SliceRecord | None = None
    batch_issues: list[PositiveInt] = Field(default_factory=list[int])
    issue_kind: Literal["parent", "slice"] | None = None
    work_kind: WorkKind | None = None

    @property
    def spec_failures(self) -> int:
        return len(set(self.rejected_revisions))

    @property
    def build_slices(self) -> list[SliceRecord]:
        return [self.slice] if self.slice is not None else self.slices

    def build_title(self, issue_request: str) -> str:
        return (
            self.slice["title"]
            if self.slice is not None
            else issue_request.partition("\n")[0]
        )

    def build_criteria(self) -> list[tuple[str, CriterionRecord]]:
        if self.slice is not None:
            criteria = self.slice["criteria"]
            if self.slice["stateful"]:
                last = criteria[-1]
                text, _ = split_criterion_statechart(last["text"])
                without_chart: CriterionRecord = {**last, "text": text}
                criteria = [*criteria[:-1], without_chart]
            return [(criterion["text"], criterion) for criterion in criteria]
        return [
            (f"#{number} criterion {index}", criterion)
            for number, item in zip(self.batch_issues, self.slices, strict=True)
            for index, criterion in enumerate(item["criteria"], 1)
        ]

    @field_validator("slice", mode="before")
    @classmethod
    def stored_slice(cls, value: object) -> SliceRecord | None:
        return StoredSlice.model_validate(value).record() if value is not None else None


class ReviewState(BaseModel, frozen=True, extra="forbid"):
    review: Literal["", "approve", "changes"] = ""
    review_findings: list[dict[str, object]] = Field(
        default_factory=list[dict[str, object]]
    )
    reviewed_head: str = ""
    settled_rulings: list[dict[str, object]] = Field(
        default_factory=list[dict[str, object]]
    )
    findings: list[FindingRecord] = Field(default_factory=list[FindingRecord])
    detail: str = ""
    review_run_id: str = ""
    review_receipt: ReviewReceipt | None = None


LARGE_PLAN_TRACE = "Large-plan synthetic trace"
VerifyResult = Literal["passed", "failed", "unverified"]


@with_config(ConfigDict(extra="forbid"))
class VerifyCriterionRecord(TypedDict):
    criterion: str
    result: VerifyResult
    observation: str
    evidence: str


class SyntheticReceipt(TypedDict):
    report: str
    digest: str


class VerifyState(BaseModel, frozen=True, extra="forbid"):
    """What Verify found for one published head: the driven criteria and whether they posted."""

    outcome: Literal["", "driven", "posted"] = ""
    tested_head: str = ""
    criteria: list[VerifyCriterionRecord] = Field(
        default_factory=list[VerifyCriterionRecord]
    )
    stale: bool = False
    # The link to the evidence comment Foreman posted on the PR, which the final status comment carries.
    evidence_url: str = ""
    synthetic: SyntheticReceipt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class StageUpdate(TypedDict, total=False):
    plan: PlanState
    human_question: str
    research: str
    implementation: str
    review: ReviewState


@dataclass(frozen=True)
class UpdateContext:
    plan: PlanState
    review: ReviewState
    slices: list[SliceRecord]
    model: ModelSpec | None = None


class StageOutput(Contract, ABC):
    @abstractmethod
    def update(self, context: UpdateContext) -> StageUpdate:
        raise NotImplementedError


class HumanQuestionOutput(StageOutput):
    human_question: str | None = Field(
        description="When this stage returns needs_human, put the question for the person here. Use null otherwise.",
    )


class TriageOutput(HumanQuestionOutput):
    work_kind: WorkKind = Field(
        description="Classify the work. Keep the inherited work_kind when the delivery state already has one for a slice.",
    )
    triage: Literal["question", "plan", "needs_human"] = Field(
        description=(
            "Use plan when the issue asks for a change. Use question when the issue asks for information and not a change. "
            "Use needs_human when the issue intent is missing."
        ),
    )

    @model_validator(mode="after")
    def asks_when_intent_is_missing(self) -> Self:
        if self.triage == "needs_human" and not self.human_question:
            raise ValueError("human_question: required when triage is needs_human")
        return self

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        plan = context.plan
        current = plan.model_copy(
            update={"triage": self.triage, "work_kind": self.work_kind}
        )
        if plan.issue_kind == "slice" and plan.work_kind is not None:
            current = current.model_copy(update={"work_kind": plan.work_kind})
        return {"plan": current, "human_question": self.human_question or ""}


class ResearchOutput(HumanQuestionOutput):
    research: Text | None = Field(
        description="The cited answer for the pinned base. Use null only when asking the human for missing evidence.",
    )

    @model_validator(mode="after")
    def answers_or_asks(self) -> Self:
        if (self.research is None) == (self.human_question is None):
            raise ValueError(
                "research: return exactly one of research and human_question"
            )
        return self

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        if self.research is None:
            return {"human_question": self.human_question or ""}
        return {"research": self.research, "human_question": ""}


class SpecQuestion(Contract):
    question: TrimmedText
    why_code_unanswered: TrimmedText
    checked_paths: list[TrimmedText]


class SpecOutput(StageOutput):
    spec: Text
    spec_gate: Literal["ready", "needs_human"]
    questions: list[SpecQuestion]
    assumptions: list[Assumption] = Field(
        description=(
            "Every fact the plan relies on outside the target checkout, each with its citation. Use an empty list when there are none."
        )
    )
    slices: list[Slice] | None = Field(
        description="Return one entry per proposed pull request, including any tentative slices when asking a question. Use null when no slices are proposed.",
    )

    @field_validator("questions")
    @classmethod
    def grounded_questions(
        cls, value: list[SpecQuestion], info: ValidationInfo
    ) -> list[SpecQuestion]:
        gate = info.data.get("spec_gate")
        if gate is not None and bool(value) != (gate == "needs_human"):
            raise ValueError(
                "questions must be non-empty on needs_human and empty on ready"
            )
        return value

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        plan = context.plan
        slices = context.slices
        question = "\n\n".join(
            f"{item.question}\nWhy code cannot answer: {item.why_code_unanswered}\n"
            f"Checked paths: {', '.join(item.checked_paths) or '(none)'}"
            for item in self.questions
        )
        current = plan.model_copy(
            update={
                "spec": self.spec,
                "spec_gate": self.spec_gate,
                "spec_rejection": None,
                "slices": slices,
                "assumptions": [item.record() for item in self.assumptions],
                "spec_candidate": None,
            }
        )
        return {"plan": current, "human_question": question}


class EquivalentMutation(Contract):
    id: TrimmedText = Field(
        description="The surviving mutation's id, as the mutation evidence gives it."
    )
    reason: TrimmedText = Field(description="Why no test can notice this mutation.")


class ImplementOutput(HumanQuestionOutput):
    implementation: Text
    equivalent_mutations: list[EquivalentMutation] = Field(
        description="Only for a surviving mutation in the evidence that no test can notice: its id and the reason. A surviving "
        "mutation a test can notice needs that test instead. Otherwise empty."
    )
    no_change: TrimmedText | None = Field(
        description="Only on a first attempt with no edits and no human_question: the checks showing the acceptance already "
        "holds on the pinned base, and their results. Otherwise null."
    )
    human_question: TrimmedText | None = Field(
        description="Ask only when an unresolved acceptance choice blocks further editing, or when the code contradicts a "
        "fact the plan states. Then cite the plan fact and the code, and build nothing. Otherwise null."
    )

    @model_validator(mode="after")
    def asks_or_reports_no_change(self) -> Self:
        if self.human_question and self.no_change:
            raise ValueError(
                "no_change: return at most one of human_question and no_change"
            )
        return self

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        raise NotImplementedError("implement: use checks-bound stage_update")


class AcceptanceTest(Contract):
    path: TrimmedText = Field(
        description="The test or fixture file you wrote, as a path relative to the repository root."
    )
    criterion: TrimmedText = Field(
        description="The acceptance criterion it proves, as the slice states it."
    )
    test_id: TrimmedText | None = Field(
        description=(
            "For a parent batch, give the exact JUnit ID for each test case. "
            + JUNIT_TEST_ID
            + " Each test or contract criterion needs its own test ID. Use null for fixture files and outside a batch."
        )
    )


class AcceptanceTestsOutput(StageOutput):
    tests: list[AcceptanceTest] = Field(
        min_length=1,
        description="Each test and fixture file you wrote and the criterion it proves.",
    )

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        raise NotImplementedError("implement_tests: use checks-bound stage acceptance")


class CandidateAssertion(Contract):
    criterion: TrimmedText
    path: TrimmedText
    test_id: TrimmedText = Field(description=JUNIT_TEST_ID)


class CandidateControl(Contract):
    path: TrimmedText = Field(description="Owned production source file.")
    original: str = Field(
        min_length=1, description="Exact text occurring once in the file."
    )
    replacement: str = Field(
        description="Text that deliberately breaks the promised behavior."
    )
    assertions: list[CandidateAssertion] = Field(min_length=1)


class FinalCandidateProofOutput(StageOutput):
    controls: list[CandidateControl]
    fixtures: list[TrimmedText] = Field(
        description="Owned fixture files the assertions depend on."
    )

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        return {}


class Finding(RecordContract[FindingRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[FindingRecord]:
        return TypeAdapter(FindingRecord)

    id: TrimmedText
    kind: ReviewFindingKind
    ruling_id: str | None = Field(
        description="Give the applicable settled ruling ID, or null."
    )
    weight: Weight
    summary: Text = Field(max_length=200)
    location: CitationRecord
    impact: Text
    evidence: Text
    demonstration: Annotated[
        DemonstrationRecord | None, AfterValidator(scratch_path)
    ] = Field(
        description=(
            "A finding from pass (a) or (b): the command that fails at the head because of the defect, run in the checkout, "
            "and the test file it runs, if any, which Foreman writes at its path under the demonstration directory. Otherwise null."
        )
    )
    cites: CitationRecord | None = Field(
        description=(
            "A finding from pass (c): the file:line of the existing code the change duplicates or works around. From pass "
            "(b): the file:line of a new test's mock of a boundary the plan's assumptions name. Otherwise null."
        )
    )
    # Foreman records the pass that returned the finding and the exit of its demonstration at the head. The worker's schema
    # leaves both out.
    review_pass: SkipJsonSchema[ReviewPass | None] = None
    demonstration_exit: SkipJsonSchema[int | None] = None

    @property
    def blocking(self) -> bool:
        if self.kind == "check_evidence":
            return False
        if self.ruling_id is not None or not blocks(self.weight):
            return False
        if self.review_pass == "c":
            return self.cites is not None and self.cites["line"] is not None
        if self.review_pass == "a" and self.id in (PR_EXPLANATION, GLOSSARY_NAMING):
            return True
        if self.review_pass in ("a", "b"):
            return (self.review_pass == "b" and self.cites is not None) or bool(
                self.demonstration_exit
            )
        return True


class ReviewFinding(Finding):
    @field_validator("location", "cites")
    @classmethod
    def validate_location(
        cls, value: CitationRecord | None, info: ValidationInfo
    ) -> CitationRecord | None:
        if value is None:
            return value
        if not isinstance(info.context, ReviewContext):
            raise ValueError("trusted review context required")
        tree = getattr(info.context, value["side"])
        path, line = value["path"], value["line"]
        if path not in tree.files:
            raise ValueError(f"{value['side']} path {path!r} does not exist")
        if line is not None and line > tree.lines.get(path, 0):
            raise ValueError(f"{value['side']} {path}:{line} is not a text line")
        return value


class ReviewOutput(HumanQuestionOutput):
    findings: list[ReviewFinding] = Field(
        description="List evidenced findings in the full current PR."
    )
    human_question: Text | None = Field(
        description="Ask only if unresolved intent changes the verdict, otherwise null."
    )

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        raise NotImplementedError("review: use exact-head stage acceptance")


class VerifyCriterion(RecordContract[VerifyCriterionRecord]):
    @classmethod
    @override
    def record_adapter(cls) -> TypeAdapter[VerifyCriterionRecord]:
        return TypeAdapter(VerifyCriterionRecord)

    criterion: TrimmedText = Field(
        description="One acceptance criterion, as the slice states it."
    )
    result: VerifyResult = Field(
        description="passed only on observed proof. Missing proof is unverified, never passed."
    )
    observation: TrimmedText = Field(
        description="Each command or action, its revision and environment, and what it observed."
    )
    evidence: TrimmedText = Field(
        description="Capture or log paths in attempt scratch, the original blocker if any, and any gap in proof."
    )


class VerifyOutput(StageOutput):
    # Acceptance binds it to the exact published head.
    tested_head: TrimmedText = Field(description="The full SHA of the HEAD you drove.")
    criteria: list[VerifyCriterion] = Field(
        min_length=1, description="Every acceptance criterion with its observed result."
    )

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        raise NotImplementedError("verify: use exact-head stage acceptance")


class SpecCheckOutput(HumanQuestionOutput):
    human_question: TrimmedText | None = Field(
        description=(
            "Ask about unresolved intent, an unmet environment prerequisite that needs a human decision, or a concrete proof choice "
            "outside the equivalent-proof policy. Cite the issue or the pinned source for the prerequisite. Return the question "
            "on its own."
        )
    )
    findings: list[SpecFinding] = Field(
        description="Candidate defects and observations, with a citation where available."
    )

    @model_validator(mode="after")
    def question_or_findings(self) -> Self:
        if self.human_question and self.findings:
            raise ValueError("Return either a human question or findings.")
        return self

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        return {"human_question": self.human_question or ""}


def parse_output(
    contract: type[Output], raw: object, *, context: ReviewContext | None = None
) -> Output:
    try:
        return contract.model_validate(raw, context=context)
    except ValidationError as exc:
        errors = exc.errors(include_input=False)
        defects = (
            [(error, defect) for error in errors if (defect := slice_defect(error))]
            if contract is SpecOutput
            else []
        )
        if defects and len(defects) == len(errors):
            # What the slice schema shows (SP3) sends the draft back as a plan defect, not to a repair turn.
            raise InvalidSlicePlan(
                defects[0][1][0],
                " ".join(
                    f"{error_path(error)}: {defect[1]}." for error, defect in defects
                ),
            ) from exc
        raise InvalidOutput(f"{error_path(errors[0])}: {errors[0]['msg']}") from exc


def error_path(error: ErrorDetails) -> str:
    return ".".join(map(str, error["loc"])) or "$"


def slice_defect(error: ErrorDetails) -> tuple[SpecRejectionKind, str] | None:
    """The plan defect a slice schema error shows: a builds or uses seam, or a criterion without its proof (SP3)."""
    loc = error["loc"]
    if len(loc) < 3 or loc[0] != "slices":
        return None
    if (
        error["type"] == "extra_forbidden"
        and len(loc) == 3
        and loc[2] in ("builds", "uses")
    ):
        return "seam_field", "a slice has no builds or uses seams"
    if len(loc) >= 5 and loc[2] == "criteria" and loc[4] == "proof":
        if loc[-1] == "not_drivable" and error["type"] != "missing":
            return "criterion_proof", "a criterion marked not drivable gives the reason"
        if loc[-1] in ("repository", "assumption"):
            return (
                "criterion_proof",
                "a contract criterion names the related repository and the assumption it proves",
            )
        return (
            "criterion_proof",
            "each criterion names its proof by test, drive or contract",
        )
    return None
