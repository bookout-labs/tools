"""Open or adopt the parent pull request at the checked head."""

from collections.abc import Callable
from html import escape
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING

from foreman.finding import describe_weight
from foreman.github import ForgeError, PublishedPullRequest, reread_git
from foreman.github_http import observe_write
from foreman.outcomes import Halt, stopped
from foreman.pr_explanation import explanation, managed_section, replace_section
from foreman.redaction import redact
from foreman.spec_check import SpecHistory
from foreman.workspace import Workspace, WorkspaceError

if TYPE_CHECKING:
    from foreman.state import DeliveryState, DeliveryUpdate
    from foreman.steps import StageRun


def publish_pr(state: "DeliveryState", run: "StageRun", references: list[str],
               owned: Callable[[PublishedPullRequest | None], bool],
               read_pr: Callable[[], PublishedPullRequest | None]) -> "DeliveryUpdate":
    assert "work" in state
    def stale(pr: PublishedPullRequest | None) -> bool:
        return pr is not None and owned(pr) and pr.headRefOid != head

    work, target = state["work"], state["run"]
    branch, base, head, repo = work.branch, work.base, work.head_sha, target.repo
    forge = run.forge
    try:
        pr = observe_write(read_pr, lagging=stale)
    except ForgeError as exc:
        return stopped(Halt.publication_unreconciled, f"The pull request could not be read ({exc}).")
    section = explanation(state, run.workspace)
    opened = pr is None
    if pr is None:
        try:
            title = " ".join(redact(state["plan"].build_title(target.request)).split())
            # Only the references above carry GitHub issue-closing keywords.
            spec_notes = [escape(redact(f"- {finding.summary} ({describe_weight(finding.weight)})")).replace("#", "&#35;")
                      for round in SpecHistory.model_validate(state["plan"].spec_history).rounds for finding in round.notes]
            body = "\n".join(references)
            body += "\n\n### Plan check notes\n\n" + "\n".join(spec_notes) if spec_notes else ""
            forge.open_pull_request(repo, branch, base, title, replace_section(body, section))
            error = None
        except ForgeError as exc:
            if exc.rejected:
                return stopped(Halt.publish_failed, str(exc))
            error = exc
        try:
            pr = (observe_write(read_pr, lagging=lambda seen: stale(seen) or seen is None
                                or (owned(seen) and managed_section(seen.body) != section))
                  if error is None else read_pr())
        except ForgeError as exc:
            return stopped(Halt.publication_unreconciled, f"The pull request could not be observed after opening it ({error or exc}).")
        if pr is None:
            if error is None:
                return stopped(Halt.publication_unreconciled, "GitHub accepted the pull request but does not show it yet.")
            return stopped(Halt.publish_failed, str(error))
    if not owned(pr):
        return stopped(Halt.publish_failed, "The branch pull request does not match this run's repository, issue, branch and base. "
                       "It is preserved.")
    if pr.headRefOid != head:
        return stopped(Halt.publication_unreconciled, f"Pull request #{pr.number} does not show the checked head {head} yet.")
    if managed_section(pr.body) == section:
        return {}
    if not opened:
        number = pr.number

        def confirmed(seen: PublishedPullRequest | None) -> bool:
            return (seen is not None and seen.number == number and owned(seen) and seen.headRefOid == head
                    and managed_section(seen.body) == section)

        try:
            forge.update_pull_request_body(repo, pr, replace_section(pr.body, section))
        except ForgeError as exc:
            if exc.rejected:
                return stopped(Halt.publish_failed, str(exc))
        try:
            if confirmed(observe_write(read_pr, lagging=lambda seen: not confirmed(seen))):
                return {}
        except ForgeError:
            pass
    return stopped(Halt.publication_unreconciled, f"GitHub did not confirm the explanation for pull request #{pr.number} at {head}.")


def push_branch(workspace: Workspace, repo: str, branch: str, remote: str | None, head: str, *, confirm: bool) -> "DeliveryUpdate":
    if remote != head:
        try:
            workspace.push(branch, repo)
        except WorkspaceError as exc:
            try:
                remote = reread_git(lambda: workspace.remote_head(branch),
                                lagging=(lambda sha: sha != head) if isinstance(exc.__cause__, TimeoutExpired) else None)
            except WorkspaceError:
                return stopped(Halt.publication_unreconciled, f"The push failed ({exc}) and the remote branch could not be read.")
            if remote != head:
                return stopped(Halt.publish_failed, str(exc))
    if confirm and remote != head:
        try:
            remote = reread_git(lambda: workspace.remote_head(branch), lagging=lambda sha: sha != head)
        except WorkspaceError as exc:
            return stopped(Halt.publication_unreconciled, f"GitHub could not confirm the checked head {head} ({exc}).")
        if remote != head:
            return stopped(Halt.publication_unreconciled, f"GitHub does not show the checked head {head}.")
    return {}
