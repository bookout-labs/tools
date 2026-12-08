"""Open or adopt the parent pull request at the checked head."""

import textwrap
from collections.abc import Callable
from html import escape
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING

from foreman.config import family
from foreman.finding import describe_weight
from foreman.github import ForgeError, PublishedPullRequest, reread_git
from foreman.github_http import observe_write
from foreman.outcomes import Halt, stopped
from foreman.pr_explanation import explanation, managed_section, replace_section
from foreman.proof import confirmed_proof
from foreman.redaction import redact
from foreman.slices import active
from foreman.spec_check import SpecHistory
from foreman.stage_output import ReviewState
from foreman.steps import hand_fixes
from foreman.workspace import (
    ImplementationRejected,
    Workspace,
    WorkspaceError,
    WorkState,
)

if TYPE_CHECKING:
    from foreman.state import DeliveryState, DeliveryUpdate
    from foreman.steps import StageRun


COAUTHOR_EMAILS = {
    "gpt": "noreply@openai.com",
    "claude": "noreply@anthropic.com",
    "grok": "noreply@x.ai",
    "gemini": "noreply@google.com",
}


def commit_message(state: "DeliveryState", model: str) -> str:
    title = redact(state["plan"].build_title(state["run"].request))
    subject = f"{state['run'].issue or '<issue>'}: {' '.join(title.split())}"
    return f"{textwrap.shorten(subject, width=72, placeholder='')}\n\nCo-Authored-By: {redact(model)} <{COAUTHOR_EMAILS[family(model)]}>"


def publish_pr(
    state: "DeliveryState",
    run: "StageRun",
    references: list[str],
    owned: Callable[[PublishedPullRequest | None], bool],
    read_pr: Callable[[], PublishedPullRequest | None],
) -> "DeliveryUpdate":
    assert "work" in state

    def stale(pr: PublishedPullRequest | None) -> bool:
        return pr is not None and owned(pr) and pr.headRefOid != head

    work, target = state["work"], state["run"]
    branch, base, head, repo = work.branch, work.base, work.head_sha, target.repo
    forge = run.forge
    try:
        pr = observe_write(read_pr, lagging=stale)
    except ForgeError as exc:
        return stopped(
            Halt.publication_unreconciled,
            f"The pull request could not be read ({exc}).",
        )
    section = explanation(state, run.workspace)
    opened = pr is None
    if pr is None:
        try:
            title = " ".join(redact(state["plan"].build_title(target.request)).split())
            # Only the references above carry GitHub issue-closing keywords.
            spec_notes = [
                escape(
                    redact(f"- {finding.summary} ({describe_weight(finding.weight)})")
                ).replace("#", "&#35;")
                for round in SpecHistory.model_validate(
                    state["plan"].spec_history
                ).rounds
                for finding in round.notes
            ]
            body = "\n".join(references)
            body += (
                "\n\n### Plan check notes\n\n" + "\n".join(spec_notes)
                if spec_notes
                else ""
            )
            forge.open_pull_request(
                repo, branch, base, title, replace_section(body, section)
            )
            error = None
        except ForgeError as exc:
            if exc.rejected:
                return stopped(Halt.publish_failed, str(exc))
            error = exc
        try:
            pr = (
                observe_write(
                    read_pr,
                    lagging=lambda seen: (
                        stale(seen)
                        or seen is None
                        or (owned(seen) and managed_section(seen.body) != section)
                    ),
                )
                if error is None
                else read_pr()
            )
        except ForgeError as exc:
            return stopped(
                Halt.publication_unreconciled,
                f"The pull request could not be observed after opening it ({error or exc}).",
            )
        if pr is None:
            if error is None:
                return stopped(
                    Halt.publication_unreconciled,
                    "GitHub accepted the pull request but does not show it yet.",
                )
            return stopped(Halt.publish_failed, str(error))
    if not owned(pr):
        return stopped(
            Halt.publish_failed,
            "The branch pull request does not match this run's repository, issue, branch and base. "
            "It is preserved.",
        )
    if pr.headRefOid != head:
        return stopped(
            Halt.publication_unreconciled,
            f"Pull request #{pr.number} does not show the checked head {head} yet.",
        )
    if managed_section(pr.body) == section:
        return {}
    if not opened:
        number = pr.number

        def confirmed(seen: PublishedPullRequest | None) -> bool:
            return (
                seen is not None
                and seen.number == number
                and owned(seen)
                and seen.headRefOid == head
                and managed_section(seen.body) == section
            )

        try:
            forge.update_pull_request_body(repo, pr, replace_section(pr.body, section))
        except ForgeError as exc:
            if exc.rejected:
                return stopped(Halt.publish_failed, str(exc))
        try:
            if confirmed(
                observe_write(read_pr, lagging=lambda seen: not confirmed(seen))
            ):
                return {}
        except ForgeError:
            pass
    return stopped(
        Halt.publication_unreconciled,
        f"GitHub did not confirm the explanation for pull request #{pr.number} at {head}.",
    )


def push_branch(
    workspace: Workspace,
    repo: str,
    branch: str,
    remote: str | None,
    head: str,
    *,
    confirm: bool,
) -> "DeliveryUpdate":
    if remote != head:
        try:
            workspace.push(branch, repo)
        except WorkspaceError as exc:
            try:
                remote = reread_git(
                    lambda: workspace.remote_head(branch),
                    lagging=(lambda sha: sha != head)
                    if isinstance(exc.__cause__, TimeoutExpired)
                    else None,
                )
            except WorkspaceError:
                return stopped(
                    Halt.publication_unreconciled,
                    f"The push failed ({exc}) and the remote branch could not be read.",
                )
            if remote != head:
                return stopped(Halt.publish_failed, str(exc))
    if confirm and remote != head:
        try:
            remote = reread_git(
                lambda: workspace.remote_head(branch), lagging=lambda sha: sha != head
            )
        except WorkspaceError as exc:
            return stopped(
                Halt.publication_unreconciled,
                f"GitHub could not confirm the checked head {head} ({exc}).",
            )
        if remote != head:
            return stopped(
                Halt.publication_unreconciled,
                f"GitHub does not show the checked head {head}.",
            )
    return {}


def publish_delivery(state: "DeliveryState", run: "StageRun") -> "DeliveryUpdate":
    assert "work" in state
    work, checks, target = state["work"], state["checks"], state["run"]
    branch, base, head, repo = work.branch, work.base, work.head_sha, target.repo
    assert head
    workspace, forge = run.workspace, run.forge

    references = [
        f"Closes #{issue}"
        for issue in [target.issue or "<issue>", *state["plan"].batch_issues]
    ]

    def owned(pr: PublishedPullRequest | None) -> bool:
        return (
            pr is not None
            and pr.state == "OPEN"
            and not pr.isCrossRepository
            and pr.headRefName == branch
            and pr.baseRefName == base
            and all(reference in pr.body.splitlines() for reference in references)
        )

    def read_pr() -> PublishedPullRequest | None:
        return forge.pull_request_for(repo, branch)

    try:
        local = workspace.inspect()
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    if not local.clean or local.branch != branch or local.head != head:
        return stopped(
            Halt.dirty_worktree,
            f"The checkout differs from the checked commit {head} on {branch}. It is preserved.",
        )
    if checks.verified_head != head:
        return stopped(
            Halt.publish_failed,
            "Restore the clean delivery branch at its checked commit before publishing.",
        )
    try:
        # A write from an interrupted attempt may have landed, so an unreadable observation stays unresolved.
        child = active(workspace, state)
        if child:
            confirmed_proof(
                child, workspace.tree(head), checks.slice_proofs, state["plan"]
            )
        remote = reread_git(lambda: workspace.remote_head(branch))
        integration = "lane_build" in state and not work.published_head
        if (child or integration) and remote not in {head, work.published_head}:
            return stopped(
                Halt.publish_failed,
                f"The remote branch is at {remote}, outside the confirmed slice prefix. It is preserved.",
            )
        # The attempt parent and its ancestors fast-forward. Any other remote head moved.
        moved = (
            remote is not None
            and remote not in {work.attempt_head, head}
            and not workspace.contains_commit(head, remote)
        )
        pr = read_pr() if moved else None
    except ImplementationRejected as exc:
        return stopped(Halt.publish_failed, str(exc))
    except (WorkspaceError, ForgeError) as exc:
        return stopped(
            Halt.publication_unreconciled,
            f"The remote branch or pull request could not be read ({exc}).",
        )
    if moved:
        if not owned(pr) or pr is None or pr.headRefOid != remote:
            return stopped(
                Halt.publish_failed,
                f"The remote branch moved to {remote}, which this run does not own. "
                "It is preserved and never force-pushed.",
            )
        # Someone advanced the owned PR. Start a new attempt on its head without prior check or review authority.
        try:
            merge = hand_fixes(state.get("merge"), forge, repo, head, pr.headRefOid)
            workspace.uncommit(work.attempt_head)
        except (WorkspaceError, ForgeError) as exc:
            return stopped(Halt.git_failed, str(exc))
        review = state["review"]
        return {
            "work": work.moved_to(remote),
            "checks": checks.for_attempt(),
            "merge": merge,
            "review": ReviewState(
                review_findings=review.review_findings,
                settled_rulings=review.settled_rulings,
                review_run_id=review.review_run_id,
            ),
        }
    if failure := push_branch(
        workspace, repo, branch, remote, head, confirm=child is not None or integration
    ):
        return failure
    if child and child != state["plan"].batch_issues[-1]:
        return {"work": WorkState(branch=branch, base=base, published_head=head)}
    result = publish_pr(state, run, references, owned, read_pr)
    if child or not result:
        result["work"] = work.model_copy(update={"published_head": head})
    return result
