"""One policy row per delivery halt, independent of graph execution."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from foreman.state import DeliveryUpdate


# A paused run waits for GitHub to merge its pull request. A later run restarts the waiting merge stage.
PAUSES = frozenset({"merge_pending"})
# The drawing's terminal outcomes other than halted.
RELEASED_STOPS = frozenset(
    {
        "answered",
        "children_filed",
        "merged",
        "reverted",
        "closed",
        "cancelled",
        "no_change",
    }
)


STOP, ESCAPE = "foreman stop", "foreman escape"


def is_stop(comment: str) -> bool:
    return comment.strip().partition("\n")[0].strip() == STOP


def is_escape(comment: str) -> bool:
    """A hand fix the human reports after the merge, read by the first-line rule a stop is read by (scorers.escape_input)."""
    return comment.strip().partition("\n")[0].strip() == ESCAPE


class Halt(StrEnum):
    invalid_output = auto()
    failed_check_cap = auto()
    review_cap = auto()
    spec_cap = auto()
    dirty_worktree = auto()
    missing_slice = auto()
    review_not_posted = auto()
    git_failed = auto()
    skill_missing = auto()
    merge_held = auto()
    merge_not_armed = auto()
    readiness_unavailable = auto()
    merged_unreviewed = auto()
    budget_exceeded = auto()
    worker_unavailable = auto()
    env_unavailable = auto()
    publish_failed = auto()
    implementation_rejected = auto()
    publication_unreconciled = auto()
    model_dependency_missing = auto()
    publication_model_missing = auto()
    not_ready = auto()
    base_check_failed = auto()
    base_protected_changed = auto()
    production_unconfirmed = auto()
    criterion_unverified = auto()


def halted(reason: Halt, detail: str) -> "DeliveryUpdate":
    if not detail.strip():
        raise ValueError(f"{reason} requires a nonempty halt detail")
    return {"halt": reason.value, "halt_detail": detail}


def stopped(reason: Halt, detail: str) -> "DeliveryUpdate":
    """Halt and end the stage, so the stage result carries the named halt."""
    return {**halted(reason, detail), "stop": reason}


@dataclass(frozen=True)
class Policy:
    reason: str


HALTS: Final[Mapping[Halt, Policy]] = {
    Halt.invalid_output: Policy("The step's answer was not in the required format."),
    Halt.failed_check_cap: Policy("The checks still fail at the failed-check cap."),
    Halt.review_cap: Policy("Review still blocks at the attempt cap."),
    Halt.spec_cap: Policy("The slice plan still fails at the attempt cap."),
    Halt.dirty_worktree: Policy(
        "The workspace does not match the expected clean tree."
    ),
    Halt.missing_slice: Policy("The issue has no loadable slice."),
    Halt.review_not_posted: Policy("The accepted review could not be posted."),
    Halt.git_failed: Policy("A Git or GitHub operation failed."),
    Halt.skill_missing: Policy(
        "A required instruction file is unavailable at the selected version."
    ),
    Halt.merge_held: Policy("Repository policy holds merge arming."),
    Halt.merge_not_armed: Policy(
        "Auto-merge is not switched on for the reviewed version."
    ),
    Halt.readiness_unavailable: Policy("Merge readiness cannot be established."),
    Halt.merged_unreviewed: Policy(
        "GitHub merged the pull request without the required review or authorization."
    ),
    Halt.budget_exceeded: Policy("The run reached its token or dollar budget."),
    Halt.worker_unavailable: Policy(
        "No qualified model for this call has quota or an installed CLI."
    ),
    Halt.env_unavailable: Policy("The attempt container is unavailable."),
    Halt.publish_failed: Policy("The branch or pull request could not be published."),
    Halt.implementation_rejected: Policy(
        "The code changes did not match what the step reported."
    ),
    Halt.publication_unreconciled: Policy(
        "A push or pull request write may have landed and GitHub could not confirm it."
    ),
    Halt.model_dependency_missing: Policy(
        "The model policy cannot select a model for this call."
    ),
    Halt.publication_model_missing: Policy(
        "The accepted build has no recorded model for publication."
    ),
    Halt.not_ready: Policy("The target repository is not ready for Foreman."),
    Halt.base_check_failed: Policy(
        "The repository's check fails at the base, so the candidate has nothing passing to be compared with."
    ),
    Halt.base_protected_changed: Policy("Prepare could not merge the base head."),
    Halt.production_unconfirmed: Policy(
        "The production check did not confirm the merge commit. Foreman filed no revert."
    ),
    Halt.criterion_unverified: Policy("Verify could not prove a drivable criterion."),
}

RESUMABLE_HALTS = frozenset(Halt) - {Halt.not_ready, Halt.merged_unreviewed}
ReadyAction = Literal["fresh", "resume", "readback"]
REPEATED_SPEC_REVISION = "Revision repeats a rejected plan."


def ready_step(
    reason: Halt, halted_step: str, *, lane: bool = False, detail: str = ""
) -> str:
    """The graph entry for Ready, including the reconciliation of a saved halt."""
    if lane:
        return "implement.prepare"
    if reason == Halt.spec_cap or (
        reason == Halt.invalid_output
        and halted_step == "spec.validate"
        and detail.startswith(REPEATED_SPEC_REVISION)
    ):
        return "spec.draft"
    if reason == Halt.failed_check_cap and halted_step == "implement.mutate":
        return "implement.edit"
    if reason == Halt.criterion_unverified:
        return "verify.drive"
    if reason != Halt.merged_unreviewed and halted_step == "merge.observe":
        return "merge.arm"
    return halted_step


def exit_code(code: str | None) -> int:
    return 75 if code is not None and Halt(code) in RESUMABLE_HALTS else 1
