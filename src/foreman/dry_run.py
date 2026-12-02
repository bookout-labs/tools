"""A handler that walks the graph without calling a model."""

from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
import json
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from foreman.adapters import NativeUsage, Outcome, Usage
from foreman.check_output import CheckEvidence
from foreman.config import ModelSpec
from foreman.credentials import Subscription
from foreman.doctor import EVENTS
from foreman.skill_rules import git
from foreman.stage_output import (
    PlanState,
    DispatchPlan,
    SpecCheckOutput,
    StoredSlice,
    WorkKind,
)
from foreman.github import (
    BOT_LOGIN,
    CLOSE_MARKER,
    AppInstallation,
    Permission,
    PullRequest,
    PublishedPullRequest,
    Issue,
    IssueComment,
    LinkedIssue,
    IssueBlocker,
    ReviewComment,
    ReviewReceipt,
    GitRead,
    marked,
    pull_request_payload,
    render_slice_body,
    status_body,
)
from foreman.redaction import redact
from foreman.readiness import MergeReceipt, Observation, PullSnapshot, QueuePolicy, Ref
from foreman.review_context import ReviewContext, SCRIPTED_REVIEW_CONTEXT
from foreman.review_round import PASS_LABELS
from foreman.workspace import (
    WorkState,
    WorktreeState,
    ReviewDiff,
    ImplementationCandidate,
    LiveWorkspace,
    branch_command,
    commit_commands,
    push_command,
    CheckLog,
    PathKind,
    DetachedContainer,
    RelatedCheckout,
    ReviewScope,
    WorkspaceError,
    repository_parts,
)

if TYPE_CHECKING:
    from foreman.dispatch import Handler
    from foreman.state import DeliveryState

SCRIPTED_USAGE = Usage(
    cache_read_input_tokens=0,
    cache_creation_input_tokens=0,
    input_tokens=1,
    output_tokens=1,
    total_cost_usd=0.0,
)
SCRIPTED_SESSION_ID = "01234567-89ab-cdef-0123-456789abcdef"
SCRIPTED_TOTALS = NativeUsage(family="codex", aggregation="turn_total", entries={})
CLEAR = SpecCheckOutput(findings=[], human_question=None)


def scripted_weights(prompt: str) -> dict[str, object] | None:
    if not prompt.startswith("Re-weigh the findings"):
        return None
    findings = json.loads(prompt.split("\n\nFindings to weigh:\n", 1)[1])
    return {"weights": [finding["weight"] for finding in findings]}


# A dry run reads no repository, so it walks with this contract text, parsed like a target repository's own.
DRY_CONTRACT = (
    b"check: <check from .foreman/contract.yaml>\nverify_skill: .claude/skills/verify-web/SKILL.md\n"
    b"test_report: <test_report from .foreman/contract.yaml>\n"
    b"image: <image from .foreman/contract.yaml>\nsetup: []\nsecrets: []\n"
    b"start:\n  command: <start from .foreman/contract.yaml>\n  health: <health from .foreman/contract.yaml>\n"
    b"  timeout_seconds: 60\n"
    b"production_check:\n  command: <production check from .foreman/contract.yaml>\n  not_deployed_exit: 3\n  timeout_seconds: 60\n"
    b"mutation: {command: <mutation command from .foreman/contract.yaml>, sample_cap: 20}\n"
)


class ScriptHandler:
    def __init__(
        self,
        triage: str = "plan",
        spec_gate: str = "ready",
        reviews: list[str] | None = None,
        spec: str = "Behavior, decisions, and technical design.",
        slices: list[object] | None = None,
        implementation: str = "diff",
        research: str = "answer",
        slice: Mapping[str, object] | None = None,
        work_kind: WorkKind = "feature",
        assumptions: list[object] | None = None,
    ):
        self.triage = triage
        self.work_kind = work_kind
        self.spec_gate = spec_gate
        self.reviews = list(reviews if reviews is not None else ["approve"])
        self.spec = spec
        self.slices = slices
        self.assumptions = assumptions or []
        self.slice: Mapping[str, object] = (
            slice
            if slice is not None
            else {
                "title": "Implement the requested change",
                "kind": "feature",
                "criteria": [
                    {
                        "text": "The requested change passes verification.",
                        "proof": {"kind": "drive", "not_drivable": None},
                    }
                ],
                "non_goals": [],
                "removed_tests": [],
                "files": [],
                "depends_on": [],
                "stateful": False,
            }
        )
        self.implementation = implementation
        self.research = research
        self.calls: list[dict[str, str | None]] = []

    def criteria(self, state: Mapping[str, object]) -> list[str]:
        plan = PlanState.model_validate(state.get("plan") or {})
        if plan.slice is not None or plan.batch_issues:
            return [label for label, _ in plan.build_criteria()]
        return [
            criterion.text
            for criterion in StoredSlice.model_validate(self.slice).criteria
        ]

    def __call__(
        self,
        node: str,
        model: ModelSpec | None,
        state: Mapping[str, object],
        instruction: str,
    ) -> Outcome:
        self.calls.append(
            {
                "node": node,
                "model": model.name if model else None,
                "instruction": instruction,
                "budget_usd": DispatchPlan.model_validate(
                    state["dispatch_plan"]
                ).budget_usd
                if state.get("dispatch_plan")
                else None,
            }
        )
        if (weights := scripted_weights(instruction)) is not None:
            return Outcome("ran", weights, usage=SCRIPTED_USAGE)
        if node == "triage":
            return Outcome(
                "ran",
                {
                    "triage": self.triage,
                    "work_kind": self.work_kind,
                    "human_question": "Which scope should this change cover?"
                    if self.triage == "needs_human"
                    else None,
                },
                usage=SCRIPTED_USAGE,
            )
        if node == "spec":
            return Outcome(
                "ran",
                {
                    "spec": self.spec,
                    "spec_gate": self.spec_gate,
                    "assumptions": self.assumptions,
                    "slices": self.slices
                    if self.slices is not None or self.spec_gate != "ready"
                    else [self.slice],
                    "questions": [
                        {
                            "question": "Which policy should apply?",
                            "why_code_unanswered": "The issue supplies no policy and no checkout file covers it.",
                            "checked_paths": [],
                        }
                    ]
                    if self.spec_gate == "needs_human"
                    else [],
                },
                usage=SCRIPTED_USAGE,
            )
        if node == "spec_check":
            return Outcome("ran", CLEAR.model_dump(), usage=SCRIPTED_USAGE)
        if node == "implement_tests":
            return Outcome(
                "ran",
                {
                    "tests": [
                        {
                            "path": "tests/test_acceptance.py",
                            "criterion": label,
                            "test_id": None,
                        }
                        for label in self.criteria(state)
                    ]
                },
                usage=SCRIPTED_USAGE,
            )
        if node == "implement":
            return Outcome(
                "ran",
                {
                    "implementation": self.implementation,
                    "no_change": None,
                    "human_question": None,
                    "equivalent_mutations": [],
                },
                usage=SCRIPTED_USAGE,
            )
        if node == "research":
            return Outcome(
                "ran",
                {"research": self.research, "human_question": None},
                usage=SCRIPTED_USAGE,
            )
        if node == "verify":
            return Outcome(
                "ran",
                {
                    "tested_head": WorkState.model_validate(
                        state.get("work") or {}
                    ).published_head,
                    "criteria": [
                        {
                            "criterion": label,
                            "result": "passed",
                            "observation": "The scripted drive used the change.",
                            "evidence": "captures/scripted.txt",
                        }
                        for label in self.criteria(state)
                    ],
                },
                usage=SCRIPTED_USAGE,
            )
        if node == "review":
            if PASS_LABELS["a"] not in instruction:
                # The scripted verdict is the round's: pass (a) returns it, and passes (b) and (c) find nothing.
                return Outcome(
                    "ran",
                    {"findings": [], "human_question": None},
                    usage=SCRIPTED_USAGE,
                    session_id=SCRIPTED_SESSION_ID,
                    totals=SCRIPTED_TOTALS,
                )
            verdict = self.reviews.pop(0) if self.reviews else "changes"
            findings = (
                [
                    {
                        "id": "check",
                        "kind": "correctness",
                        "weight": {
                            "path": "The list renders its first item twice.",
                            "likelihood": "every run",
                            "cost": "wrong merge",
                        },
                        "ruling_id": None,
                        "location": {"side": "head", "path": "items.txt", "line": 1},
                        "summary": "The first item is listed twice.",
                        "impact": "The item is counted twice.",
                        "evidence": "The first two entries have the same ID.",
                        "demonstration": {"command": "exit 1", "file": None},
                        "cites": None,
                    }
                ]
                if verdict == "changes"
                else []
            )
            return Outcome(
                "ran",
                {"findings": findings, "human_question": None},
                usage=SCRIPTED_USAGE,
                session_id=SCRIPTED_SESSION_ID,
                totals=SCRIPTED_TOTALS,
            )
        raise ValueError(f"no script for {node}")


@dataclass
class DryRun:
    issue_placeholder = 0
    commands: list[list[str]] = field(default_factory=list[list[str]])
    root: Path = Path(".")
    branch: str | None = None
    head: str = "<sha>"
    clean: bool = True
    remote: str | None = None
    pull_request: PublishedPullRequest | None = None
    comments: list[IssueComment] = field(default_factory=list[IssueComment])
    issues: dict[int, Issue] = field(default_factory=dict[int, Issue])
    links: dict[int, tuple[int, list[int]]] = field(
        default_factory=dict[int, tuple[int, list[int]]]
    )
    # A target checkout whose HEAD stands in for the pinned base, so the stages read its tracked skills.
    checkout: Path | None = None
    scratch: Path | None = None
    skill_mounts: tuple[Path, ...] = ()

    def prepare_container(self, *, base: str, log: CheckLog | None) -> None:
        pass

    def container_route(self, base: str) -> tuple[str, float]:
        return "<container>", 1800

    def remove_container(self, *, unless: Callable[[], bool] = lambda: False) -> None:
        pass

    def remove_leftover_containers(self) -> None:
        pass

    def run(self, command: str, *, base: str, log: CheckLog | None) -> int:
        return 0

    def demonstrate(
        self, command: str, files: Mapping[str, str], *, base: str, log: CheckLog | None
    ) -> int:
        # A scripted demonstration stands for the defect it shows, so it fails.
        return 1

    @property
    def demonstrations(self) -> Path | None:
        return None

    def inspect(self) -> WorktreeState:
        return WorktreeState(self.head, self.clean, self.branch)

    def validate_origin(self, repo: str) -> None:
        pass

    def pin_base(self, base: str, *, observe: GitRead | None = None) -> str:
        return self.head

    def check_out_related(self, repo: str, branch: str) -> RelatedCheckout:
        return RelatedCheckout(
            repository=repo, commit=self.head, checkout=f"<checkout of {repo}>"
        )

    def release(self, heads: Collection[str]) -> bool:
        return False

    def create_branch(self, branch: str, base: str, *, pinned: str = "") -> None:
        if self.branch != branch:
            self.commands.append(branch_command(branch, f"refs/remotes/origin/{base}"))
        self.branch = branch

    def builder(self, handler: "Handler") -> "Handler":
        """The handler with its builder writing to this checkout, so inspect shows the edits as a worktree would.

        A builder answer that asks a question or reports no_change edits nothing. Any other answer leaves edits."""

        def call(
            node: str,
            model: ModelSpec | None,
            state: "DeliveryState",
            instruction: str,
            /,
        ) -> Outcome:
            outcome = handler(node, model, state, instruction)
            if (
                node == "implement"
                and outcome.kind == "ran"
                and not (
                    outcome.output.get("no_change")
                    or outcome.output.get("human_question")
                )
            ):
                self.clean = False
            return outcome

        return call

    def reconcile(
        self, parent: str, branch: str, base: str, *, allow_moved_head: bool = False
    ) -> ImplementationCandidate:
        return {"tree": self.tree(None)}

    def fingerprint(self) -> str:
        return "dry-run"

    def commit(self, message: str, *, allow_empty: bool = False) -> None:
        self.commands.extend(commit_commands(message, allow_empty=allow_empty))
        self.clean = True

    def push(self, branch: str, repo: str) -> None:
        self.commands.append(push_command("origin", branch))
        self.remote = self.head

    def remote_head(self, branch: str) -> str | None:
        return self.remote

    def uncommit(self, parent: str) -> None:
        raise NotImplementedError("Not used by dry delivery")

    def default_branch(self, repo: str) -> str:
        return "<default-branch>"

    def open_pull_request(
        self, repo: str, head: str, base: str, title: str, body: str
    ) -> None:
        self.commands.append(
            [
                "POST",
                f"/repos/{redact(repo)}/pulls",
                json.dumps(pull_request_payload(head, base, title, body)),
            ]
        )
        self.pull_request = PublishedPullRequest(
            state="OPEN",
            number=1,
            headRefOid=self.head,
            headRefName=head,
            baseRefName=base,
            baseRefOid="<base>",
            autoMergeRequest=None,
            body=body,
        )

    def pull_request_for(self, repo: str, branch: str) -> PublishedPullRequest | None:
        return self.pull_request

    def update_pull_request_body(
        self, repo: str, pull: PublishedPullRequest, body: str
    ) -> None:
        self.pull_request = pull.model_copy(update={"body": body})

    def close_pull_request(self, repo: str, number: int, comment: str) -> None:
        self.upsert_comment(repo, number, comment, [], marker=CLOSE_MARKER)
        self.commands.append(
            ["PATCH", f"/repos/{repo}/pulls/{number}", json.dumps({"state": "closed"})]
        )
        if self.pull_request is not None:
            self.pull_request = self.pull_request.model_copy(update={"state": "CLOSED"})

    def review_target(
        self, repo: str, issue: int, branch: str, sha: str
    ) -> PullRequest:
        return PublishedPullRequest(
            state="OPEN",
            number=1,
            headRefOid=sha,
            headRefName=branch,
            baseRefName=self.default_branch(repo),
            baseRefOid="<base>",
            autoMergeRequest=None,
            body=self.pull_request.body if self.pull_request is not None else "",
        )

    def review_scope(self, base: str, head: str) -> ReviewScope:
        return ReviewScope(
            f"# base = {base}\n# head = {head}\ncat /SCRATCH/review.patch",
            frozenset({("example.txt", 1)}),
        )

    def post_review(
        self,
        repo: str,
        target: PullRequest,
        body: str,
        comments: list[ReviewComment],
        *,
        marker: str,
    ) -> ReviewReceipt:
        return {"id": 1, "state": "COMMENTED", "commit_id": target.headRefOid}

    def variables(self, repo: str) -> dict[str, str]:
        # The dry run's repository sets its operator variables, so doctor's quick check passes.
        return {"FOREMAN_HUMAN_LOGIN": "ghost"}

    def app_installation(self, repo: str) -> AppInstallation:
        return "installed"

    def app_subscription(self, repo: str) -> Subscription:
        return Subscription(
            events=frozenset(EVENTS),
            permissions={grant.key: "read" for grant in EVENTS.values()},
        )

    def permission(self, repo: str, login: str) -> Permission | None:
        return "write"

    def has_label(self, repo: str, name: str) -> bool:
        return True

    def merge_queue(self, repo: str, branch: str) -> QueuePolicy | None:
        return QueuePolicy(merge_method="SQUASH")

    def readiness(
        self,
        repo: str,
        issue: int,
        branch: str,
        sha: str,
        *,
        merged_pr: int | None = None,
    ) -> Observation:
        return Observation(
            repo=repo,
            pr=PullSnapshot(
                number=1,
                state="OPEN",
                draft=False,
                head=Ref(sha=sha, ref=branch),
                base=Ref(sha="<base>", ref=self.default_branch(repo)),
                mergeable=True,
                merge_commit_sha=None,
                mergeable_state="clean",
            ),
            checks=[],
            outcome="ready",
            recovery="",
        )

    def approved_for_merge(self, repo: str, number: int, head: str, base: str) -> bool:
        return True

    def arm_auto_merge(
        self, repo: str, issue: int, branch: str, sha: str, observation: Observation
    ) -> None:
        return None

    def review_context(self, base: str, head: str) -> ReviewContext:
        return SCRIPTED_REVIEW_CONTEXT

    def refresh(self, branch: str, head: str) -> None:
        raise NotImplementedError("Not used by dry delivery")

    def slice_history(self, base: str, head: str) -> list[tuple[str, str, str]]:
        raise NotImplementedError("Not used by dry delivery")

    def committed(self, parents: Sequence[str], message: str) -> bool:
        raise NotImplementedError("Not used by dry delivery")

    def container_at(
        self, commit: str, *, base: str, log: CheckLog | None
    ) -> AbstractContextManager[DetachedContainer]:
        return nullcontext(
            DetachedContainer(
                lambda command, seconds: 0, lambda: self.check(base=base, log=log)
            )
        )

    def check(
        self, *, base: str, log: CheckLog | None, commit: str | None = None
    ) -> CheckEvidence:
        return CheckEvidence(0, {}, [])

    def base_head(self, base: str) -> str:
        raise NotImplementedError(
            "A dry run's pull request never conflicts with its base"
        )

    def merge(self, head: str) -> list[str]:
        raise NotImplementedError(
            "A dry run's pull request never conflicts with its base"
        )

    def abandon_merge(self, branch: str, parent: str, base_branch: str) -> None:
        raise NotImplementedError(
            "A dry run's pull request never conflicts with its base"
        )

    def tree(self, head: str | None) -> str:
        return "<tree>"

    def filesystem_path_key(self) -> Callable[[str], str]:
        return (
            LiveWorkspace(self.checkout).filesystem_path_key()
            if self.checkout is not None
            else lambda path: path
        )

    def tracked_entries(self, base: str) -> dict[str, PathKind]:
        return (
            LiveWorkspace(self.checkout).tracked_entries("HEAD")
            if self.checkout is not None
            else {}
        )

    def tracked_path(self, base: str, path: str) -> PathKind | None:
        if self.checkout is not None:
            return LiveWorkspace(self.checkout).tracked_path("HEAD", path)
        # Without a checkout the pinned tree is empty.
        return None if repository_parts(path) is None else "absent"

    def changed_files(self, base: str, tree: str) -> frozenset[str]:
        return frozenset()

    def changed_lines(self, base: str, tree: str) -> list[str]:
        return []

    def line_change_count(self, base: str, tree: str) -> int:
        return 0

    def tracked_file(self, base: str, path: str) -> bytes | None:
        return (
            LiveWorkspace(self.checkout).tracked_file(
                "HEAD" if base == self.head else base, path
            )
            if self.checkout is not None
            else None
        )

    def verify_skill_tree(self, base: str, entry: str) -> dict[str, bool]:
        return (
            LiveWorkspace(self.checkout).verify_skill_tree("HEAD", entry)
            if self.checkout is not None
            else {}
        )

    def pin_verify_skill(self, base: str, entry: str) -> Path | None:
        if (
            self.checkout is not None
            and self.scratch is not None
            and self.tracked_path(base, entry) == "file"
        ):
            return LiveWorkspace(self.checkout, scratch=self.scratch).pin_verify_skill(
                "HEAD", entry
            )
        return None

    def fetch_commit(self, revision: str) -> None:
        if self.checkout is None:
            raise WorkspaceError(
                "A large-plan dry run needs the pinned drawing in its checkout."
            )
        git(self.checkout, "rev-parse", "--verify", f"{revision}^{{commit}}")

    def contains_commit(self, base: str, commit: str) -> bool:
        return False

    def review_diff(self, base: str, head: str) -> ReviewDiff:
        raise NotImplementedError("Not used by dry delivery")

    def load_issue(self, repo: str, number: int, *, retry: bool = True) -> Issue:
        return self.issues[number]

    def marked_issues(self, repo: str, marker: str) -> list[int]:
        return [
            number for number, issue in self.issues.items() if marker in issue["body"]
        ]

    def sub_issues(self, repo: str, number: int) -> list[LinkedIssue]:
        raise NotImplementedError("Not used by dry delivery")

    def parent_issue(self, repo: str, number: int) -> LinkedIssue | None:
        if number not in self.links:
            return None
        parent = self.links[number][0]
        # The dry run's parent is the issue placeholder, which GitHub would never number.
        return LinkedIssue.model_construct(
            id=parent,
            number=parent,
            title="",
            repository_url=f"https://api.github.com/repos/{repo}",
            html_url=f"https://github.com/{repo}/issues/{parent}",
            state="open",
        )

    def add_sub_issue(self, repo: str, number: int, child: int) -> None:
        self.commands.append(
            [
                "POST",
                f"/repos/{repo}/issues/{number}/sub_issues",
                json.dumps({"sub_issue_id": f"<#{child}>"}),
            ]
        )
        self.links[child] = (number, [])

    def update_issue_body(self, repo: str, number: int, body: str) -> None:
        raise NotImplementedError("Not used by dry delivery")

    def issue_comment_records(self, repo: str, number: int) -> list[IssueComment]:
        return list(self.comments)

    def ready_labeled_at(self, repo: str, number: int) -> datetime | None:
        return None  # The dry run's issue has no label history, so every stop on it counts.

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
        body = status_body(text, facts, marker)
        if existing is None or existing.body != body:
            self.commands.append(
                [
                    "POST",
                    f"/repos/{repo}/issues/{number}/comments",
                    json.dumps({"body": body}),
                ]
            )
            self.comments.append(
                IssueComment.model_validate(
                    {"body": body, "user": {"login": BOT_LOGIN}}
                )
            )
        return None

    def upsert_comment(
        self, repo: str, number: int, text: str, facts: list[str], *, marker: str
    ) -> None:
        self.comment_issue(repo, number, text, marker=marker, facts=facts)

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
        body = marked(body, marker)
        if child is not None:
            body = render_slice_body(body, child)
        number = len(self.issues) + 1
        self.commands.append(
            [
                "POST",
                f"/repos/{repo}/issues",
                json.dumps({"title": title, "body": body, "labels": labels}),
            ]
        )
        self.issues[number] = {
            "repo": repo,
            "number": number,
            "title": title,
            "body": body,
            "labels": list(labels),
            "author": BOT_LOGIN,
        }
        return number

    def add_blocker(self, repo: str, number: int, blocker: int) -> None:
        self.commands.append(
            [
                "POST",
                f"/repos/{repo}/issues/{number}/dependencies/blocked_by",
                json.dumps({"issue_id": f"<#{blocker}>"}),
            ]
        )
        self.links[number][1].append(blocker)

    def blockers(self, repo: str, number: int) -> list[IssueBlocker]:
        return [
            IssueBlocker(
                number=blocker,
                title="",
                repository_url=f"https://api.github.com/repos/{repo}",
                html_url=f"https://github.com/{repo}/issues/{blocker}",
                state="open",
            )
            for blocker in self.links.get(number, (0, []))[1]
        ]

    def blocking(self, repo: str, number: int) -> list[IssueBlocker]:
        return [
            IssueBlocker(
                number=dependent,
                title="",
                repository_url=f"https://api.github.com/repos/{repo}",
                html_url=f"https://github.com/{repo}/issues/{dependent}",
                state="open",
            )
            for dependent, (_, blockers) in self.links.items()
            if number in blockers
        ]

    def descends(self, repo: str, ancestor: str, head: str) -> bool:
        raise NotImplementedError("Not used by dry delivery")

    def foreign_commits(
        self, repo: str, ancestor: str, head: str
    ) -> list[tuple[str, str]]:
        raise NotImplementedError("Not used by dry delivery")

    def ensure_label(self, repo: str, name: str, color: str) -> None:
        pass  # The dry run's issues carry any label.

    def edit_labels(
        self, repo: str, number: int, add: list[str], remove: list[str]
    ) -> None:
        path = f"/repos/{repo}/issues/{number}/labels"
        if add:
            self.commands.append(["POST", path, json.dumps({"labels": add})])
        self.commands.extend(
            ["DELETE", f"{path}/{quote(name, safe='')}"] for name in remove
        )
        labels = self.issues[number]["labels"]
        labels[:] = [label for label in labels if label not in remove] + [
            label for label in add if label not in labels
        ]

    def reconcile_merge(self, receipt: MergeReceipt) -> MergeReceipt:
        raise NotImplementedError("Not used by dry delivery")
