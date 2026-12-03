"""The run report the issue's status comment holds, written whole from the run's checkpoint (rules.reporting).

It holds only what Foreman's own code names or counts, so no text a CLI, a provider, a worker or a person wrote reaches it.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from importlib.metadata import version
from typing import NamedTuple

from foreman._raw import is_dict
from foreman.budget import claude_spend, work_tokens
from foreman.config import SkillPin
from foreman.readiness import MergeState
from foreman.review_round import history
from foreman.stage_output import AttemptRecord, VerifyState
from foreman.stages import STAGES
from foreman.state import CutOffCall, DeliveryResult, DeliveryState, StartSettings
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


def _dollars(attempt: AttemptRecord) -> str:
    """What dispatch charged, its worst case included. Dollars a CLI did not report and dispatch did not charge are unknown."""
    if "dollar_charge" in attempt:
        return f"${attempt['dollar_charge']}"
    if attempt["outcome"] == "cli_missing":
        return "$0"
    usage = attempt["usage"]
    return (
        f"${Decimal(repr(usage['cost_usd']))}"
        if usage is not None and usage["cost_usd"] is not None
        else "unknown"
    )


def _cell(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _row(cells: Sequence[str]) -> str:
    return "| " + " | ".join(cells) + " |"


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
    lines = [
        f"Repository: {run.repo}",
        f"Issue: #{run.issue}",
        f"Blueprint version: {BLUEPRINT_VERSION}",
        f"Stage: {stage}",
        f"Step: {step}",
        f"Steps taken: {' '.join(steps)}",
        f"Skill pins: {'; '.join(f'{_repository(pin)}@{pin.commit} {pin.directory}' for pin in pins.values())}",
        # Each count is the one its stage compares with max_review_rounds.
        f"Plan revisions: {plan.spec_failures}",
        f"Failed checks: {checks.verify_failures}",
        f"Blocking rounds: {history({'rounds': state['review'].review_findings}).blocking}",
    ]
    if start is not None:
        active = attempts[start.budget_attempt_offset :]
        spent = claude_spend(active)
        lines += [
            f"Tokens: {_cell(work_tokens(active))} of {start.max_tokens}",
            f"Dollars: {'unknown' if spent is None else f'${spent}'} of ${start.max_budget_usd}",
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
        spend = "unknown" if score["spend_usd"] is None else f"${score['spend_usd']}"
        model = f" by {score['model']}" if score["model"] else ""
        lines.append(
            f"Score: {score['scorer']} {score['label'] or 'unknown'}{model}. Scorer spend: {spend}, outside the run's budget."
        )
    table = [_row(COLUMNS), _row(["---"] * len(COLUMNS))]
    for attempt in attempts:
        child = attempt.get("slice_issue")
        drawn_stage, _, drawn_step = STAGES[attempt["stage"]].step.partition(".")
        if child is not None:
            lane = (lane_by_child or {}).get(child)
            drawn_step += f" ({lane} #{child})" if lane else f" (#{child})"
        table.append(
            _row(
                [
                    drawn_stage,
                    drawn_step,
                    attempt["model"] or "none",
                    _skills(attempt["stage"], attempt["methods"], pins, run.repo),
                    attempt["outcome"],
                    _cell(work_tokens([attempt])),
                    _dollars(attempt),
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
            drawn_stage, _, drawn_step = STAGES[call.stage].step.partition(".")
            if call.lane is not None:
                drawn_step += f" ({call.lane} #{call.child})"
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
