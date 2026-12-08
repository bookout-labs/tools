"""Mirror a run's checkpoint onto its issue: one run label and one status comment.

Warp posts progress and links in the originating issue (https://docs.warp.dev/factories/integrations/github/).
Foreman has no dashboard, so the issue holds the run's state. The checkpoint decides; a label never grants authority.
"""

import json
import os
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from foreman.budget import reservation_with_known_charges
from foreman.github import (
    DOING_LABEL,
    DONE_LABEL,
    NEEDS_ANSWER_LABEL,
    RUN_LABELS,
    STOPPED_LABEL,
    Forge,
    owned_comments,
    run_label,
)
from foreman.lane_questions import lane_drawing, lane_questions
from foreman.lanes import LanePlan
from foreman.outcomes import HALTS, PAUSES, Halt, ready_step
from foreman.readiness import MergeState, Observation
from foreman.redaction import redact
from foreman.slices import batch
from foreman.stage_output import OPEN_REPLY_PREFIX, HumanPrompt
from foreman.state import DeliveryResult, DeliveryState

STATUS_MARKER = "<!-- foreman status -->"
# GitHub refuses a comment body over 65,536 characters. The run report is never cut, so the run's state above it is.
EVIDENCE_LIMIT = 16_000
OUTCOMES = {
    "answered": "Foreman answered on this issue.",
    "children_filed": "Foreman filed this issue's slices as child issues.",
    "merged": "The reviewed pull request merged.",
    "reverted": "The production check failed for the merge, so Foreman filed a Ready revert issue and a regression issue, and released no dependents.",
    "closed": "The pull request closed without merging.",
    "cancelled": "The run was cancelled.",
    "no_change": "The issue needed no code change.",
}


@dataclass(frozen=True)
class Status:
    """The issue's run label, or None before admission, and its status comment: the run's state, then the run report of
    an admitted run. Facts are validated values posted verbatim."""

    label: str | None
    text: str
    facts: list[str] = field(default_factory=list[str])
    report: str = ""
    ready_event_id: int | None = None
    halt: Halt | None = None


def running(
    stage: str, report: str = "", *, ready_event_id: int | None = None
) -> Status:
    return Status(
        DOING_LABEL,
        f"Foreman is running {stage}.",
        report=report,
        ready_event_id=ready_event_id,
    )


def refused(code: Halt, detail: str, *, resumed: bool) -> Status:
    """The runner's report of a refused start or resume, which keeps the current run label."""
    return Status(
        None,
        f"Foreman did not {'resume' if resumed else 'start'} this run ({code}).\n\n{detail}",
    )


def not_continued(
    failed: str,
    answer: str,
    refused_app: bool,
    held: Literal["halted", "gate"],
    current: Status,
) -> Status:
    """The runner's report of a wake whose read, or close of the PR, failed, above the run's state, which nothing changed.
    What it says next follows from the run's saved state, so a wake carries nothing from its delivery (rules.gates.continuation)."""
    fix = (
        "Fix the Foreman GitHub App's access to this repository."
        if refused_app
        else "No setting needs to change."
    )
    again = {
        "halted": "Post the stop again.",
        "gate": "Post the stop or the answer again.",
    }[held]
    report = f"Foreman did not continue this run (git_failed).\n\n{failed} failed because GitHub {answer}. {fix} {again}"
    return replace(current, text=f"{report}\n\n{current.text}")


WORKER_STEPS = frozenset(
    {
        "triage.route",
        "research.answer",
        "spec.draft",
        "spec.check",
        "implement.tests",
        "implement.edit",
        "verify.drive",
        "review.inspect",
        "implement.lane_wave",
    }
)
PREPARE_EFFECT = "Prepare reconciles the candidate before any worker call. Later repair calls use the remaining run budget."
LOCAL_EFFECT = "This step calls no worker."


def ready_action(result: DeliveryResult, code: Halt, step: str) -> str:
    effect = (
        PREPARE_EFFECT
        if step == "implement.prepare"
        else "This step can call a worker after its checks pass and while the run has budget left."
        if step in WORKER_STEPS
        else LOCAL_EFFECT
    )
    named = f"`{step}`"
    match code:
        case Halt.spec_cap:
            return (
                "Add Ready to start again at `spec.draft` with a fresh plan revision allowance. "
                "The draft calls a worker if the run has budget left. Foreman keeps every rejected plan digest."
            )
        case Halt.failed_check_cap:
            followup = {
                "implement.edit": "The repair calls a worker if the checkout reconciles and the run has budget left.",
                "implement.tests": "The acceptance-test writer can run if the checkout reconciles and the run has budget left.",
            }.get(step, PREPARE_EFFECT)
            return f"Add Ready to retry {named} with the saved failure evidence and a fresh failed-check allowance. {followup}"
        case Halt.review_cap:
            return (
                "Add Ready to run `review.route` with a fresh review round allowance. "
                "It sends the posted findings back to Implement without calling a reviewer. "
                "The builder repair uses the remaining run budget."
            )
        case Halt.skill_missing:
            if not result["run"].base_sha:
                return (
                    "Restore the required skill, then remove and add Ready to retry admission at `triage.admit`. "
                    "Foreman checks the configured skill pins before it calls a worker."
                )
            return (
                f"Add Ready to retry {named} with the saved skill version. Foreman checks the skill before it sends a worker call. "
                "If the skill is still missing, the retry stops here without a paid call."
            )
        case Halt.missing_slice:
            return (
                "Fix the issue's slice, then remove and add Ready. "
                "`triage.admit` rereads the issue and validates the slice without calling a worker."
            )
        case Halt.model_dependency_missing:
            return (
                f"Add Ready to retry {named}. Dispatch checks the installed model policy and the run's saved model evidence "
                "before it sends a worker call. If the dependency is still missing, the retry stops without a paid call."
            )
        case Halt.publication_model_missing:
            return (
                f"Add Ready to retry {named}. Foreman checks the saved builder model before publication without calling a worker. "
                "If the record still lacks the model, fix the cause, post `foreman stop`, wait for Done, then add Ready to start a new run."
            )
        case Halt.merged_unreviewed:
            merge = result.get("merge", MergeState())
            number = (
                f" #{Observation.model_validate(merge.observation).pr.number}"
                if merge.observation
                else ""
            )
            return (
                f"Adding Ready rereads PR{number} without calling a worker. The merge is final and this run stays Stopped. "
                f"A person must review the merged head {merge.observed_head} and decide whether to revert it."
            )
        case Halt.not_ready:
            return (
                "Fix the requirement above, then remove and add Ready. "
                "Foreman checks admission again before it calls any worker."
            )
        case Halt.worker_unavailable:
            return (
                f"Once a qualified worker is available, add Ready to retry {named}. "
                "Dispatch can make the blocked call under the remaining run budget."
            )
        case Halt.invalid_output:
            if step in WORKER_STEPS:
                effect = "A worker call gets its one repair turn and uses the remaining run budget."
            return f"Add Ready to retry {named}. {effect}"
        case Halt.dirty_worktree:
            return f"Restore the expected checkout, then add Ready to retry {named}. {effect}"
        case Halt.env_unavailable:
            return f"Fix the reported setup problem, then add Ready to retry {named}. {effect}"
        case Halt.git_failed:
            return f"Fix the reported Git or GitHub failure, then add Ready to retry {named}. {effect}"
        case Halt.review_not_posted:
            return (
                "Add Ready to retry `review.post`. Foreman checks the head and the posting marker before it posts "
                f"the saved review. {LOCAL_EFFECT}"
            )
        case Halt.merge_held:
            return "Clear the repository hold, then add Ready to retry `merge.arm`. This step rereads GitHub and calls no worker."
        case Halt.merge_not_armed | Halt.readiness_unavailable:
            return f"Add Ready to retry {named}. Foreman checks the saved PR and its current readiness. {LOCAL_EFFECT}"
        case Halt.budget_exceeded:
            start = result.get("start")
            if (
                start
                and batch(result)
                and reservation_with_known_charges(
                    start.max_tokens,
                    start.max_budget_usd,
                    result.get("attempts", [])[start.budget_attempt_offset :],
                    result.get("halt_detail", ""),
                )
            ):
                return f"Add Ready to the parent issue to start the next budget run at {named}. Dispatch can then make the blocked paid call."
            return (
                f"Raise each blocking cap named below, then add Ready to retry {named}. "
                "Dispatch can make the blocked paid call when enough allowance remains."
            )
        case Halt.publish_failed | Halt.publication_unreconciled:
            return f"Add Ready to retry {named}. Foreman checks for the existing write before it attempts another. {LOCAL_EFFECT}"
        case Halt.implementation_rejected:
            return f"Resolve the reported candidate problem, then add Ready to retry {named}. {effect}"
        case Halt.base_check_failed:
            return "Fix the failing base check, then add Ready to retry `implement.prepare`. Prepare reruns the check without calling a worker."
        case Halt.base_protected_changed:
            return ""
        case Halt.production_unconfirmed:
            return "Add Ready to retry `merge.confirm`. Foreman reruns the production check for the saved merge without calling a worker."
        case Halt.criterion_unverified:
            return (
                "After fixing a cause outside the pinned inputs, add Ready to retry `verify.drive`. "
                "It can call the verifier under the remaining run budget. If the fix changes the pinned skill, contract, or plan proof, "
                "post `foreman stop`, wait for Done, then add Ready to admit a new run."
            )


def status_of(
    result: DeliveryResult,
    stage: str | None,
    prompt: HumanPrompt | None,
    *,
    entry: str = "",
) -> Status | None:
    """The status a finished invocation leaves on the issue, or None when the issue stays unadmitted."""
    stop, detail = result["stop"], result.get("halt_detail", "")
    if stop in ("", "blocked"):
        return None  # An unfinished invocation keeps the stage's Doing, and an unadmitted issue keeps Ready.
    if (code := result.get("halt")) is not None:
        reason = Halt(code)
        last = next(iter(result.get("steps", [])[-1:]), "triage.admit")
        step = entry or ready_step(
            reason, last, lane=last == "implement.lane_wave", detail=detail
        )
        action = ready_action(result, reason, step)
        if (
            step == "implement.prepare"
            and (build := result.get("lane_build")) is not None
        ):
            affected = [
                f"Lane {lane} at {cursor.next.step}."
                for lane, cursor in build.cursors.items()
                if cursor.halt is not None and cursor.halt.code == reason
            ]
            detail = "\n".join([*affected, detail])
        label = STOPPED_LABEL if result["run"].base_sha else None
        summary = f"Foreman halted with {code}. {HALTS[reason].reason}"
        paragraphs = (
            (summary, detail, action)
            if reason == Halt.not_ready
            else (summary, action, detail)
        )
        return Status(label, "\n\n".join(filter(None, paragraphs)), halt=reason)
    if stop == "needs_human":
        # A pending question carries its reply line. A question saved without one shows its recorded text.
        question, facts = (
            (prompt.question, [prompt.reply] if prompt.revision else [])
            if prompt
            else (detail, [])
        )
        return Status(
            NEEDS_ANSWER_LABEL,
            f"Foreman needs an answer in {stage}.\n\n{question}",
            facts,
        )
    if stop in PAUSES:
        return Status(
            DOING_LABEL,
            f"Foreman is running {stage} and waits for GitHub to merge the pull request.\n\n{detail}",
        )
    outcome = OUTCOMES[stop]
    check = result.get("merge", MergeState()).production_check
    if stop == "merged" and check is not None and check.exit_code == 0:
        outcome += "\n\nForeman verified the change in production."
    return Status(DONE_LABEL, outcome)


def question_status(state: DeliveryState | DeliveryResult, plan: LanePlan) -> list[str]:
    questions = lane_questions(state, plan)
    if not questions:
        return []
    target = state["run"]
    source = f"https://github.com/{target.repo}/issues/{target.issue}"
    rows = [
        "### Running drawing questions",
        f"Approved drawing `{lane_drawing(state)}`.",
    ]
    for lane, child, prompt, answer in questions:
        owner = f"{lane} · #{child}" if child is not None else "Trace"
        rows += [
            f"**{owner} · {'Open' if answer is None else 'Answered'}**",
            redact(prompt.question),
        ]
        if answer is None:
            rows.append(prompt.reply)
        else:
            rows += [
                f"Ruling from the [parent issue]({source}) (`{prompt.answer_marker}`).",
                redact(answer),
            ]
    return rows


def _run_labels(forge: Forge, repo: str, number: int) -> list[str] | None:
    """The run labels the issue shows, as GitHub names them, or None when GitHub answers for another issue."""
    issue = forge.load_issue(repo, number)
    if (issue["repo"].lower(), issue["number"]) != (repo.lower(), number):
        return None
    return [name for name in issue["labels"] if run_label(name)]


def shows(forge: Forge, repo: str, number: int, label: str) -> bool:
    """The issue carries only this run label and one Foreman status comment."""
    labels = _run_labels(forge, repo, number)
    owned = owned_comments(forge, repo, number, STATUS_MARKER)
    return (
        labels is not None
        and [run_label(name) for name in labels] == [label]
        and len(owned) == 1
    )


def _has_open_reply(text: str, facts: Sequence[str]) -> bool:
    return any(
        line.startswith(OPEN_REPLY_PREFIX)
        for part in (text, *facts)
        for line in part.splitlines()
    )


def _notify_status(repo: str, number: int, status: Status, text: str) -> None:
    if status.label in (
        NEEDS_ANSWER_LABEL,
        STOPPED_LABEL,
        DONE_LABEL,
    ) or _has_open_reply(text, status.facts):
        notify_command(
            repo=repo,
            number=number,
            label=status.label,
            text=text,
            facts=status.facts,
            ready_event_id=status.ready_event_id,
            halt=status.halt,
        )


def notify_command(
    *,
    repo: str,
    number: int,
    label: str | None,
    text: str,
    facts: Sequence[str],
    ready_event_id: int | None = None,
    halt: Halt | None = None,
) -> None:
    command = os.environ.get("FOREMAN_NOTIFY_CMD", "").strip()
    if not command:
        return
    try:
        argv = shlex.split(command)
        if not argv:
            return
        payload = json.dumps(
            {
                "repo": repo,
                "issue": number,
                "url": f"https://github.com/{repo}/issues/{number}",
                "label": label,
                "text": text,
                "facts": list(facts),
                "ready_event_id": ready_event_id,
                "halt": halt,
            }
        )
        subprocess.run(
            argv,
            input=payload,
            text=True,
            encoding="utf-8",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        pass


def write_status(forge: Forge, repo: str, number: int, status: Status) -> None:
    """Converge the issue on the status, writing only what differs. Other labels stay."""
    if status.label is not None:
        if (labels := _run_labels(forge, repo, number)) is None:
            return
        add = [] if status.label in map(run_label, labels) else [status.label]
        remove = [name for name in labels if run_label(name) != status.label]
        if add:
            forge.ensure_label(repo, status.label, RUN_LABELS[status.label])
        if add or remove:
            forge.edit_labels(repo, number, add, remove)
    text = status.text
    if len(text) > EVIDENCE_LIMIT:
        text = f"{text[:EVIDENCE_LIMIT]}\n\nForeman cut this text at {EVIDENCE_LIMIT} characters."
    forge.upsert_comment(
        repo,
        number,
        text,
        [*status.facts, *filter(None, [status.report])],
        marker=STATUS_MARKER,
    )
    _notify_status(repo, number, status, text)
