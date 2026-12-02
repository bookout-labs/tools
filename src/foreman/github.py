"""GitHub operations for delivery runs."""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable, Iterator, Sequence
from itertools import chain
from time import sleep
from typing import (
    TYPE_CHECKING,
    Generic,
    Literal,
    NotRequired,
    Protocol,
    TypeVar,
    runtime_checkable,
)
from urllib.parse import quote

import httpx
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PositiveInt,
    RootModel,
    TypeAdapter,
    ValidationError,
    with_config,
)
from typing_extensions import TypedDict

from foreman.credentials import (
    CredentialFailure,
    NotInstalled,
    Subscription,
    Unanswered,
    credentials,
    failure,
)
from foreman.github_http import (
    CommandFailed as CommandFailed,
)
from foreman.github_http import (
    CommandTimedOut as CommandTimedOut,
)
from foreman.github_http import (
    ForgeError as ForgeError,
)
from foreman.github_http import (
    observe_write,
    request,
    response_error,
    retry_read,
    retry_write,
)
from foreman.readiness import (
    AutoMergeRequest,
    BranchPolicy,
    CheckEvidence,
    CheckPages,
    Commit,
    MergeReceipt,
    Observation,
    Outcome,
    PullRequestState,
    PullSnapshot,
    QueueEntry,
    QueuePolicy,
    QueueSnapshot,
    Rules,
    StatusPages,
)
from foreman.redaction import redact

if TYPE_CHECKING:
    from foreman.stage_output import StoredSlice
from foreman.workspace import WorkspaceError, WorktreeInspectionFailed, commit_sha

BOT_LOGIN = "bookout-labs-foreman[bot]"
ISSUE_BODY_LIMIT = 65_536  # GitHub's limit for both issue bodies and comments.
MERGE_HOLD_VARIABLE = "FOREMAN_MERGE_HOLD"
# A Ready label event starts an issue run, so Spec releases the children it files by adding it.
READY_LABEL = "Ready"
SLICE_LABEL, SMOKE_LABEL = "slice", "smoke"
# The run labels, one at a time on an issue: the run's checkpoint decides, and a label never grants authority.
DOING_LABEL, NEEDS_ANSWER_LABEL, STOPPED_LABEL, DONE_LABEL = (
    "Doing",
    "Needs answer",
    "Stopped",
    "Done",
)
# Foreman's one comment on a pull request it closes.
CLOSE_MARKER = "<!-- foreman close -->"
_PLAN_MARKER = "<!-- foreman plan -->"
RUN_LABELS: dict[str, str] = {
    READY_LABEL: "0e8a16",
    DOING_LABEL: "1d76db",
    NEEDS_ANSWER_LABEL: "d93f0b",
    STOPPED_LABEL: "b60205",
    DONE_LABEL: "5319e7",
}


def run_label(name: str) -> str | None:
    """The run label a live label name is. GitHub matches label names case-insensitively and keeps an existing label's case."""
    return next(
        (label for label in RUN_LABELS if label.casefold() == name.casefold()), None
    )


Model = TypeVar("Model", bound=BaseModel)
ReadResult = TypeVar("ReadResult")


# Whether the App is installed on a repository, or this host has no App to act as.
AppInstallation = Literal["installed", "not_installed", "unconfigured"]
# GitHub's base role for a login on a repository. It reports maintain as write and triage as read.
Permission = Literal["admin", "write", "read", "none"]


class MergeNotArmed(ForgeError):
    pass


class HandoffChanged(MergeNotArmed):
    pass


class ReviewMoved(ForgeError):
    def __init__(self, head: str | None = None):
        super().__init__("The pull request changed during review.")
        self.head = head


class QueueRejected(MergeNotArmed):
    pass


class VariablesUnreadable(ForgeError):
    pass


class PublicationReadFailed(ForgeError):
    """A preflight read failed before the publication could send a write."""


NO_RESPONSE = re.compile(
    r"\b(?:timeout|timed out|connection (?:reset|refused)|could not resolve host|"
    r"network is unreachable|unexpected eof|no such host|eof|"
    r"unexpected HTML response|invalid character '<' looking for beginning of value)\b",
    re.I,
)


class GitRead(Protocol):
    def __call__(
        self,
        read: Callable[[], ReadResult],
        /,
        *,
        lagging: Callable[[ReadResult], bool] | None = None,
    ) -> ReadResult: ...


def reread_git(
    read: Callable[[], ReadResult],
    *,
    lagging: Callable[[ReadResult], bool] | None = None,
    wait: Callable[[float], None] | None = None,
) -> ReadResult:
    """Keep Git transport readback behavior for a failed or unconfirmed Git command."""
    first = None
    try:
        first = read()
    except WorkspaceError as exc:
        if isinstance(exc, WorktreeInspectionFailed) and exc.status is not None:
            if exc.status < 500 or exc.rate_limited:
                raise
        elif (
            not isinstance(exc.__cause__, subprocess.TimeoutExpired)
            and NO_RESPONSE.search(str(exc)) is None
        ):
            raise
    else:
        if lagging is None or not lagging(first):
            return first
    (wait or sleep)(30)
    second = read()
    # An empty readback cannot erase evidence that a PR already exists.
    return first if second is None and first is not None else second


class PullRequestStatus(BaseModel, strict=True):
    state: PullRequestState


class RepositoryDefaultBranch(BaseModel, strict=True):
    default_branch: str


@with_config(ConfigDict(extra="forbid"))
class AutoMergeRequestRecord(TypedDict):
    enabledAt: NotRequired[str | None]
    mergeMethod: Literal["MERGE", "REBASE", "SQUASH"]


@with_config(ConfigDict(extra="forbid"))
class PullRequestRecord(TypedDict):
    state: PullRequestState
    number: PositiveInt
    headRefOid: str
    headRefName: str
    baseRefName: str
    isCrossRepository: bool
    baseRefOid: str
    autoMergeRequest: AutoMergeRequestRecord | None


class PullRequest(PullRequestStatus):
    number: PositiveInt
    headRefOid: str
    headRefName: str
    baseRefName: str
    isCrossRepository: bool = False
    baseRefOid: str
    autoMergeRequest: AutoMergeRequest | None


class PublishedPullRequest(PullRequest):
    body: str


class BranchPullRequest(PublishedPullRequest):
    headRepositoryOwner: RepositoryOwner | None


class BranchPullRequests(RootModel[list[BranchPullRequest]]):
    pass


PR_FIELDS = """number state headRefOid headRefName baseRefName baseRefOid isCrossRepository body
               autoMergeRequest { enabledAt mergeMethod }"""


class IssueLabel(BaseModel, strict=True):
    name: str


class RepositoryOwner(BaseModel, strict=True):
    login: str


class IssueView(BaseModel, strict=True):
    number: PositiveInt
    repository_url: str
    title: str
    body: str | None
    labels: list[IssueLabel]
    user: RepositoryOwner
    pull_request: JsonValue = None


class RepositoryReference(BaseModel, strict=True):
    name: str
    owner: RepositoryOwner


class CreatedIssue(BaseModel, strict=True):
    number: PositiveInt


class SmokeIssue(BaseModel, strict=True):
    state: Literal["open", "closed"]
    number: PositiveInt
    body: str | None
    repository_url: str
    labels: list[IssueLabel]
    user: RepositoryOwner | None
    pull_request: JsonValue = None


class SmokeIssuePages(RootModel[list[list[SmokeIssue]]], strict=True):
    pass


class SmokePageInfo(BaseModel, strict=True):
    hasNextPage: bool
    endCursor: str | None


class SmokeConnection(BaseModel, Generic[Model], strict=True):
    nodes: list[Model]
    pageInfo: SmokePageInfo


class SmokeLinkedIssue(BaseModel, strict=True):
    number: PositiveInt
    repository: RepositoryReference


class SmokeOpenPull(BaseModel, strict=True):
    number: PositiveInt
    closingIssuesReferences: SmokeConnection[SmokeLinkedIssue]
    autoMergeRequest: AutoMergeRequest | None
    mergeQueueEntry: QueueEntry | None


class ItemState(BaseModel, strict=True):
    state: Literal["open", "closed"]


class IssueComment(BaseModel, strict=True):
    id: PositiveInt | None = None
    body: str | None
    user: RepositoryOwner | None = None
    created_at: AwareDatetime | None = None


class PostedComment(BaseModel, strict=True):
    id: PositiveInt | None = None


class EventLabel(BaseModel, strict=True):
    name: str


class IssueEvent(BaseModel, strict=True):
    id: PositiveInt | None = None
    event: str
    created_at: AwareDatetime
    label: EventLabel | None = None


class IssueEventPages(RootModel[list[list[IssueEvent]]], strict=True):
    pass


class RepositoryIssue(BaseModel, strict=True):
    number: PositiveInt
    body: str | None
    pull_request: JsonValue = None


class OpenIssuePages(RootModel[list[list[RepositoryIssue]]], strict=True):
    pass


class IssueCommentPages(RootModel[list[list[IssueComment]]], strict=True):
    pass


class ActionsVariable(BaseModel, strict=True):
    name: str
    value: str


class ActionsVariables(BaseModel, strict=True):
    variables: list[ActionsVariable]


class GraphQLError(BaseModel):
    type: str | None = None


class GraphQLResponse(BaseModel):
    data: JsonValue = None
    errors: tuple[GraphQLError, ...] = ()


class LabelledItem(BaseModel, strict=True):
    labels: list[IssueLabel]


class IssueIdentity(BaseModel, strict=True):
    id: PositiveInt


class IssueBlocker(BaseModel, strict=True):
    number: PositiveInt
    title: str
    repository_url: str
    html_url: str
    state: Literal["open", "closed"]

    def in_repo(self, repo: str) -> bool:
        return self.repo.lower() == repo.lower()

    @property
    def repo(self) -> str:
        return self.repository_url.removeprefix("https://api.github.com/repos/")


class BlockerPages(RootModel[list[list[IssueBlocker]]]):
    pass


class LinkedIssue(IssueBlocker):
    id: PositiveInt


class LinkedIssuePages(RootModel[list[list[LinkedIssue]]], strict=True):
    pass


class Issue(TypedDict):
    repo: str
    number: int
    title: str
    body: str
    labels: list[str]
    # The login that filed the issue, so admission accepts a revert slice only from the App (TR8).
    author: str


class ReviewComment(TypedDict):
    path: str
    line: int
    side: Literal["RIGHT"]
    body: str


class ReviewReceipt(TypedDict):
    id: int
    state: Literal["COMMENTED"]
    commit_id: str


class PullApproval(BaseModel, strict=True):
    headRefOid: str
    baseRefOid: str
    state: Literal["OPEN", "CLOSED", "MERGED"]
    reviewDecision: Literal["APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"] | None


class PostedReview(BaseModel, strict=True):
    id: PositiveInt
    state: str
    commit_id: str
    body: str

    def receipt(self, head: str) -> ReviewReceipt:
        if self.state != "COMMENTED" or self.commit_id.lower() != head.lower():
            raise ForgeError(
                "Review receipt does not match the submitted COMMENT at the verified head."
            )
        return {"id": self.id, "state": "COMMENTED", "commit_id": self.commit_id}


class ListedReview(BaseModel, strict=True):
    id: PositiveInt
    state: str
    commit_id: str | None
    body: str


class ReviewPages(RootModel[list[list[ListedReview]]]):
    pass


def queue_receipt(
    snapshot: QueueSnapshot,
    repo: str,
    number: int,
    head: str,
    base: str,
    base_ref: str,
    policy: QueuePolicy,
) -> MergeReceipt | None:
    if (
        snapshot.number != number
        or snapshot.headRefOid.lower() != head.lower()
        or snapshot.baseRefOid.lower() != base.lower()
        or snapshot.baseRefName != base_ref
        or snapshot.state == "CLOSED"
        or snapshot.isDraft
    ):
        raise HandoffChanged(
            "PR changed during merge handoff. Renew readiness, verification and review."
        )
    if snapshot.state == "MERGED":
        identity, status = f"merged:{head}", "MERGED"
    elif (entry := snapshot.mergeQueueEntry) is not None:
        if entry.state == "UNMERGEABLE":
            raise QueueRejected(
                f"Queue rejected receipt {entry.id}: UNMERGEABLE. Repair and resume."
            )
        identity, status = entry.id, entry.state
    elif (request := snapshot.autoMergeRequest) is not None and request.enabledAt:
        identity, status = request.enabledAt, "AUTO_MERGE_ENABLED"
    else:
        return None
    return MergeReceipt(
        repo=repo,
        pr=number,
        source_head=head,
        base=snapshot.baseRefOid,
        base_ref=base_ref,
        method=policy.merge_method,
        queue_policy=policy,
        identity=identity,
        status=status,
    )


class QueuedPullRequest(BaseModel, strict=True):
    id: str
    state: Literal["OPEN", "CLOSED", "MERGED"]
    mergeQueueEntry: QueueEntry | None


class RepositoryPermission(BaseModel, strict=True):
    permission: Permission


@runtime_checkable
class ReadyEvents(Protocol):
    def ready_event_id(self, repo: str, number: int) -> int | None: ...


class Forge(Protocol):
    def default_branch(self, repo: str) -> str: ...
    def open_pull_request(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> None: ...
    def update_pull_request_body(
        self, repo: str, pull: PublishedPullRequest, body: str
    ) -> None: ...
    def pull_request_for(
        self, repo: str, branch: str
    ) -> PublishedPullRequest | None: ...
    def close_pull_request(self, repo: str, number: int, comment: str) -> None: ...
    def load_issue(self, repo: str, number: int, *, retry: bool = True) -> Issue: ...
    def marked_issues(self, repo: str, marker: str) -> list[int]: ...
    def sub_issues(self, repo: str, number: int) -> list[LinkedIssue]: ...
    def parent_issue(self, repo: str, number: int) -> LinkedIssue | None: ...
    def add_sub_issue(self, repo: str, number: int, child: int) -> None: ...
    def update_issue_body(self, repo: str, number: int, body: str) -> None: ...
    def issue_comment_records(self, repo: str, number: int) -> list[IssueComment]: ...
    def ready_labeled_at(self, repo: str, number: int) -> AwareDatetime | None: ...
    def comment_issue(
        self,
        repo: str,
        number: int,
        text: str,
        *,
        marker: str,
        facts: Sequence[str] = (),
        existing: IssueComment | None = None,
    ) -> int | None: ...
    def upsert_comment(
        self, repo: str, number: int, text: str, facts: list[str], *, marker: str
    ) -> int | None: ...
    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str],
        *,
        marker: str,
        child: StoredSlice | None = None,
    ) -> int: ...
    def add_blocker(self, repo: str, number: int, blocker: int) -> None: ...
    def blockers(self, repo: str, number: int) -> list[IssueBlocker]: ...
    def blocking(self, repo: str, number: int) -> list[IssueBlocker]: ...
    def descends(self, repo: str, ancestor: str, head: str) -> bool: ...
    def foreign_commits(
        self, repo: str, ancestor: str, head: str
    ) -> list[tuple[str, str]]: ...
    def ensure_label(self, repo: str, name: str, color: str) -> None: ...
    def edit_labels(
        self, repo: str, number: int, add: list[str], remove: list[str]
    ) -> None: ...
    def review_target(
        self, repo: str, issue: int, branch: str, sha: str
    ) -> PullRequest: ...
    def post_review(
        self,
        repo: str,
        target: PullRequest,
        body: str,
        comments: list[ReviewComment],
        *,
        marker: str,
    ) -> ReviewReceipt: ...
    def readiness(
        self,
        repo: str,
        issue: int,
        branch: str,
        sha: str,
        *,
        merged_pr: int | None = None,
    ) -> Observation: ...
    def approved_for_merge(
        self, repo: str, number: int, head: str, base: str
    ) -> bool: ...
    def reconcile_merge(self, receipt: MergeReceipt) -> MergeReceipt: ...
    def variables(self, repo: str) -> dict[str, str]: ...
    def app_installation(self, repo: str) -> AppInstallation: ...
    def app_subscription(self, repo: str) -> Subscription: ...
    def permission(self, repo: str, login: str) -> Permission | None: ...
    def has_label(self, repo: str, name: str) -> bool: ...
    def merge_queue(self, repo: str, branch: str) -> QueuePolicy | None: ...
    def arm_auto_merge(
        self, repo: str, issue: int, branch: str, sha: str, observation: Observation
    ) -> MergeReceipt | None: ...


def owned_comments(
    forge: Forge, repo: str, number: int, marker: str
) -> list[IssueComment]:
    return [
        comment
        for comment in forge.issue_comment_records(repo, number)
        if comment.user is not None
        and comment.user.login.casefold() == BOT_LOGIN.casefold()
        and (comment.body or "").endswith(marker)
    ]


def find_or_create_issue(
    forge: Forge,
    repo: str,
    title: str,
    body: str,
    labels: list[str],
    *,
    marker: str,
    child: StoredSlice | None = None,
) -> list[int]:
    def observe() -> list[int]:
        return forge.marked_issues(repo, marker)

    if found := observe():
        return found
    try:
        # The list can lag creation. The caller can confirm the returned issue by number.
        return [
            forge.create_issue(repo, title, body, labels, marker=marker, child=child)
        ]
    except ForgeError as exc:
        if exc.rejected:
            raise
        return observe()


def merge_queue_policy(rules: Rules) -> QueuePolicy | None:
    """The one merge queue policy GitHub's rules apply to a branch, or None when there is none or more than one."""
    policies = [rule.parameters for rule in rules.root if rule.type == "merge_queue"]
    if len(policies) != 1 or policies[0].merge_method is None:
        return None
    return QueuePolicy(
        merge_method=policies[0].merge_method,
        grouping_strategy=policies[0].grouping_strategy,
    )


def pull_request_payload(head: str, base: str, title: str, body: str) -> dict[str, str]:
    return {
        "head": redact(head),
        "base": redact(base),
        "title": redact(" ".join(title.split())),
        "body": redact(body, credentials_only=True),
    }


ARM_QUERY = """mutation enablePullRequestAutoMerge($id:ID!, $head:GitObjectID!) {
  enablePullRequestAutoMerge(input:{pullRequestId:$id, expectedHeadOid:$head}) { clientMutationId }
}"""


def merge_command(pull_request_id: str, head: str) -> list[str]:
    return [
        "POST",
        "/graphql",
        json.dumps(
            {"query": ARM_QUERY, "variables": {"id": pull_request_id, "head": head}}
        ),
    ]


def redact_slice(child: StoredSlice) -> StoredSlice:
    return child.model_copy(
        update={
            "title": redact(child.title),
            "criteria": [
                criterion.model_copy(
                    update={
                        "text": redact(criterion.text),
                        "proof": criterion.proof.model_copy(
                            update={
                                "not_drivable": redact(criterion.proof.not_drivable)
                            }
                        )
                        if criterion.proof.kind == "drive"
                        and criterion.proof.not_drivable
                        else criterion.proof,
                    }
                )
                for criterion in child.criteria
            ],
            "non_goals": [redact(goal) for goal in child.non_goals],
            "removed_tests": [
                test.model_copy(
                    update={"test": redact(test.test), "reason": redact(test.reason)}
                )
                for test in child.removed_tests
            ],
            "files": [redact(path) for path in child.files],
            "depends_on": [redact(title) for title in child.depends_on],
            **(
                {
                    "settled_rulings": [
                        ruling.model_copy(update={"text": redact(ruling.text)})
                        for ruling in child.settled_rulings
                    ]
                }
                if child.settled_rulings
                else {}
            ),
        }
    )


# True for a confirmed prerequisite, False for an unconfirmed run, and None for an issue without a run.
ProductionConfirmation = Callable[[str, int, int | None], bool | None]


def unmet_prerequisites(
    forge: Forge,
    repo: str,
    blockers: list[IssueBlocker],
    item: StoredSlice | None,
    production_confirmation: ProductionConfirmation,
) -> str:
    """Foreman-owned prerequisites need a production receipt. Other issues need GitHub closure."""
    if item is not None:
        local, planned = (
            {blocker.number for blocker in blockers if blocker.in_repo(repo)},
            item.blocker_numbers,
        )
        if len(planned) != len(item.depends_on) or not set(planned) <= local:
            return "Planned blocker links are missing."
    for blocker in blockers:
        confirmed = production_confirmation(blocker.repo, blocker.number, None)
        if confirmed is None:
            prerequisite = forge.load_issue(blocker.repo, blocker.number)
            if is_batch_child(prerequisite["author"], prerequisite["body"]):
                parent = forge.parent_issue(blocker.repo, blocker.number)
                confirmed = (
                    parent is not None
                    and parent.in_repo(blocker.repo)
                    and production_confirmation(
                        blocker.repo, parent.number, blocker.number
                    )
                    is True
                )
        if confirmed is False:
            return f"Waiting for {blocker.html_url} to confirm its merge in production."
        if confirmed is None and blocker.state == "open":
            return "Open blockers: " + blocker.html_url
    return ""


def human_comment_records(
    forge: Forge, login: str, repo: str, issue: int
) -> list[IssueComment]:
    """Comments the configured human posted on the issue, which the coordinator relays under their identity."""
    expected = login.strip().casefold()
    assert expected, "A run reads human comments only under its configured login."
    return [
        comment
        for comment in forge.issue_comment_records(repo, issue)
        if comment.user is not None and comment.user.login.casefold() == expected
    ]


def human_comments(forge: Forge, login: str, repo: str, issue: int) -> list[str]:
    return [
        (comment.body or "").strip()
        for comment in human_comment_records(forge, login, repo, issue)
    ]


def status_body(text: str, facts: Sequence[str], marker: str) -> str:
    """Foreman's status comment. The text is redacted, while facts keep validated SHAs, which full redaction would wipe."""
    return marked(
        "\n\n".join(
            part
            for part in (
                redact(text),
                *(redact(fact, credentials_only=True) for fact in facts),
            )
            if part
        ),
        marker,
    )


def marked(content: str, marker: str) -> str:
    """Foreman's marker follows the content verbatim. Redaction would rewrite a digest, and the marker could not be found again."""
    return "\n\n".join(part for part in (content, marker) if part)


def post_plan_comment(
    forge: Forge, repo: str, issue: int, text: str, chart: str
) -> None:
    body = marked(chart, text)
    if len(status_body(body, (), _PLAN_MARKER)) > ISSUE_BODY_LIMIT:
        if not chart or len(status_body(chart, (), _PLAN_MARKER)) > ISSUE_BODY_LIMIT:
            logging.getLogger(__name__).warning(
                "Foreman plan for issue #%d exceeds GitHub's comment limit.", issue
            )
            return
        body = chart
    try:
        existing = next(iter(owned_comments(forge, repo, issue, _PLAN_MARKER)), None)
        forge.comment_issue(repo, issue, body, marker=_PLAN_MARKER, existing=existing)
    except ForgeError:
        logging.getLogger(__name__).warning(
            "GitHub could not confirm the Foreman plan comment for issue #%d.", issue
        )


BATCH_CHILD = "<!-- foreman batch child -->"


def is_batch_child(author: object, body: object) -> bool:
    return (
        isinstance(author, str)
        and author.casefold() == BOT_LOGIN.casefold()
        and isinstance(body, str)
        and BATCH_CHILD in body.splitlines()
    )


_STATECHART = re.compile(
    r"\r?\n\r?\n(```mermaid[ \t]*\r?\n"
    r"(?:---[ \t]*\r?\n(?:(?!^---[ \t]*\r?$|^```)[^\n]*\n)*^---[ \t]*\r?\n)?"
    r"stateDiagram-v2[ \t]*\r?\n(?:(?!^```)[^\n]*\n)*^```[ \t]*)\Z",
    re.MULTILINE,
)


def split_slice_statechart(child: StoredSlice) -> tuple[StoredSlice, str]:
    """Take the display-only chart from the final criterion without changing the checked slice."""
    criterion = child.criteria[-1]
    chart = _STATECHART.search(criterion.text) if child.stateful else None
    if chart is None:
        return child, ""
    text = criterion.text[: chart.start()].rstrip()
    return child.model_copy(
        update={
            "criteria": [
                *child.criteria[:-1],
                criterion.model_copy(update={"text": text}),
            ]
        }
    ), redact(chart[1])


def render_slice_body(prose: str, child: StoredSlice) -> str:
    child, chart = split_slice_statechart(child)
    child = redact_slice(child)
    criteria = "\n".join(
        f"{number}. {criterion.text} Proof: {criterion.proof.kind}"
        + (
            f", not drivable: {criterion.proof.not_drivable}"
            if criterion.proof.kind == "drive" and criterion.proof.not_drivable
            else "."
        )
        for number, criterion in enumerate(child.criteria, 1)
    )
    non_goals = "\n".join(f"- {goal}" for goal in child.non_goals) or "None"
    removed = (
        "\n".join(f"- {test.test}: {test.reason}" for test in child.removed_tests)
        or "None"
    )
    dependencies = "\n".join(f"- {title}" for title in child.depends_on) or "None"
    stored = child.model_dump(exclude_unset=True)
    if child.work_kind is not None:
        stored["work_kind"] = child.work_kind
    summary = (
        f"Acceptance criteria:\n{criteria}\n\nNon-goals:\n{non_goals}\n\nRemoved or renamed tests:\n{removed}"
        f"\n\nDependencies:\n{dependencies}"
    )
    record = f"```json\n{json.dumps(stored, indent=2)}\n```"
    body = marked(marked(prose, summary), record)
    if chart:
        if len(body) + len(chart) + 2 <= ISSUE_BODY_LIMIT:
            return marked(chart, body)
        # The JSON is the child contract. Drop its duplicate summary before moving the chart to a comment.
        body = marked(
            prose, f"```json\n{json.dumps(stored, separators=(',', ':'))}\n```"
        )
        if len(body) + len(chart) + 2 <= ISSUE_BODY_LIMIT:
            return marked(chart, body)
    return body


class SmokeActor(BaseModel, strict=True):
    name: str
    email: str


class SmokeCommit(BaseModel, strict=True):
    author: SmokeActor
    committer: SmokeActor


class ComparedCommit(BaseModel, strict=True):
    sha: str
    author: RepositoryOwner | None
    commit: SmokeCommit


class Comparison(BaseModel, strict=True):
    status: str
    commits: list[ComparedCommit] = Field(default_factory=list[ComparedCommit])


class SmokeGitHubCommit(BaseModel, strict=True):
    sha: str
    author: RepositoryOwner | None
    committer: RepositoryOwner | None
    commit: SmokeCommit


class SmokeHead(BaseModel, strict=True):
    sha: str


class SmokePull(BaseModel, strict=True):
    user: RepositoryOwner
    head: SmokeHead


class SmokeReview(BaseModel, strict=True):
    user: RepositoryOwner
    state: Literal["COMMENTED", "APPROVED", "CHANGES_REQUESTED", "DISMISSED", "PENDING"]
    commit_id: str


def open_dependents(forge: Forge, repo: str, issue: int) -> list[str]:
    """Each open issue the issue blocks, as OWNER/NAME#N. Admission decides each from its own Ready label and prerequisites."""
    return [
        f"{dependent.repo}#{dependent.number}"
        for dependent in forge.blocking(repo, issue)
        if dependent.state == "open"
    ]


class LiveForge:
    def __init__(self):
        self._defaults: dict[str, str] = {}

    def bot_identity(self, repo: str) -> dict[str, str]:
        user_id = self._rest(
            repo, IssueIdentity, f"users/{quote(BOT_LOGIN, safe='')}"
        ).id
        email = f"{user_id}+{BOT_LOGIN}@users.noreply.github.com"
        return {
            f"GIT_{role}_{field}": value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", BOT_LOGIN), ("EMAIL", email))
        }

    def smoke_identity(
        self, repo: str, pr: int, head: str, review: int
    ) -> tuple[bool, bool, bool]:
        pull = self._rest(repo, SmokePull, f"repos/{repo}/pulls/{pr}")
        commit = self._rest(repo, SmokeGitHubCommit, f"repos/{repo}/commits/{head}")
        observed = self._rest(
            repo, SmokeReview, f"repos/{repo}/pulls/{pr}/reviews/{review}"
        )
        identity = self.bot_identity(repo)
        return (
            pull.user.login == BOT_LOGIN and pull.head.sha.lower() == head.lower(),
            commit.sha.lower() == head.lower()
            and all(
                actor is not None and actor.login == BOT_LOGIN
                for actor in (commit.author, commit.committer)
            )
            and all(
                actor.name == BOT_LOGIN and actor.email == identity["GIT_AUTHOR_EMAIL"]
                for actor in (commit.commit.author, commit.commit.committer)
            ),
            observed.user.login == BOT_LOGIN
            and observed.state == "COMMENTED"
            and observed.commit_id.lower() == head.lower(),
        )

    def default_branch(self, repo: str) -> str:
        if repo not in self._defaults:
            self._defaults[repo] = self._rest(
                repo,
                RepositoryDefaultBranch,
                f"repos/{repo}",
            ).default_branch
        return self._defaults[repo]

    def open_pull_request(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> None:
        repo = redact(repo)
        payload = pull_request_payload(head, base, title, body)
        self._write(
            repo,
            "POST",
            f"repos/{repo}/pulls",
            payload,
            lambda: self.pull_request_for(repo, head) is not None,
        )

    def update_pull_request_body(
        self, repo: str, pull: PublishedPullRequest, body: str
    ) -> None:
        def landed() -> bool:
            current = self.pull_request_for(repo, pull.headRefName)
            if (
                current is None
                or current.number != pull.number
                or current.headRefOid != pull.headRefOid
                or current.baseRefName != pull.baseRefName
                or current.state != "OPEN"
                or current.isCrossRepository
            ):
                raise ForgeError(
                    "The pull request moved while its explanation was being updated."
                )
            if current.body == body:
                return True
            if current.body != pull.body:
                raise ForgeError(
                    "The pull request body changed while its explanation was being updated."
                )
            return False

        self._write(
            repo, "PATCH", f"repos/{repo}/pulls/{pull.number}", {"body": body}, landed
        )

    def pull_request_for(self, repo: str, branch: str) -> PublishedPullRequest | None:
        owner, name = repo.split("/", 1)
        query = f"""query pullRequestForBranch($owner:String!, $name:String!, $branch:String!) {{
          repository(owner:$owner, name:$name) {{
            pullRequests(headRefName:$branch, first:30, orderBy:{{field:CREATED_AT, direction:DESC}}) {{
              nodes {{ {PR_FIELDS} headRepositoryOwner {{ login }} }}
            }}
          }}
        }}"""
        pulls = self._graphql(
            repo,
            BranchPullRequests,
            query,
            {"owner": owner, "name": name, "branch": branch},
            "repository",
            "pullRequests",
            "nodes",
        )
        same_repo = [
            pull
            for pull in pulls.root
            if pull.headRepositoryOwner is not None
            and pull.headRepositoryOwner.login.casefold() == owner.casefold()
        ]
        return next(
            (pull for pull in same_repo if pull.state == "OPEN"),
            next(iter(same_repo), None),
        )

    def load_issue(self, repo: str, number: int, *, retry: bool = True) -> Issue:
        issue = self._rest(
            repo, IssueView, f"repos/{repo}/issues/{number}", retry=retry
        )
        canonical = issue.repository_url.removeprefix("https://api.github.com/repos/")
        if (
            issue.pull_request is not None
            or issue.number != number
            or canonical.lower() != repo.lower()
        ):
            raise ForgeError(
                "GitHub returned an issue outside the requested repository and number."
            )
        return {
            "repo": canonical,
            "number": issue.number,
            "title": issue.title,
            "body": issue.body or "",
            "labels": [label.name for label in issue.labels],
            "author": issue.user.login,
        }

    def smoke_issues(self, repo: str) -> list[SmokeIssue]:
        pages = self._pages(
            repo,
            SmokeIssuePages,
            f"repos/{repo}/issues?state=all&labels={SMOKE_LABEL}&per_page=100",
        )
        return [
            item
            for page in pages.root
            for item in page
            if "pull_request" not in item.model_fields_set
            and item.repository_url.lower()
            == f"https://api.github.com/repos/{repo.lower()}"
            and any(label.name.lower() == SMOKE_LABEL for label in item.labels)
        ]

    def smoke_pull_requests(self, repo: str) -> list[SmokeOpenPull]:
        owner, name = repo.split("/", 1)
        fields = "number repository { name owner { login } }"
        query = """query smokePullRequests($owner:String!, $name:String!, $endCursor:String) {
          repository(owner:$owner, name:$name) {
            pullRequests(states:OPEN, first:100, after:$endCursor) {
              pageInfo { hasNextPage endCursor }
              nodes { number autoMergeRequest { enabledAt mergeMethod } mergeQueueEntry { id state }
                closingIssuesReferences(first:100) { nodes { FIELDS } pageInfo { hasNextPage endCursor } }
              }
            }
          }
        }""".replace("FIELDS", fields)
        variables: dict[str, str | int] = {"owner": owner, "name": name}
        pulls = [
            pull
            for page in self._smoke_pages(
                repo, SmokeOpenPull, query, variables, ("repository", "pullRequests")
            )
            for pull in page.nodes
        ]
        for pull in pulls:
            query = """query smokeClosingIssues($owner:String!, $name:String!, $number:Int!, $endCursor:String) {
              repository(owner:$owner, name:$name) { pullRequest(number:$number) {
                closingIssuesReferences(first:100, after:$endCursor) {
                  nodes { FIELDS } pageInfo { hasNextPage endCursor }
                }
              } }
            }""".replace("FIELDS", fields)
            for connection in self._smoke_pages(
                repo,
                SmokeLinkedIssue,
                query,
                {**variables, "number": pull.number},
                ("repository", "pullRequest", "closingIssuesReferences"),
                first=pull.closingIssuesReferences,
            ):
                if connection is not pull.closingIssuesReferences:
                    pull.closingIssuesReferences.nodes.extend(connection.nodes)
                pull.closingIssuesReferences.pageInfo = connection.pageInfo
        return pulls

    def _smoke_pages(
        self,
        repo: str,
        model: type[Model],
        query: str,
        variables: dict[str, str | int],
        projection: tuple[str, ...],
        *,
        first: SmokeConnection[Model] | None = None,
    ) -> Iterator[SmokeConnection[Model]]:
        page = (
            first
            if first is not None
            else self._graphql(
                repo, SmokeConnection[model], query, variables, *projection
            )
        )
        seen: set[str] = set()
        while True:
            yield page
            if not page.pageInfo.hasNextPage:
                return
            cursor = page.pageInfo.endCursor
            if not cursor or cursor in seen:
                raise ForgeError("Missing or repeated smoke pagination cursor.")
            seen.add(cursor)
            page = self._graphql(
                repo,
                SmokeConnection[model],
                query,
                {**variables, "endCursor": cursor},
                *projection,
            )

    def has_label(self, repo: str, name: str) -> bool:
        try:
            self._send(repo, "GET", f"repos/{repo}/labels/{quote(name, safe='')}")
            return True
        except CommandFailed as exc:
            if exc.status != 404:
                raise
            return False

    def ensure_label(self, repo: str, name: str, color: str) -> None:
        """Create the label only when it is missing, so an existing label keeps its color."""
        repo, name = (redact(value) for value in (repo, name))
        if self._publication_preflight(lambda: self.has_label(repo, name)):
            return
        try:
            self._write(
                repo,
                "POST",
                f"repos/{repo}/labels",
                {"name": name, "color": color},
                lambda: self.has_label(repo, name),
            )
        except CommandFailed as exc:
            if exc.status != 422:  # Another writer created it first.
                raise

    def close_issue(self, repo: str, number: int) -> None:
        self._close_item(repo, f"repos/{repo}/issues/{number}")

    def close_pull_request(self, repo: str, number: int, comment: str) -> None:
        """Take the pull request out of the merge queue when it is queued, comment and close it. The branch stays in place.

        A PR that GitHub merged or closed first is left alone, and a merge that beats the dequeue wins (DQ1)."""
        owner, name = repo.split("/", 1)
        query = """query queuedPullRequest($owner:String!, $name:String!, $number:Int!) {
          repository(owner:$owner, name:$name) { pullRequest(number:$number) { id state mergeQueueEntry { id state } } }
        }"""

        def read() -> QueuedPullRequest:
            return self._graphql(
                repo,
                QueuedPullRequest,
                query,
                {"owner": owner, "name": name, "number": number},
                "repository",
                "pullRequest",
            )

        queued = read()
        if queued.state != "OPEN":
            return
        if queued.mergeQueueEntry is not None:

            def dequeue() -> bool:
                self._graphql(
                    repo,
                    GraphQLResponse,
                    """mutation dequeuePullRequest($id:ID!) {
                                dequeuePullRequest(input:{id:$id}) { clientMutationId }
                              }""",
                    {"id": queued.id},
                    write=True,
                )
                return True

            def dequeued() -> bool | None:
                current = read()
                if current.state != "OPEN":
                    return False
                return True if current.mergeQueueEntry is None else None

            try:
                if not retry_write(dequeue, dequeued):
                    return
            except CommandFailed:
                if read().state != "OPEN":
                    return
                raise
        self.upsert_comment(repo, number, comment, [], marker=CLOSE_MARKER)
        self._close_item(repo, f"repos/{repo}/pulls/{number}")

    def _close_item(self, repo: str, endpoint: str) -> None:
        def closed() -> ItemState | None:
            try:
                item = self._rest(repo, ItemState, endpoint)
            except CommandFailed as exc:
                if exc.status != 404:
                    raise
                self._send(repo, "GET", f"repos/{repo}")
                return ItemState(state="closed")
            return item if item.state == "closed" else None

        def close() -> ItemState:
            try:
                return self._rest(
                    repo,
                    ItemState,
                    endpoint,
                    method="PATCH",
                    payload={"state": "closed"},
                )
            except CommandFailed as exc:
                if exc.status in {404, 422}:
                    try:
                        if item := closed():
                            return item
                    except ForgeError:
                        pass
                raise

        if retry_write(close, closed).state != "closed":
            raise ForgeError(f"{endpoint} did not close.")

    def issue_comment_records(self, repo: str, number: int) -> list[IssueComment]:
        pages = self._pages(
            repo,
            IssueCommentPages,
            f"repos/{repo}/issues/{number}/comments?per_page=100",
        )
        return [comment for page in pages.root for comment in page]

    def ready_labeled_at(self, repo: str, number: int) -> AwareDatetime | None:
        """When the issue's latest Ready label event happened, or None when it never had one."""
        event = self._latest_ready(repo, number)
        return event.created_at if event is not None else None

    def ready_event_id(self, repo: str, number: int) -> int:
        event = self._latest_ready(repo, number, events=("labeled", "unlabeled"))
        if event is None or event.event != "labeled" or event.id is None:
            raise ForgeError("GitHub has not reported the Ready label event ID yet.")
        return event.id

    def _latest_ready(
        self, repo: str, number: int, *, events: tuple[str, ...] = ("labeled",)
    ) -> IssueEvent | None:
        pages = self._pages(
            repo, IssueEventPages, f"repos/{repo}/issues/{number}/events?per_page=100"
        )
        return max(
            (
                event
                for page in pages.root
                for event in page
                if event.event in events
                and event.label is not None
                and event.label.name == READY_LABEL
            ),
            key=lambda event: (event.created_at, event.id or 0),
            default=None,
        )

    def marked_issues(self, repo: str, marker: str) -> list[int]:
        pages = self._pages(
            repo, OpenIssuePages, f"repos/{repo}/issues?state=all&per_page=100"
        )
        return [
            issue.number
            for page in pages.root
            for issue in page
            if "pull_request" not in issue.model_fields_set
            and marker in (issue.body or "")
        ]

    def sub_issues(self, repo: str, number: int) -> list[LinkedIssue]:
        pages = self._pages(
            repo,
            LinkedIssuePages,
            f"repos/{repo}/issues/{number}/sub_issues?per_page=100",
        )
        return [issue for page in pages.root for issue in page]

    def parent_issue(self, repo: str, number: int) -> LinkedIssue | None:
        try:
            return self._rest(repo, LinkedIssue, f"repos/{repo}/issues/{number}/parent")
        except CommandFailed as exc:
            if exc.status == 404 and "No parent issue found" in exc.detail:
                return None
            raise

    def add_sub_issue(self, repo: str, number: int, child: int) -> None:
        repo = redact(repo)
        identity = self._publication_preflight(
            lambda: self._rest(repo, IssueIdentity, f"repos/{repo}/issues/{child}")
        )

        def linked() -> bool:
            parent = self.parent_issue(repo, child)
            if parent is not None and (
                parent.number != number or not parent.in_repo(repo)
            ):
                raise ForgeError("The sub-issue has a different parent.")
            return parent is not None

        self._write(
            repo,
            "POST",
            f"repos/{repo}/issues/{number}/sub_issues",
            {"sub_issue_id": identity.id},
            linked,
        )

    def update_issue_body(self, repo: str, number: int, body: str) -> None:
        repo, body = (redact(value) for value in (repo, body))
        self._write(
            repo,
            "PATCH",
            f"repos/{repo}/issues/{number}",
            {"body": body},
            lambda: self.load_issue(repo, number)["body"] == body,
        )

    def comment_issue(
        self,
        repo: str,
        number: int,
        text: str,
        *,
        marker: str,
        facts: Sequence[str] = (),
        existing: IssueComment | None = None,
    ) -> int | None:
        repo, body = redact(repo), status_body(text, facts, marker)
        payload = {"body": body}
        if existing is None:

            def posted() -> int | None:
                found = owned_comments(self, repo, number, marker)
                if not found:
                    return None
                if len(found) != 1 or found[0].id is None:
                    raise ForgeError(
                        "GitHub did not return one identifiable comment with Foreman's marker."
                    )
                return found[0].id

            path = f"repos/{repo}/issues/{number}/comments"
            return retry_write(
                lambda: (
                    self._rest(
                        repo, PostedComment, path, method="POST", payload=payload
                    ).id
                ),
                posted if marker else None,
            )
        if existing.body != body:
            if existing.id is None:
                raise ForgeError(
                    "GitHub returned Foreman's marked comment without its id."
                )
            path = f"repos/{repo}/issues/comments/{existing.id}"
            self._write(
                repo,
                "PATCH",
                path,
                payload,
                lambda: self._rest(repo, IssueComment, path).body == body,
            )
        return existing.id

    def upsert_comment(
        self, repo: str, number: int, text: str, facts: list[str], *, marker: str
    ) -> int | None:
        """Converge Foreman's one marked comment: patch the first one it posted when its body differs, or post it. Returns
        the comment's id as GitHub gave it."""
        owned = owned_comments(self, repo, number, marker)
        return self.comment_issue(
            repo,
            number,
            text,
            marker=marker,
            facts=facts,
            existing=next(iter(owned), None),
        )

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str],
        *,
        marker: str,
        child: StoredSlice | None = None,
    ) -> int:
        repo, title, body, *labels = (
            redact(value) for value in (repo, title, body, *labels)
        )
        body = marked(body, marker)
        if child is not None:
            body = render_slice_body(body, child)

        def created() -> int | None:
            found = self.marked_issues(repo, marker)
            if len(found) > 1:
                raise ForgeError("Multiple issues carry Foreman's marker.")
            return found[0] if found else None

        payload = {"title": title, "body": body, "labels": labels}
        return retry_write(
            lambda: (
                self._rest(
                    repo,
                    CreatedIssue,
                    f"repos/{repo}/issues",
                    method="POST",
                    payload=payload,
                ).number
            ),
            created if marker else None,
        )

    def add_blocker(self, repo: str, number: int, blocker: int) -> None:
        repo = redact(repo)
        identity = self._publication_preflight(
            lambda: self._rest(repo, IssueIdentity, f"repos/{repo}/issues/{blocker}")
        )
        self._write(
            repo,
            "POST",
            f"repos/{repo}/issues/{number}/dependencies/blocked_by",
            {"issue_id": identity.id},
            lambda: any(
                link.number == blocker and link.in_repo(repo)
                for link in self.blockers(repo, number)
            ),
        )

    @staticmethod
    def _publication_preflight(read: Callable[[], ReadResult]) -> ReadResult:
        try:
            return read()
        except ForgeError as exc:
            raise PublicationReadFailed(
                str(exc), exc.status, rate_limited=exc.rate_limited
            ) from exc

    def blockers(self, repo: str, number: int) -> list[IssueBlocker]:
        return self._dependencies(repo, number, "blocked_by")

    def blocking(self, repo: str, number: int) -> list[IssueBlocker]:
        return self._dependencies(repo, number, "blocking")

    def _dependencies(
        self, repo: str, number: int, relation: str
    ) -> list[IssueBlocker]:
        pages = self._pages(
            repo, BlockerPages, f"repos/{repo}/issues/{number}/dependencies/{relation}"
        )
        return [blocker for page in pages.root for blocker in page]

    def descends(self, repo: str, ancestor: str, head: str) -> bool:
        comparison = self._rest(
            repo, Comparison, f"repos/{repo}/compare/{ancestor}...{head}"
        )
        return comparison.status in ("ahead", "identical")

    def foreign_commits(
        self, repo: str, ancestor: str, head: str
    ) -> list[tuple[str, str]]:
        """Each commit after the ancestor up to the head that the App did not make, with its author's login or name."""
        comparison = self._rest(
            repo, Comparison, f"repos/{repo}/compare/{ancestor}...{head}"
        )
        return [
            (
                commit.sha,
                commit.author.login if commit.author else commit.commit.author.name,
            )
            for commit in comparison.commits
            if commit.author is None
            or commit.author.login.casefold() != BOT_LOGIN.casefold()
        ]

    def edit_labels(
        self, repo: str, number: int, add: list[str], remove: list[str]
    ) -> None:
        """Add and remove only the named labels."""
        repo, *labels = (redact(value) for value in (repo, *add, *remove))
        path = f"repos/{repo}/issues/{number}"
        additions = labels[: len(add)]

        def present(name: str) -> bool:
            return any(
                label.name.casefold() == name.casefold()
                for label in self._rest(repo, LabelledItem, path).labels
            )

        if additions:
            folded = {name.casefold() for name in additions}
            self._write(
                repo,
                "POST",
                f"{path}/labels",
                {"labels": additions},
                lambda: (
                    folded
                    <= {
                        label.name.casefold()
                        for label in self._rest(repo, LabelledItem, path).labels
                    }
                ),
            )
        for name in labels[len(add) :]:
            try:
                self._write(
                    repo,
                    "DELETE",
                    f"{path}/labels/{quote(name, safe='')}",
                    None,
                    lambda name=name: not present(name),
                )
            except CommandFailed as exc:
                if exc.status != 404 or present(name):
                    raise

    def post_review(
        self,
        repo: str,
        target: PullRequest,
        body: str,
        comments: list[ReviewComment],
        *,
        marker: str,
    ) -> ReviewReceipt:
        def reviewed_head() -> None:
            current = self._view_pr(repo, str(target.number))
            if current.state != "OPEN" or current.baseRefName != target.baseRefName:
                raise ForgeError("The pull request changed during review.")
            if (
                current.headRefOid != target.headRefOid
                or current.baseRefOid != target.baseRefOid
            ):
                raise ReviewMoved(
                    current.headRefOid
                    if current.headRefOid != target.headRefOid
                    else None
                )

        reviewed_head()
        endpoint = f"repos/{redact(repo)}/pulls/{target.number}/reviews"
        tag = f"<!-- foreman-review:{marker} -->"

        def observe() -> ReviewReceipt | None:
            pages = self._pages(repo, ReviewPages, endpoint)
            for page in pages.root:
                for review in page:
                    if tag in review.body:
                        try:
                            posted = PostedReview.model_validate(review.model_dump())
                        except ValidationError as exc:
                            raise ForgeError(
                                "Marked review has an invalid receipt."
                            ) from exc
                        return posted.receipt(target.headRefOid)
            return None

        if receipt := observe():
            return receipt
        payload = {
            "commit_id": target.headRefOid,
            "event": "COMMENT",
            "body": redact(body) + "\n\n" + tag,
            "comments": [
                {
                    **comment,
                    "body": redact(comment["body"]),
                    "path": redact(comment["path"]),
                }
                for comment in comments
            ],
        }

        def readback() -> ReviewReceipt | None:
            if (receipt := observe()) is not None:
                return receipt
            reviewed_head()
            return None

        return retry_write(
            lambda: self._rest(
                repo, PostedReview, endpoint, method="POST", payload=payload
            ).receipt(target.headRefOid),
            readback,
        )

    def variables(self, repo: str) -> dict[str, str]:
        """The repository's GitHub Actions variables, which hold its merge hold and run settings."""
        try:
            endpoint = f"repos/{repo}/actions/variables"
            variables = [
                variable
                for response in self._responses(repo, f"{endpoint}?per_page=30")
                for variable in self._validate(
                    ActionsVariables, response, f"GET /{endpoint}"
                ).variables
            ]
        except ForgeError as exc:
            raise VariablesUnreadable(
                str(exc), exc.status, rate_limited=exc.rate_limited
            ) from exc
        return {variable.name: variable.value for variable in variables}

    def app_installation(self, repo: str) -> AppInstallation:
        """GitHub's answer for the App's installation on the repository and its token request.

        A failure GitHub answered, or gave no answer to, is a ForgeError. A failure of the host's own key or settings stays a
        CredentialFailure.
        """
        try:
            return (
                "installed" if credentials.token(repo) is not None else "unconfigured"
            )
        except NotInstalled:
            return "not_installed"
        except CredentialFailure as exc:
            if exc.status is None and not isinstance(exc, Unanswered):
                raise
            raise self._credential_error(exc) from None

    def app_subscription(self, repo: str) -> Subscription:
        """The App's installation on the repository, its events and permissions, read from GitHub now. A failure is a
        ForgeError, except one of the host's own key or settings."""
        try:
            return credentials.subscription(repo) or Subscription()
        except CredentialFailure as exc:
            if exc.status is None and not isinstance(exc, Unanswered):
                raise
            raise self._credential_error(exc) from None

    def permission(self, repo: str, login: str) -> Permission | None:
        """The login's base role on the repository, or None when GitHub answers 404 because it does not know the login."""
        try:
            return self._rest(
                repo,
                RepositoryPermission,
                f"repos/{repo}/collaborators/{quote(login, safe='')}/permission",
            ).permission
        except CommandFailed as exc:
            if exc.status != 404:
                raise
            return None

    def merge_queue(self, repo: str, branch: str) -> QueuePolicy | None:
        return merge_queue_policy(
            self._rest(
                repo, Rules, f"repos/{repo}/rules/branches/{quote(branch, safe='')}"
            )
        )

    def readiness(
        self,
        repo: str,
        issue: int,
        branch: str,
        sha: str,
        *,
        merged_pr: int | None = None,
    ) -> Observation:
        endpoint = f"repos/{repo}"
        if merged_pr is not None:
            pr = self._rest(repo, PullSnapshot, f"{endpoint}/pulls/{merged_pr}")
            if pr.merged and pr.number == merged_pr:
                return Observation(
                    repo=repo,
                    pr=pr,
                    checks=[],
                    outcome="ready",
                    recovery="GitHub reports the PR merged.",
                )
        target = self._view_pr(repo, branch)
        pr = self._rest(repo, PullSnapshot, f"{endpoint}/pulls/{target.number}")
        queue_policy: QueuePolicy | None = None

        def observed(
            outcome: Outcome, recovery: str, checks: list[CheckEvidence] | None = None
        ) -> Observation:
            return Observation(
                repo=repo,
                pr=pr,
                checks=checks or [],
                outcome=outcome,
                recovery=recovery,
                queue_policy=queue_policy,
            )

        if pr.state != "open" and not pr.merged:
            return observed("closed", "Restore an open PR before resuming.")
        if (
            pr.base.ref != self.default_branch(repo)
            or target.isCrossRepository
            or pr.head.ref != branch
            or not branch.startswith(f"{issue}-")
        ):
            return observed(
                "retargeted",
                "Restore the same-repository PR and default-branch target before resuming.",
            )
        if pr.head.sha.lower() != sha.lower():
            return observed(
                "head_changed",
                "Fetch the repaired PR head, then renew verification and review.",
            )
        if pr.draft:
            return observed("pending", "Mark the PR ready, then resume.")
        if not pr.merged and pr.mergeable is False:
            return observed(
                "conflict",
                "Foreman merges the base head into the owned branch, then verification and review run again.",
            )
        if not pr.merged and (pr.mergeable is None or pr.mergeable_state == "unknown"):
            return observed(
                "uncomputed",
                "GitHub has not computed mergeability. Add Ready again to read the PR again.",
            )
        rules = self._rest(repo, Rules, f"{endpoint}/rules/branches/{pr.base.ref}")
        if (queue_policy := merge_queue_policy(rules)) is None:
            return observed(
                "policy",
                "Effective merge queue policy is missing or ambiguous. Restore readable queue policy.",
            )
        if pr.merged:
            return observed(
                "ready", "Verified head has merged. Reconcile the handoff receipt."
            )
        legacy = self._rest(repo, BranchPolicy, f"{endpoint}/branches/{pr.base.ref}")
        requirements = [
            check
            for rule in rules.root
            if rule.type == "required_status_checks"
            for check in rule.parameters.required_status_checks
        ]
        classic = legacy.protection.required_status_checks
        if set(classic.contexts) - {check.context for check in classic.checks}:
            return observed(
                "policy",
                "Legacy policy lacks required app identity. Restore readable policy.",
            )
        requirements.extend(classic.checks)
        if not requirements:
            return observed(
                "policy",
                "Effective required-check policy is empty. Restore readable policy.",
            )
        commits = [pr.head.sha]
        if pr.merge_commit_sha:
            merge = self._rest(
                repo, Commit, f"{endpoint}/commits/{pr.merge_commit_sha}"
            )
            if {parent.sha for parent in merge.parents} == {
                pr.head.sha,
                legacy.commit.sha,
            }:
                commits.insert(0, pr.merge_commit_sha)
        evidence: list[CheckEvidence] = []
        for commit in commits:
            runs = self._pages(
                repo,
                CheckPages,
                f"{endpoint}/commits/{commit}/check-runs?filter=latest&per_page=100",
            )
            statuses = self._pages(
                repo, StatusPages, f"{endpoint}/commits/{commit}/statuses?per_page=100"
            )
            for page in runs.root:
                evidence.extend(
                    CheckEvidence(
                        context=run.name,
                        app=run.app.id,
                        run=run.id,
                        source_commit=commit,
                        suite=run.check_suite.id,
                        tested_commit=commit if commit != pr.head.sha else None,
                        state=(run.conclusion or "pending")
                        if run.status == "completed"
                        else "pending",
                    )
                    for run in page.check_runs
                    if run.head_sha == commit
                )
            evidence.extend(
                CheckEvidence(
                    context=status.context,
                    app=None,
                    run=status.id,
                    source_commit=commit,
                    state=status.state,
                )
                for page in statuses.root
                for status in page
            )
        effective: list[CheckEvidence] = []
        for required in requirements:
            candidates = [
                check
                for check in evidence
                if check.context == required.context
                and (
                    required.integration_id in (None, -1)
                    or check.app == required.integration_id
                )
            ]
            if len({check.app for check in candidates}) > 1:
                return observed(
                    "policy",
                    "Ambiguous required-check app identity. Bind the policy to an app.",
                    evidence,
                )
            tested = next(
                (
                    commit
                    for commit in commits
                    if any(c.source_commit == commit for c in candidates)
                ),
                pr.head.sha,
            )
            latest = [c for c in candidates if c.source_commit == tested]
            effective.append(
                max(latest, key=lambda c: c.run or 0)
                if latest
                else CheckEvidence(
                    context=required.context,
                    app=required.integration_id,
                    run=None,
                    source_commit=tested,
                    state="missing",
                )
            )
        current = self._rest(repo, PullSnapshot, f"{endpoint}/pulls/{target.number}")
        if current != pr:
            return observed(
                "pending",
                "PR changed during observation. Resume with fresh evidence.",
                effective,
            )
        if any(c.state not in ("success", "pending", "missing") for c in effective):
            return observed(
                "red", "Repair failing required checks, then resume.", effective
            )
        if any(c.state != "success" for c in effective):
            return observed(
                "pending", "Wait for required checks, then resume.", effective
            )
        return observed("ready", "Eligible for merge arming.", effective)

    def approved_for_merge(self, repo: str, number: int, head: str, base: str) -> bool:
        owner, name = repo.split("/", 1)
        query = """query pullApproval($owner:String!, $name:String!, $number:Int!) {
          repository(owner:$owner, name:$name) { pullRequest(number:$number) {
            headRefOid baseRefOid state reviewDecision
          } }
        }"""
        approval = self._graphql(
            repo,
            PullApproval,
            query,
            {"owner": owner, "name": name, "number": number},
            "repository",
            "pullRequest",
        )
        return (approval.state, approval.headRefOid, approval.baseRefOid) == (
            "OPEN",
            head,
            base,
        ) and approval.reviewDecision in (None, "APPROVED")

    def arm_auto_merge(
        self, repo: str, issue: int, branch: str, sha: str, observation: Observation
    ) -> MergeReceipt:
        try:
            return self._arm_auto_merge(repo, issue, branch, sha, observation)
        except MergeNotArmed:
            raise
        except ForgeError as exc:
            raise MergeNotArmed(
                str(exc), exc.status, rate_limited=exc.rate_limited
            ) from exc

    def review_target(
        self, repo: str, issue: int, branch: str, sha: str
    ) -> PullRequest:
        pr = self._view_pr(repo, branch)
        if pr.state != "OPEN":
            raise ForgeError("The pull request is not open.")
        if not pr.headRefName.startswith(f"{issue}-"):
            raise ForgeError(f"The pull request head branch must start with {issue}-.")
        if pr.baseRefName != self.default_branch(repo) or pr.isCrossRepository:
            raise ForgeError(
                "The pull request must target the repository default branch."
            )
        if pr.headRefOid.lower() != sha.lower():
            raise ReviewMoved(pr.headRefOid)
        return pr

    def _queue_snapshot(self, repo: str, number: int) -> QueueSnapshot:
        owner, name = repo.split("/", 1)
        query = """query mergeQueueSnapshot($owner:String!, $name:String!, $number:Int!) {
          repository(owner:$owner, name:$name) { pullRequest(number:$number) {
            id number state headRefOid baseRefOid baseRefName isDraft
            autoMergeRequest { enabledAt mergeMethod }
            mergeQueueEntry { id state }
          } }
        }"""
        return self._graphql(
            repo,
            QueueSnapshot,
            query,
            {"owner": owner, "name": name, "number": number},
            "repository",
            "pullRequest",
        )

    def reconcile_merge(self, receipt: MergeReceipt) -> MergeReceipt:
        try:
            snapshot = observe_write(
                lambda: self._queue_snapshot(receipt.repo, receipt.pr),
                lagging=lambda snapshot: (
                    snapshot.mergeQueueEntry is None and snapshot.state == "OPEN"
                ),
            )
            confirmed = queue_receipt(
                snapshot,
                receipt.repo,
                receipt.pr,
                receipt.source_head,
                receipt.base,
                receipt.base_ref,
                receipt.queue_policy,
            )
            if confirmed is None:
                raise QueueRejected(
                    f"Queue receipt {receipt.identity} disappeared. Inspect rejection and repair before a new admission."
                )
            return confirmed
        except MergeNotArmed:
            raise
        except ForgeError as exc:
            raise MergeNotArmed(
                str(exc), exc.status, rate_limited=exc.rate_limited
            ) from exc

    def _arm_auto_merge(
        self, repo: str, issue: int, branch: str, sha: str, observation: Observation
    ) -> MergeReceipt:
        head = commit_sha(sha)
        if head is None:
            raise MergeNotArmed("Merge arming requires a full 40-hex commit SHA.")
        policy, pr = observation.queue_policy, observation.pr
        if (
            policy is None
            or observation.outcome != "ready"
            or observation.repo != repo
            or pr.head.sha.lower() != head
            or pr.head.ref != branch
            or not branch.startswith(f"{issue}-")
        ):
            raise MergeNotArmed(
                "Merge requires a ready observation for this PR and head."
            )

        def read() -> QueueSnapshot:
            return self._queue_snapshot(repo, pr.number)

        def receipt(snapshot: QueueSnapshot) -> MergeReceipt | None:
            return queue_receipt(
                snapshot, repo, pr.number, head, pr.base.sha, pr.base.ref, policy
            )

        snapshot = read()
        if (existing := receipt(snapshot)) is not None:
            return existing

        def arm() -> bool:
            self._graphql(
                repo,
                GraphQLResponse,
                ARM_QUERY,
                {"id": snapshot.id, "head": head},
                write=True,
            )
            return True

        adopted = retry_write(arm, lambda: receipt(read()))
        if isinstance(adopted, MergeReceipt):
            return adopted
        confirmed = observe_write(
            lambda: receipt(read()), lagging=lambda found: found is None
        )
        if confirmed is None:
            raise MergeNotArmed(
                "Merge handoff was not confirmed. Inspect queue admission and resume."
            )
        return confirmed

    def _view_pr(self, repo: str, selector: str) -> PullRequest:
        if selector.isdecimal():
            owner, name = repo.split("/", 1)
            query = f"""query pullRequestByNumber($owner:String!, $name:String!, $number:Int!) {{
              repository(owner:$owner, name:$name) {{ pullRequest(number:$number) {{ {PR_FIELDS} }} }}
            }}"""
            return self._graphql(
                repo,
                PullRequest,
                query,
                {"owner": owner, "name": name, "number": int(selector)},
                "repository",
                "pullRequest",
            )
        if (pull := self.pull_request_for(repo, selector)) is None:
            raise ForgeError(f"No pull request found for branch {selector}.")
        return pull

    @staticmethod
    def _credential_error(exc: CredentialFailure) -> ForgeError:
        return ForgeError(str(exc), exc.status, rate_limited=exc.rate_limited)

    def _send(
        self,
        repo: str,
        method: str,
        path: str,
        *,
        payload: object = None,
        operation: str | None = None,
        retry: bool = True,
    ) -> httpx.Response:
        def send() -> httpx.Response:
            try:
                token = credentials.token(repo)
            except CredentialFailure as exc:
                raise self._credential_error(exc) from None
            try:
                return request(
                    method, path, token=token, payload=payload, operation=operation
                )
            except CommandFailed as exc:
                if token is not None and exc.status == 401:
                    credentials.invalidate()
                if token is not None and exc.status in {401, 403, 404, 422, 429}:
                    detail = failure(exc.status, exc.rate_limited)
                    exc.args = (f"{exc} {detail}",)
                raise

        return retry_read(send) if method == "GET" and retry else send()

    @staticmethod
    def _validate(
        model: type[Model],
        response: httpx.Response,
        operation: str,
        *,
        data: bytes | str | None = None,
    ) -> Model:
        try:
            return model.model_validate_json(response.content if data is None else data)
        except ValidationError:
            detail = response_error(
                response, f"{operation}: invalid {model.__name__} response"
            )
            raise ForgeError(str(detail), detail.status) from None

    def _rest(
        self,
        repo: str,
        model: type[Model],
        path: str,
        *,
        method: str = "GET",
        payload: object = None,
        retry: bool = True,
    ) -> Model:
        response = self._send(repo, method, path, payload=payload, retry=retry)
        return self._validate(model, response, f"{method} /{path.partition('?')[0]}")

    def _responses(self, repo: str, path: str) -> Iterator[httpx.Response]:
        seen = {path}
        while True:
            response = self._send(repo, "GET", path)
            yield response
            if not (link := response.links.get("next")):
                return
            target = response.url.join(link["url"])
            if target.userinfo or (target.scheme, target.host, target.port) != (
                response.url.scheme,
                response.url.host,
                response.url.port,
            ):
                raise ForgeError("GitHub pagination linked outside the API.")
            path = target.raw_path.decode().lstrip("/")
            if path in seen:
                raise ForgeError("GitHub returned a repeated pagination link.")
            seen.add(path)

    def _pages(self, repo: str, model: type[Model], path: str) -> Model:
        operation = f"GET /{path.partition('?')[0]}"
        responses = self._responses(repo, path)
        first = next(responses)
        adapter: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)
        pages: list[JsonValue] = []
        for response in chain((first,), responses):
            try:
                pages.append(adapter.validate_json(response.content))
            except ValidationError:
                raise response_error(response, f"{operation}: invalid page") from None
        return self._validate(model, first, operation, data=json.dumps(pages))

    def _graphql(
        self,
        repo: str,
        model: type[Model],
        query: str,
        variables: dict[str, str | int],
        *projection: str,
        write: bool = False,
    ) -> Model:
        operation = f"GraphQL {query.split()[1].partition('(')[0]}"

        def send() -> httpx.Response:
            return self._send(
                repo,
                "POST",
                "graphql",
                payload={"query": query, "variables": variables},
                operation=operation,
            )

        response = send() if write else retry_read(send)
        envelope = self._validate(GraphQLResponse, response, operation)
        if envelope.errors:
            raise response_error(
                response,
                operation,
                rate_limited=any(
                    error.type == "RATE_LIMITED" for error in envelope.errors
                ),
            )
        if not projection:
            return self._validate(model, response, operation)
        value = envelope.data
        for key in projection:
            value = value.get(key) if isinstance(value, dict) else None
        return self._validate(model, response, operation, data=json.dumps(value))

    def _write(
        self,
        repo: str,
        method: str,
        path: str,
        payload: object,
        landed: Callable[[], bool],
    ) -> None:
        def write() -> bool:
            self._send(repo, method, path, payload=payload)
            return True

        retry_write(write, lambda: True if landed() else None)
