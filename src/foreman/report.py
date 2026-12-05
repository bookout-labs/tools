"""The run report the issue's status comment holds, written whole from the run's checkpoint (rules.reporting).

It holds only what Foreman's own code names or counts, so no text a CLI, a provider, a worker or a person wrote reaches it.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from importlib.metadata import version
from typing import NamedTuple

from foreman._raw import is_dict
from foreman.budget import attempt_cost_usd, total_spend, work_tokens
from foreman.config import SkillPin
from foreman.readiness import MergeState
from foreman.review_round import PASSES, ReviewHistory, history
from foreman.stage_output import (
    AttemptRecord,
    ReviewPass,
    ReviewSelectionRecord,
    VerifyState,
)
from foreman.stages import STAGES
from foreman.state import CutOffCall, DeliveryResult, DeliveryState, StartSettings
from foreman.usd import spend_text
from foreman.workspace import commit_sha

BLUEPRINT_VERSION = (
    3  # docs/graph/blueprint/target.yaml's blueprint_version, which tests hold it to.
)
COLUMNS = ("Stage", "Step", "Model", "Skills", "Outcome", "Tokens", "Dollars")
ESCAPE_KINDS = {
    "hand_fix": "Hand fix",
    "revert": "Revert",
    "production_check": "Failed production check",
}


class Running(NamedTuple):
    """A call under way: the reservation dispatch saved, whose result it has not recorded, and the skills its plan names."""

    stage: str
    model: str
    methods: list[str]
    lane: str | None = None
    child: int | None = None


# Writes the run report at a moment inside the run, from the state the run's checkpoint holds then.
Rewrite = Callable[[DeliveryState, Running | None], None]


def no_rewrite(state: DeliveryState, running: Running | None) -> None:
    """A run with no issue to report on, as in dry runs and tests of single steps."""


def _repository(pin: SkillPin) -> str:
    """The pin's repository by its URL's name. A local checkout's path is on the Foreman host, so it is not named."""
    return (
        pin.repository.removeprefix("https://github.com/")
        if "://" in pin.repository
        else "a local repository"
    )


def _skills(
    stage: str, methods: list[str], pins: dict[str, SkillPin], target: str
) -> str:
    """Each skill by its ref and repository, and a target repository's skill by its path there. Never a host path."""
    known = {rule.skill.path: rule.skill for rule in STAGES[stage].skills}
    names: list[str] = []
    for path in methods:
        method = known.get(path)
        if method is None or method.kind == "target_skill":
            names.append(f"{path} ({target})")
        elif method.kind == "repository_skill":
            names.append(f"{path} (Foreman {version('bookout-tools')})")
        else:
            pin = pins[method.repository]
            names.append(
                f"{pin.directory}/{path}@{pin.commit[:12]} ({_repository(pin)})"
            )
    return ", ".join(names) or "none"


def _cell(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _compact_steps(steps: list[str]) -> str:
    shown: list[str] = []
    index = 0
    while index < len(steps):
        pair = steps[index : index + 2]
        if len(shown) >= 2 and pair == shown[-2:]:
            index += 2
        else:
            shown.append(steps[index])
            index += 1
    return " ".join(shown)


def _review_passes(
    attempts: list[AttemptRecord], reviews: ReviewHistory
) -> dict[int, ReviewPass]:
    recorded = [
        (index, attempt["provenance"])
        for index, attempt in enumerate(attempts)
        if attempt["stage"] == "review" and "provenance" in attempt
    ]
    accepted: list[tuple[ReviewPass, ReviewSelectionRecord]] = [
        (review_pass, round.provenance[review_pass].record())
        for round in reviews.rounds
        for review_pass in PASSES
        if review_pass in round.provenance
    ]
    if [selection for _, selection in recorded] != [
        selection for _, selection in accepted
    ]:
        return {}
    return {
        index: review_pass
        for (index, _), (review_pass, _) in zip(recorded, accepted, strict=True)
    }


def _drawn_step(
    stage: str,
    lane: str | None,
    child: int | None,
    review_pass: ReviewPass | None,
) -> tuple[str, str]:
    drawn_stage, _, step = STAGES[stage].step.partition(".")
    owner = " ".join(part for part in (lane, f"#{child}" if child else None) if part)
    label = owner or ("trace" if step == "lane_wave" else review_pass)
    if label:
        step += f" ({label})"
    return drawn_stage, step


def run_report(
    state: DeliveryState | DeliveryResult,
    start: StartSettings | None,
    running: Running | None = None,
    cut_off: CutOffCall | None = None,
    *,
    lane_heads: Sequence[tuple[int, str, str]] = (),
    lane_calls: Sequence[Running] = (),
    lane_by_child: Mapping[int, str] | None = None,
) -> str:
    """The report of the step under way, or of the step where the run stopped, which the run's steps end with. The caps are the
    run's saved start, and a call a stop cut off after it was sent shows as interrupted with unknown spend."""
    run, plan, checks, steps = (
        state["run"],
        state["plan"],
        state["checks"],
        state.get("steps", []),
    )
    stage, _, step = (steps[-1] if steps else "").partition(".")
    pins = {
        name: SkillPin.model_validate(raw)
        for name, key in (("pstack", "pstack_pin"), ("matt_skills", "matt_skills_pin"))
        if (raw := state.get(key)) is not None
    }
    attempts = state.get("attempts", [])
    reviews = history({"rounds": state["review"].review_findings})
    review_passes = _review_passes(attempts, reviews)
    lines = [
        f"Repository: {run.repo}",
        f"Issue: #{run.issue}",
        f"Blueprint version: {BLUEPRINT_VERSION}",
        f"Stage: {stage}",
        f"Step: {step}",
        f"Steps taken: {_compact_steps(steps)}",
        f"Skill pins: {'; '.join(f'{_repository(pin)}@{pin.commit} {pin.directory}' for pin in pins.values())}",
        # Each count is the one its stage compares with max_review_rounds.
        f"Plan revisions: {plan.spec_failures}",
        f"Failed checks: {checks.verify_failures}",
        f"Blocking rounds: {reviews.blocking}",
    ]
    if start is not None:
        active = attempts[start.budget_attempt_offset :]
        lines += [
            f"Tokens: {_cell(work_tokens(active))} of {start.max_tokens}",
            f"Dollars: {spend_text(total_spend(active))} of ${start.max_budget_usd}",
        ]
    merge = state.get("merge", MergeState())
    pr = (merge.observation or {}).get("pr")
    target = (state.get("dispatch_plan") or {}).get("target")
    number = pr.get("number") if is_dict(pr) else target["number"] if target else None
    if isinstance(number, int) and not isinstance(number, bool):
        lines.append(f"Pull request: #{number}")
    heads = (
        ("Verified head", checks.verified_head),
        ("Merge commit", merge.merge_commit_sha),
    )
    lines += [f"{name}: {sha}" for name, value in heads if (sha := commit_sha(value))]
    if evidence := state.get("verify", VerifyState()).evidence_url:
        lines.append(f"Verify evidence: {evidence}")
    lines += [f"Released: {issue}" for issue in state.get("released", [])]
    repository = f"https://github.com/{run.repo}"
    lines += [
        f"Lane head: #{child} on `{branch}` [{sha}]({repository}/commit/{sha})"
        for child, branch, sha in lane_heads
    ]
    for escape in merge.escapes:
        name = ESCAPE_KINDS[escape.kind]
        if escape.kind == "revert" and merge.revert_issue is not None:
            link = f"{repository}/issues/{merge.revert_issue}"
        elif escape.kind == "production_check" and merge.regression_issue is not None:
            link = f"{repository}/issues/{merge.regression_issue}"
        elif escape.kind == "hand_fix" and (
            comment := re.fullmatch(r"comment ([1-9][0-9]*)", escape.key)
        ):
            link = f"{repository}/issues/{run.issue}#issuecomment-{comment[1]}"
        else:
            link = (
                f"{repository}/commit/{sha}" if (sha := commit_sha(escape.key)) else ""
            )
        lines.append(f"Escape: [{name}]({link})" if link else f"Escape: {name}")
    for score in state.get("scores", []):
        spend = spend_text(
            Decimal(value) if (value := score["spend_usd"]) is not None else None
        )
        model = f" by {score['model']}" if score["model"] else ""
        lines.append(
            f"Score: {score['scorer']} {score['label'] or 'unknown'}{model}. Scorer spend: {spend}, outside the run's budget."
        )
    table = [_row(COLUMNS), _row(["---"] * len(COLUMNS))]
    for index, attempt in enumerate(attempts):
        child = attempt.get("slice_issue")
        drawn_stage, drawn_step = _drawn_step(
            attempt["stage"],
            (lane_by_child or {}).get(child) if child is not None else None,
            child,
            review_passes.get(index),
        )
        table.append(
            _row(
                [
                    drawn_stage,
                    drawn_step,
                    attempt["model"] or "none",
                    _skills(attempt["stage"], attempt["methods"], pins, run.repo),
                    attempt["outcome"],
                    _cell(work_tokens([attempt])),
                    spend_text(attempt_cost_usd(attempt)),
                ]
            )
        )
    live = [*lane_calls, *([running] if running else [])]
    pending = (
        ["interrupted", "unknown", "unknown"]
        if state.get("stop") == "cancelled"
        else ["running", "", ""]
    )
    for call, cells in [
        *((call, pending) for call in live),
        (cut_off and Running(**cut_off), ["interrupted", "unknown", "unknown"]),
    ]:
        if call:
            review_pass = (
                reviews.next_pass(target["headRefOid"], target["baseRefOid"])
                if call.stage == "review" and target is not None
                else None
            )
            drawn_stage, drawn_step = _drawn_step(
                call.stage, call.lane, call.child, review_pass
            )
            table.append(
                _row(
                    [
                        drawn_stage,
                        drawn_step,
                        call.model,
                        _skills(call.stage, call.methods, pins, run.repo),
                        *cells,
                    ]
                )
            )
    return "\n".join(["Run report", "", *lines, "", *table])
