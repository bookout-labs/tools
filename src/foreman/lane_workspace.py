"""Git workspaces and checked slice publication for parallel large plans."""

import os
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from subprocess import TimeoutExpired
from typing import TYPE_CHECKING

from typing_extensions import override

from foreman.check_output import TestReport
from foreman.github import reread_git
from foreman.outcomes import Halt, stopped
from foreman.proof import batch_tests, weakened_paths
from foreman.stage_output import AcceptanceTestsOutput, ImplementOutput
from foreman.workspace import (
    CommitSHA,
    ImplementationRejected,
    LiveWorkspace,
    UnrecognizedCheckout,
    Workspace,
    WorkspaceError,
    WorkState,
    commit_sha,
    dirty_report,
)

if TYPE_CHECKING:
    from foreman.lanes import BuildLane, LaneSlice
    from foreman.state import ChecksState, DeliveryUpdate
    from foreman.worker import AttemptJournal


@dataclass(frozen=True)
class NoChangeProof:
    parent: str
    output: ImplementOutput


def lane_start(
    workspace: Workspace,
    base: str,
    pins: Sequence[str],
    *,
    assemble: Callable[[tuple[str, ...]], str] | None = None,
) -> str:
    """Resolve the initial parent from confirmed SHAs in pinned prerequisite order."""
    unique = tuple(dict.fromkeys(pins))
    for pin in unique:
        if commit_sha(pin) is None or not workspace.contains_commit(pin, base):
            raise ImplementationRejected(
                f"Prerequisite {pin} does not descend from the admitted base {base}."
            )
    if not unique:
        return base
    maximal = tuple(
        pin
        for pin in unique
        if not any(
            pin != other and workspace.contains_commit(other, pin) for other in unique
        )
    )
    if len(maximal) == 1:
        return maximal[0]
    if assemble is None:
        raise ImplementationRejected(
            "Incomparable prerequisites need a checked integration tree: "
            + ", ".join(maximal)
        )
    parent = assemble(maximal)
    if commit_sha(parent) is None or not all(
        workspace.contains_commit(parent, pin) for pin in unique
    ):
        raise ImplementationRejected(
            f"The prerequisite parent {parent} does not contain every confirmed pin."
        )
    return parent


@dataclass(frozen=True)
class VisibleTests:
    paths: frozenset[str]
    declarations: dict[str, str]


@dataclass(frozen=True)
class LaneProof:
    item: "LaneSlice"
    prior: VisibleTests
    current: dict[str, str]


def visible_tests(
    workspace: Workspace,
    parent: str,
    confirmed: Mapping[int, str],
    accepted_receipts: Mapping[int, str],
    journal: "AttemptJournal",
) -> VisibleTests:
    """Read accepted writer evidence for confirmed slices contained in the attempt parent."""
    paths: set[str] = set()
    declarations: dict[str, str] = {}
    for child, head in confirmed.items():
        if (
            attempt := accepted_receipts.get(child)
        ) is None or not workspace.contains_commit(parent, head):
            continue
        receipt = journal.read(attempt)
        if isinstance(receipt, bool) or receipt.outcome.kind != "ran":
            raise ImplementationRejected(
                f"The accepted test receipt {attempt} for visible slice #{child} is unavailable."
            )
        output = AcceptanceTestsOutput.model_validate(receipt.outcome.output)
        tests = batch_tests(output)
        if not tests or any(
            not label.startswith(f"#{child} criterion ") for label in tests.values()
        ):
            raise ImplementationRejected(
                f"Test receipt {attempt} does not prove visible slice #{child}."
            )
        paths.update(test.path for test in output.tests)
        declarations.update(tests)
    return VisibleTests(frozenset(paths), declarations)


def slice_edit_problem(
    workspace: Workspace,
    item: "LaneSlice",
    parent: str,
    tree: str,
    checks: "ChecksState",
    prior_test_paths: Collection[str],
) -> str:
    """Describe edits the test or builder path must reject, against this attempt's parent."""
    changed = workspace.changed_files(parent, tree)
    problems: list[str] = []
    if outside := sorted(changed.difference(item.files)):
        problems.append("Files outside the slice's write set: " + ", ".join(outside))
    if drift := sorted(changed.intersection(prior_test_paths)):
        problems.append("Earlier accepted tests changed: " + ", ".join(drift))
    if weakness := weakened_paths(workspace, checks, changed):
        problems.append(weakness)
    return "\n".join(problems)


class LaneWorkspace(LiveWorkspace):
    """A lane's managed checkout, scratch and container label share one admission-scoped identity."""

    def __init__(self, parent: LiveWorkspace, parent_branch: str, lane_id: str):
        if parent.clone is None:
            raise WorkspaceError("Parallel builds require a managed checkout.")
        self.branch = f"foreman-lanes/{parent_branch}/{lane_id}"
        key = sha256(self.branch.encode()).hexdigest()
        root = parent.root.with_name(f"lane-{key}")
        super().__init__(
            root,
            parent.repo,
            clone=parent.clone,
            clones=parent.clones,
            related=parent.related,
            scratch=root.with_suffix(".scratch"),
            containers=parent.containers,
        )
        self.skill_mounts = parent.skill_mounts
        self._checked_tree: tuple[str, str, TestReport] | None = None
        self._checked_reports: dict[str, TestReport] = {}

    def record_checked_tree(self, parent: str, tree: str, report: TestReport) -> None:
        self._checked_tree = parent, tree, report

    def checked_report(self, head: str) -> TestReport | None:
        return self._checked_reports.get(head)

    def _registered(self) -> bool:
        listed = self._git(
            "worktree", "list", "--porcelain", "-z", cwd=self.clone
        ).split(b"\0")
        return (
            os.fsencode(f"worktree {self.root}") in listed
            and (self.root / ".git").is_file()
        )

    def open(self, initial_parent: str) -> None:
        """Create the lane at its exact initial parent, or keep its registered checkout for replay."""
        if commit_sha(initial_parent) is None:
            raise ImplementationRejected(
                f"Expected an exact lane start SHA, got {initial_parent!r}."
            )
        with self._shared():
            if self.root.is_symlink():
                raise UnrecognizedCheckout(
                    dirty_report(self.root, "The lane checkout path is a symlink.", ())
                )
            if not self._registered():
                ref = f"refs/heads/{self.branch}"
                exists = self._git(
                    "for-each-ref", "--format=%(refname)", ref, cwd=self.clone
                ).splitlines()
                if os.fsencode(ref) in exists:
                    self._git(
                        "worktree",
                        "add",
                        "--quiet",
                        str(self.root),
                        self.branch,
                        cwd=self.clone,
                    )
                else:
                    self._git(
                        "worktree",
                        "add",
                        "--quiet",
                        "-b",
                        self.branch,
                        str(self.root),
                        initial_parent,
                        cwd=self.clone,
                    )
            observed = self.inspect()
            if observed.branch != self.branch:
                raise UnrecognizedCheckout(
                    dirty_report(
                        self.root, f"Expected lane checkout on {self.branch}.", ()
                    )
                )
            if not self.contains_commit(observed.head, initial_parent):
                raise ImplementationRejected(
                    f"The lane at {observed.head} does not descend from {initial_parent}."
                )

    @override
    def release(self, heads: Collection[str]) -> bool:
        if not self._registered() or self.inspect().branch != self.branch:
            return False
        self.remove_leftover_containers()
        return super().release(heads)

    def confirmed_prefix(
        self, lane: "BuildLane", initial_parent: str, confirmed_head: str | None
    ) -> dict[int, str]:
        """Read the lane's confirmed first-parent commits, excluding inherited slices."""
        if confirmed_head is None or confirmed_head == initial_parent:
            return {}
        rows = self.slice_history(initial_parent, confirmed_head)
        count = len(rows)
        if not 0 < count <= len(lane.slices) or rows[0][1] != initial_parent:
            raise ImplementationRejected(
                f"{confirmed_head} is outside the confirmed slice prefix of {self.branch}."
            )
        return confirmed_heads(self, initial_parent, lane, count, confirmed_head)

    def _matches_slice(self, head: str, parent: str, tree: str, child: int) -> bool:
        return (
            self.slice_history(parent, head) == [(head, parent, f"#{child}")]
            and self.tree(head) == tree
        )

    def commit_slice(
        self,
        work: WorkState,
        item: "LaneSlice",
        checks: "ChecksState",
        message: str,
        prior_test_paths: Collection[str],
        *,
        proof: NoChangeProof | None = None,
    ) -> str:
        """Create or read back the slice commit at the saved parent and checked tree."""
        child, parent, tree = item.issue, work.attempt_head, checks.checked_tree
        assert child is not None
        observed = self.inspect()
        if (
            observed.branch != self.branch
            or work.branch != self.branch
            or self._merging()
            or self.tree(None) != tree
        ):
            raise UnrecognizedCheckout(
                dirty_report(
                    self.root, "The lane checkout differs from the checked slice.", ()
                )
            )
        if problem := slice_edit_problem(
            self, item, parent, tree, checks, prior_test_paths
        ):
            raise ImplementationRejected(problem)
        empty = self.tree(parent) == tree
        if empty and (
            proof is None or proof.parent != parent or proof.output.no_change is None
        ):
            raise ImplementationRejected(
                f"An empty slice #{child} needs accepted no_change proof at {parent}."
            )
        if observed.head == parent:
            trailer = f"Foreman-Slice: #{child}"
            body = self._git(
                "interpret-trailers",
                "--if-exists=add",
                "--trailer",
                trailer,
                input_paths=os.fsencode(message),
            )
            parsed = self._git("interpret-trailers", "--parse", input_paths=body)
            if [
                line
                for line in parsed.splitlines()
                if line.lower().startswith(b"foreman-slice:")
            ] != [os.fsencode(trailer)]:
                raise ImplementationRejected(
                    f"The commit message must have exactly one {trailer} trailer."
                )
            with self._shared():
                self.commit(os.fsdecode(body), allow_empty=empty)
            observed = self.inspect()
        if not observed.clean or not self._matches_slice(
            observed.head, parent, tree, child
        ):
            raise UnrecognizedCheckout(
                dirty_report(
                    self.root, "HEAD differs from the expected slice commit.", ()
                )
            )
        if self._checked_tree and self._checked_tree[:2] == (parent, tree):
            self._checked_reports[observed.head] = self._checked_tree[2]
        return observed.head

    def publish_slice(
        self,
        work: WorkState,
        item: "LaneSlice",
        checks: "ChecksState",
        *,
        recover_only: bool = False,
    ) -> "DeliveryUpdate":
        """Confirm the checked SHA on the owned ref, including adoption after a lost response."""
        child, head = item.issue, commit_sha(work.head_sha or "")
        assert child is not None
        try:
            local = self.inspect()
            if (
                not local.clean
                or (local.branch, local.head) != (self.branch, head)
                or work.branch != self.branch
            ):
                return stopped(
                    Halt.dirty_worktree,
                    f"The checkout differs from the checked commit {head} on {self.branch}.",
                )
            if (
                head is None
                or checks.verified_head != head
                or not self._matches_slice(
                    head,
                    work.attempt_head,
                    checks.checked_tree,
                    child,
                )
            ):
                return stopped(
                    Halt.publish_failed,
                    f"Restore {self.branch} at its checked slice commit before publishing.",
                )
        except WorkspaceError as exc:
            return stopped(Halt.git_failed, str(exc))
        try:
            if recover_only:
                if reread_git(lambda: self.remote_head(self.branch)) != head:
                    return {}
            else:
                self._publish_head(head, work.published_head, work.attempt_head)
        except WorkspaceError as exc:
            return stopped(Halt.publication_unreconciled, str(exc))
        return {"work": work.model_copy(update={"published_head": head})}

    def _publish_head(
        self, head: CommitSHA, confirmed: str | None, parent: str
    ) -> None:
        def read() -> str | None:
            remote = self.remote_head(self.branch)
            if remote not in {confirmed, head}:
                raise WorkspaceError(
                    f"{self.branch} is at {remote}, expected {confirmed or 'no ref'} or {head}."
                )
            return remote

        if reread_git(read) == head:
            return
        if confirmed is not None and confirmed != parent:
            raise WorkspaceError(
                f"{self.branch} cannot advance from confirmed {confirmed} to the slice at parent {parent}."
            )
        error = None
        try:
            self.push(self.branch, self.repo, head=head)
        except WorkspaceError as exc:
            error = exc
        if error is None or isinstance(error.__cause__, TimeoutExpired):
            remote = reread_git(read, lagging=lambda sha: sha != head)
        else:
            remote = reread_git(read)
        if remote != head:
            raise WorkspaceError(
                f"Git could not confirm {head} on {self.branch}."
                + (f" {error}" if error else "")
            )


def confirmed_heads(
    workspace: Workspace, base: str, lane: "BuildLane", count: int, head: str | None
) -> dict[int, str]:
    if count == 0:
        return {}
    assert head is not None
    rows = workspace.slice_history(base, head)[-count:]
    if len(rows) != count or rows[-1][0] != head:
        raise ImplementationRejected(
            f"{head} does not contain the confirmed prefix for lane {lane.id}."
        )
    result: dict[int, str] = {}
    for (sha, parent, trailer), item in zip(rows, lane.slices, strict=False):
        if (
            item.issue is None
            or commit_sha(parent) is None
            or trailer != f"#{item.issue}"
        ):
            raise ImplementationRejected(
                f"{sha} is not the checked commit for {item.title} in lane {lane.id}."
            )
        result[item.issue] = sha
    return result
