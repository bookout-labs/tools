"""Local checkout operations used by delivery runs."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import time
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import (
    TYPE_CHECKING,
    Annotated,
    Literal,
    NewType,
    NotRequired,
    Protocol,
    Self,
    TextIO,
)
from unicodedata import normalize
from uuid import uuid4

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    with_config,
)
from typing_extensions import TypedDict
from unidiff.errors import UnidiffParseError
from unidiff.patch import PatchSet

from foreman.check_output import CheckEvidence, CheckOutput, check_reports
from foreman.container import (
    SETUP_SECONDS,
    ContainerHost,
    ContainerSpec,
    DockerHost,
    Mount,
)
from foreman.container import CheckLog as CheckLog
from foreman.container import ContainerUnavailable as ContainerUnavailable
from foreman.container import SetupFailed as SetupFailed
from foreman.container import TimedOut as TimedOut
from foreman.container import ended as ended
from foreman.contract import (
    CONTRACT_PATH,
    Contract,
    ContractError,
    parse_contract,
    protected,
    verify_directory,
)
from foreman.contracts import InvalidOutput
from foreman.credentials import (
    COMMAND_TIMEOUT,
    CredentialFailure,
    credentials,
    failure,
    git_auth,
    validate_remote,
)
from foreman.lanes import LaneAssignment
from foreman.redaction import redact, register_test_values
from foreman.review_context import ReviewContext, ReviewSide

if TYPE_CHECKING:
    from foreman.github import GitRead
    from foreman.stage_output import HumanAnswer, PlanState, SpecCandidate, StoredSlice

FULL_SHA = re.compile(r"[0-9a-fA-F]{40}")
VERIFY_SKILL_MOUNT = "verify-skill"
# How often a health command is asked again while its service comes up.
HEALTH_INTERVAL_SECONDS = 1
CommitSHA = NewType("CommitSHA", str)
# A command run in a container, allowed the seconds it is given.
RunIn = Callable[[str, float], int | TimedOut]


@dataclass(frozen=True)
class DetachedContainer:
    run: RunIn
    check: Callable[[], CheckEvidence]


def commit_sha(value: str) -> CommitSHA | None:
    return CommitSHA(value) if FULL_SHA.fullmatch(value) else None


def head_mismatch_detail(observed: str, verified: str) -> str:
    return (
        f"HEAD is {observed}, verification checked {verified}. "
        "Reset the PR branch to the verified commit.\n"
        f"  git reset --keep {verified}\n"
        "Then rerun the same command. New commits need a new run."
    )


class WorkspaceError(RuntimeError):
    pass


class InvalidVerifySkill(WorkspaceError):
    """The pinned verify skill directory cannot be supplied to a worker."""


class ImplementationRejected(WorkspaceError):
    """Recoverable implementation history mismatch; keep the checkout."""


class UnrecognizedCheckout(WorkspaceError):
    """The checkout holds work Foreman does not recognize as its own, so it is preserved (dirty_worktree)."""


def dirty_report(checkout: Path, cause: str, paths: Collection[str]) -> str:
    """The dirty_worktree detail the status comment shows: what differs, the checkout's path and each path that differs."""
    named = f" Paths that differ: {', '.join(sorted(paths))}." if paths else ""
    return f"{cause} The checkout {checkout} is preserved.{named}"


class ImplementationCandidate(TypedDict):
    tree: str


class BaseMerge(BaseModel, frozen=True, extra="forbid"):
    """Merge confirmed a conflict with the base, so prepare merges the base head into the owned branch (merge B).

    Empty until the merge starts. Then it names the merge's second parent and the files Git could not merge."""

    head: str = ""
    unmerged: list[str] = []


class WorkState(BaseModel, frozen=True, extra="forbid"):
    branch: str = ""
    base: str = ""
    attempt_head: str = ""
    # The builder returned for this round. The fingerprint names the edits the attempt owns.
    built: bool = False
    owned: str = ""
    candidate: ImplementationCandidate | None = None
    head_sha: str | None = None
    published_head: str | None = None
    repair_head: str | None = None
    base_merge: BaseMerge | None = None

    def moved_to(self, head: str | None, *, conflict: bool = False) -> "WorkState":
        """The handoff to Implement for a repair: it fetches a moved PR head and rebuilds on it, or merges the base on a conflict."""
        return WorkState(
            branch=self.branch,
            base=self.base,
            published_head=self.published_head,
            repair_head=head,
            base_merge=BaseMerge() if conflict else self.base_merge,
        )

    def misplaced(self, root: Path, worktree: "WorktreeState") -> str | None:
        """The dirty_worktree report of a checkout that is not on the owned branch at the attempt's parent, or None when it is."""
        if (worktree.branch, worktree.head) == (self.branch, self.attempt_head):
            return None
        return dirty_report(
            root,
            f"The checkout is on {worktree.branch or 'no branch'} at {worktree.head}, not on the owned branch "
            f"{self.branch} at the attempt's parent {self.attempt_head}. Put the checkout back on {self.branch} at "
            f"{self.attempt_head}, keeping its files, then add Ready, which makes this test again before it calls any "
            "worker.",
            (),
        )


class RelatedCheckout(BaseModel, frozen=True, extra="forbid"):
    """A related repository the contract names, pinned at admission to its default-branch head and checked out read-only."""

    repository: str
    commit: str
    checkout: str


class WorktreeInspectionFailed(WorkspaceError):
    def __init__(
        self, message: str, *, status: int | None = None, rate_limited: bool = False
    ):
        super().__init__(message)
        self.status, self.rate_limited = status, rate_limited or status == 429


class RelatedServiceFailed(ContainerUnavailable):
    """A related repository's start command that did not start its service in the container (item 4)."""

    def __init__(self, repository: str, detail: str):
        super().__init__(detail)
        self.repository = repository


@dataclass(frozen=True)
class WorktreeState:
    head: str
    clean: bool
    branch: str | None
    changed_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReviewDiff:
    command: str
    patch: str


ReviewLine = Annotated[
    tuple[str, int], BeforeValidator(TypeAdapter(tuple[object, ...]).validate_python)
]


@with_config(ConfigDict(extra="forbid"))
class ReviewScopeRecord(TypedDict):
    command: str
    inline: list[ReviewLine] | None


@dataclass(frozen=True)
class ReviewScope:
    command: str
    # None when the review patch cannot be parsed, so no finding has an inline anchor.
    inline: frozenset[tuple[str, int]] | None

    @property
    def commands(self) -> tuple[str, ...]:
        return tuple(
            line.strip()
            for line in self.command.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )

    def record(self) -> ReviewScopeRecord:
        return {
            "command": self.command,
            "inline": None if self.inline is None else sorted(self.inline),
        }


def added_lines(patch: str) -> frozenset[tuple[str, int]] | None:
    try:
        files = PatchSet(patch)
    except UnidiffParseError:
        return None
    return frozenset(
        (file.path, line.target_line_no)
        for file in files
        if not file.is_removed_file
        for hunk in file
        for line in hunk
        if line.is_added and line.target_line_no is not None
    )


def changed_paths(raw: bytes) -> tuple[frozenset[str], frozenset[str]]:
    """Read --name-status -z output as changed paths on base and head."""
    base: set[str] = set()
    head: set[str] = set()
    if not raw:
        return frozenset(), frozenset()
    if not raw.endswith(b"\0"):
        raise WorktreeInspectionFailed("Unterminated name-status record.")
    fields = iter(raw[:-1].split(b"\0"))
    try:
        for status in fields:
            if re.fullmatch(rb"(?:[ADMT]|[RC][0-9]+)", status) is None:
                raise WorktreeInspectionFailed(
                    f"Unknown name-status status: {status!r}."
                )
            path = next(fields)
            target = next(fields) if status.startswith((b"R", b"C")) else path
            if not path or not target:
                raise WorktreeInspectionFailed("Empty name-status path.")
            if status[:1] in (b"D", b"M", b"T", b"R"):
                base.add(os.fsdecode(path))
            if status[:1] in (b"A", b"M", b"T", b"R", b"C"):
                head.add(os.fsdecode(target))
    except StopIteration as exc:
        raise WorktreeInspectionFailed("Incomplete name-status record.") from exc
    return frozenset(base), frozenset(head)


def line_counts(raw: bytes, revision: str) -> dict[str, int]:
    lines: dict[str, int] = {}
    prefix = os.fsencode(revision) + b":"
    records = iter(raw.split(b"\0"))
    path = next(records)
    for record in records:
        count, newline, next_path = record.partition(b"\n")
        if not newline or not path.startswith(prefix) or not count.isdigit():
            raise WorktreeInspectionFailed("Malformed git grep line-count record.")
        lines[os.fsdecode(path[len(prefix) :])] = int(count)
        path = next_path
    if path:
        raise WorktreeInspectionFailed("Unterminated git grep line-count record.")
    return lines


PathKind = Literal["absent", "file", "directory", "symlink", "submodule"]
TREE_MODES: dict[bytes, PathKind] = {
    b"100644": "file",
    b"100755": "file",
    b"040000": "directory",
    b"120000": "symlink",
    b"160000": "submodule",
}


def repository_parts(path: str) -> list[str] | None:
    """A repository-relative path's components, or None for a path that is absolute, empty or has '.' or '..'."""
    parts = path.split("/")
    return (
        None
        if "\\" in path
        or "\0" in path
        or any(part in {"", ".", ".."} for part in parts)
        else parts
    )


class LargePlanIndex(TypedDict):
    base: str
    brief: str
    drawing: str
    glossary: str
    decisions: str
    projection: str
    keep_or_drop: str
    slices: str
    trace: NotRequired[str]
    fixture: str
    starting_state: str
    lanes: NotRequired[Annotated[list[LaneAssignment], Field(min_length=1)]]
    integration: NotRequired[object]


@dataclass(frozen=True)
class LargePlan:
    drawing: str
    index: str
    preapproved: bool = False

    @classmethod
    def from_body(cls, body: str) -> Self | None:
        fields = body.partition("\n")[0].split()
        if fields[:2] != ["large", "plan"]:
            return None
        preapproved = fields[2:3] == ["approved"]
        fields = fields[3:] if preapproved else fields[2:]
        if (
            len(fields) != 2
            or commit_sha(fields[0]) is None
            or repository_parts(fields[1]) is None
        ):
            raise InvalidOutput(
                "Use large plan [approved] <full commit SHA> <plan index path> on the issue body's first line."
            )
        return cls(fields[0].lower(), fields[1], preapproved)

    @classmethod
    def from_request(cls, request: str) -> Self | None:
        return cls.from_body(request.partition("\n\n")[2])

    def read(self, workspace: "Workspace", base: str) -> LargePlanIndex:
        index, _ = self._read(workspace, base)
        return index

    @staticmethod
    def approval_revision(candidate: str) -> str:
        from foreman.stage_output import spec_digest

        return spec_digest(["large plan preapproval", candidate])

    @classmethod
    def owner_approved(cls, plan: "PlanState") -> bool:
        if plan.spec_candidate is None:
            return False
        candidate = plan.spec_candidate["revision"]
        revision = cls.approval_revision(candidate)
        return any(
            qa["stage"] == "spec_check"
            and qa.get("candidate") == candidate
            and qa.get("revision") == revision
            for qa in plan.human_qa
        )

    def record_approval(self, candidate: "SpecCandidate", owner: str) -> "HumanAnswer":
        from foreman.redaction import register_public_digests, register_public_shas

        target = candidate.target
        assert target is not None
        base, digest = target["base"], candidate.revision
        register_public_shas((self.drawing, base))
        register_public_digests((digest,))
        return {
            "stage": "spec_check",
            "question": f"Owner pre-approval by {owner} on issue #{target['issue']} for `{self.drawing}:{self.index}` at base `{base}`.",
            "answer": f"approve {self.drawing} {base} {digest}",
            "revision": self.approval_revision(digest),
            "candidate": digest,
        }

    def check_replay(
        self,
        workspace: "Workspace",
        index: LargePlanIndex,
        base: str,
        verify_skill: str,
    ) -> None:
        from foreman.replay_rig import read_replay_pins

        if len(index.get("lanes", [])) > 1:
            read_replay_pins(
                workspace,
                base,
                self.drawing,
                verify_skill,
                index["fixture"],
                index["starting_state"],
            )

    def read_slices(
        self, workspace: "Workspace", index: LargePlanIndex, *, disjoint: bool = False
    ) -> list["StoredSlice"]:
        from foreman.stage_output import StoredSlice

        path = index["slices"]
        contents = workspace.tracked_file(self.drawing, path)
        if contents is None:
            raise InvalidOutput(
                f"Correct slices in {self.index}: {path} must be a tracked file at {self.drawing}."
            )
        try:
            slices = TypeAdapter(list[StoredSlice]).validate_python(
                yaml.safe_load(contents)
            )
        except (UnicodeError, yaml.YAMLError, ValidationError) as exc:
            raise InvalidOutput(f"{path}: {exc}") from exc
        if len(index.get("lanes", [])) > 1 and (
            missing := [
                item.title for item in slices if "files" not in item.model_fields_set
            ]
        ):
            raise InvalidOutput("Declare exact files for " + ", ".join(missing) + ".")
        if disjoint:
            owners: dict[str, str] = {}
            for item in slices:
                for path in item.files:
                    owner = owners.setdefault(path, item.title)
                    if owner != item.title:
                        raise InvalidOutput(
                            f"{path} is declared by both {owner} and {item.title}."
                        )
        return slices

    def approval_question(
        self, workspace: "Workspace", index: LargePlanIndex, expected: str
    ) -> str:
        contents = workspace.tracked_file(self.drawing, index["keep_or_drop"])
        assert contents is not None
        text = re.split(
            r"^ {0,3}(?:`{3,}|~{3,}|#{1,6}[ \t]+(?:probes\b|negative controls\b|(?:executable )?source inventory\b))",
            contents.decode(),
            maxsplit=1,
            flags=re.MULTILINE | re.IGNORECASE,
        )[0]
        if heading := re.search(
            r"^ {0,3}(#{1,6})[ \t]+keep[- ]or[- ]drop\b",
            text,
            re.MULTILINE | re.IGNORECASE,
        ):
            following = re.split(
                rf"^ {{0,3}}#{{1,{len(heading[1])}}}[ \t]+",
                text[heading.end() :],
                maxsplit=1,
                flags=re.MULTILINE,
            )[0]
            text = text[heading.start() : heading.end()] + following
        summary = text.strip()
        return (
            "Approve this drawing and base comparison?\n\n"
            + (f"{summary}\n\n" if 0 < len(summary) <= 12_000 else "")
            + f"Full keep-or-drop file at `{self.drawing}:{index['keep_or_drop']}`.\n\n"
            f"Reply with `{expected}` or `cancel`."
        )

    def _read(
        self, workspace: "Workspace", base: str
    ) -> tuple[LargePlanIndex, dict[str, bytes]]:
        data = workspace.tracked_file(self.drawing, self.index)
        if data is None:
            raise InvalidOutput(
                f"Add a plan index at {self.index} in the drawing commit {self.drawing}."
            )
        try:
            index = TypeAdapter(LargePlanIndex).validate_python(
                yaml.safe_load(data), strict=True
            )
        except (UnicodeError, yaml.YAMLError, ValidationError) as exc:
            raise InvalidOutput(
                f"Correct the large-plan index at {self.drawing}:{self.index}: {exc}"
            ) from exc
        files = {self.index: data}
        if index["base"] != base:
            files[index["slices"]] = self._read_advanced_slices(workspace, base, index)
        multiple = len(index.get("lanes", [])) > 1
        if not multiple and "trace" not in index:
            raise InvalidOutput(f"Add the trace path to {self.index}.")
        for key, path in index.items():
            if (
                key in {"base", "lanes", "integration"}
                or (multiple and key == "trace")
                or not isinstance(path, str)
                or path in files
            ):
                continue
            content = workspace.tracked_file(self.drawing, path)
            if content is None:
                raise InvalidOutput(
                    f"Correct {key} in {self.index}: {path} must be a tracked file at {self.drawing}."
                )
            files[path] = content
        return index, files

    def _read_advanced_slices(
        self, workspace: "Workspace", base: str, index: LargePlanIndex
    ) -> bytes:
        from foreman.stage_output import StoredSlice

        pinned = index["base"]
        reconcile = f"Reconcile the drawing against the admitted base {base}."
        if workspace.contains_commit(base, pinned) is not True:
            raise InvalidOutput(
                f"{reconcile} The indexed base {pinned} is not an ancestor."
            )
        path = index["slices"]
        indexed = workspace.tracked_file(self.drawing, path)
        if indexed is None:
            raise InvalidOutput(f"{reconcile} Track {path} at {self.drawing}.")
        try:
            slices = TypeAdapter(list[StoredSlice]).validate_python(
                yaml.safe_load(indexed)
            )
        except (UnicodeError, yaml.YAMLError, ValidationError) as exc:
            raise InvalidOutput(f"{reconcile} Correct {path}: {exc}") from exc
        if not slices or any("files" not in item.model_fields_set for item in slices):
            raise InvalidOutput(
                f"{reconcile} {path} must list slices with an explicit files field on each."
            )

        declared = {path for item in slices for path in item.files}
        changed = workspace.changed_files(pinned, base)
        contract = workspace.tracked_file(base, CONTRACT_PATH)
        verify_skill = ""
        problems: list[str] = []
        try:
            if contract is not None:
                verify_skill = parse_contract(contract).verify_skill
            elif workspace.tracked_path(base, CONTRACT_PATH) != "absent":
                raise ContractError("must be a tracked regular file")
        except ContractError as exc:
            problems.append(f"Invalid {CONTRACT_PATH} at that base: {exc}.")
        conflicts = sorted(
            path
            for path in changed
            if path in declared or protected(path, verify_skill)
        )
        if conflicts:
            problems.append(f"Conflicting changed paths: {', '.join(conflicts)}.")
        if problems:
            raise InvalidOutput(" ".join([reconcile, *problems]))
        return indexed

    def trace_inputs(self, workspace: "Workspace", base: str) -> dict[str, list[str]]:
        index, files = self._read(workspace, base)
        try:
            return {
                key: [path, files[path].decode("utf-8")]
                for key, path in (
                    ("drawing", index["drawing"]),
                    ("projection", index["projection"]),
                    ("fixture", index["fixture"]),
                    ("starting_state", index["starting_state"]),
                )
            }
        except UnicodeError as exc:
            raise InvalidOutput(
                f"The trace inputs at {self.drawing} must be UTF-8: {exc}"
            ) from exc

    def export(
        self, workspace: "Workspace", base: str
    ) -> tuple[Path, tuple[Path, ...]]:
        """Publish the exact indexed blobs together, without checking out any other files or running Git filters."""
        assert workspace.scratch is not None
        root = workspace.scratch.resolve() / "large-plan" / self.drawing
        _, files = self._read(workspace, base)
        try:
            if not root.is_dir():
                root.parent.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=root.parent) as directory:
                    pending = Path(directory) / "tree"
                    for relative, content in files.items():
                        path = pending / relative
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(content)
                        path.chmod(0o444)
                    pending.replace(root)
        except OSError as exc:
            raise WorkspaceError(
                f"Could not export the drawing at {self.drawing}: {exc}"
            ) from exc
        return root, tuple(root / path for path in files)

    def instructions(self, root: Path | None = None) -> str:
        index = (
            f"{self.drawing}:{self.index}"
            if root is None
            else f"{root / self.index} (read-only export of {self.drawing})"
        )
        return f"\n\nLarge plan. Read the index and its referenced files at the pinned drawing: {index}."


class Workspace(Protocol):
    root: Path
    scratch: Path | None
    skill_mounts: tuple[Path, ...]

    def prepare_container(self, *, base: str, log: CheckLog | None) -> None: ...
    def container_route(self, base: str) -> tuple[str, float]: ...
    def remove_container(
        self, *, unless: Callable[[], bool] = lambda: False
    ) -> None: ...
    def remove_leftover_containers(self) -> None: ...
    def run(
        self, command: str, *, base: str, log: CheckLog | None
    ) -> int | TimedOut: ...
    def demonstrate(
        self, command: str, files: Mapping[str, str], *, base: str, log: CheckLog | None
    ) -> int | TimedOut: ...
    @property
    def demonstrations(self) -> Path | None: ...
    def check(
        self, *, base: str, log: CheckLog | None, commit: str | None = None
    ) -> CheckEvidence: ...
    def container_at(
        self, commit: str, *, base: str, log: CheckLog | None
    ) -> AbstractContextManager[DetachedContainer]: ...
    def inspect(self) -> WorktreeState: ...
    def review_context(self, base: str, head: str) -> ReviewContext: ...
    def validate_origin(self, repo: str) -> None: ...
    def pin_base(self, base: str, *, observe: "GitRead | None" = None) -> str: ...
    def check_out_related(self, repo: str, branch: str) -> RelatedCheckout: ...
    def create_branch(self, branch: str, base: str, *, pinned: str = "") -> None: ...
    def refresh(self, branch: str, head: str) -> None: ...
    def base_head(self, base: str) -> str: ...
    def merge(self, head: str) -> list[str]: ...
    def abandon_merge(self, branch: str, parent: str, base_branch: str) -> None: ...
    def commit(self, message: str, *, allow_empty: bool = False) -> None: ...
    def committed(self, parents: Sequence[str], message: str) -> bool: ...
    def slice_history(self, base: str, head: str) -> list[tuple[str, str, str]]: ...
    def reconcile(
        self, parent: str, branch: str, base: str, *, allow_moved_head: bool = False
    ) -> ImplementationCandidate | None: ...
    def tree(self, head: str | None) -> str: ...
    def changed_files(self, base: str, tree: str) -> frozenset[str]: ...
    def changed_lines(self, base: str, tree: str) -> list[str]: ...
    def line_change_count(self, base: str, tree: str) -> int: ...
    def uncommit(self, parent: str) -> None: ...
    def fingerprint(self) -> str: ...
    def release(self, heads: Collection[str]) -> bool: ...
    def remote_head(self, branch: str) -> str | None: ...
    def push(self, branch: str, repo: str) -> None: ...
    def filesystem_path_key(self) -> Callable[[str], str]: ...
    def tracked_entries(self, base: str) -> dict[str, PathKind]: ...
    def tracked_path(self, base: str, path: str) -> PathKind | None: ...
    def tracked_file(self, base: str, path: str) -> bytes | None: ...
    def verify_skill_tree(self, base: str, entry: str) -> dict[str, bool]: ...
    def pin_verify_skill(self, base: str, entry: str) -> Path | None: ...
    def fetch_commit(self, revision: str) -> None: ...
    def contains_commit(self, base: str, commit: str) -> bool: ...
    def review_diff(self, base: str, head: str) -> ReviewDiff: ...
    def review_scope(self, base: str, head: str) -> ReviewScope: ...


def branch_command(branch: str, base: str) -> list[str]:
    return ["git", "switch", "-c", redact(branch), base]


def commit_commands(message: str, *, allow_empty: bool = False) -> list[list[str]]:
    options = ["--allow-empty"] if allow_empty else []
    return [["git", "add", "--all"], ["git", "commit", *options, "-m", redact(message)]]


def push_command(remote: str, branch: str, *, head: str | None = None) -> list[str]:
    ref = f"refs/heads/{redact(branch)}"
    return ["git", "push", "--no-follow-tags", remote, f"{head or ref}:{ref}"]


def lock_file(*key: str) -> Path:
    """One lock file per key for this user, in the XDG runtime directory, which neither TMPDIR nor XDG_STATE_HOME moves."""
    locks = (
        Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".cache")
        / "foreman-locks"
    )
    locks.mkdir(parents=True, exist_ok=True)
    return (
        locks
        / hashlib.sha256(
            json.dumps(list(key), separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
    )


# Git commands that write the shared clone's objects, refs or worktree list.
SHARED_WRITES = frozenset({"fetch", "push", "worktree", "init", "config"})
# Git's global options that take their value as the next argument, before the command.
VALUED_OPTIONS = frozenset(
    {
        "-c",
        "-C",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--config-env",
        "--attr-source",
    }
)
# Git commands that write a checkout's index, so each holds the index lock while it runs.
INDEX_WRITES = frozenset(
    {"add", "checkout", "commit", "merge", "read-tree", "reset", "switch", "write-tree"}
)
# Git's network commands get 30 seconds, and no more than an App token's command limit.
NETWORK_TIMEOUTS: dict[str, float] = {"fetch": 30, "push": 30, "ls-remote": 30}
# Git's reads get 10 seconds. Commits get 30, worktree create/remove get 120 (monorepo checkouts with dependencies), and merges run with no limit.
GIT_TIMEOUTS: dict[str, float | None] = {
    "commit": 30,
    "merge": None,
    "merge-tree": None,
    "worktree": 120,
}
# The base merge, the proof that a checkout holds exactly that merge and its abort read none of the host's Git configuration,
# so each sees the same merge on every host. Rerere would rewrite hunks that merge-tree leaves conflicted.
MERGE_ENVIRONMENT = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "2",
    "GIT_CONFIG_KEY_0": "rerere.enabled",
    "GIT_CONFIG_VALUE_0": "false",
    "GIT_CONFIG_KEY_1": "merge.conflictStyle",
    "GIT_CONFIG_VALUE_1": "merge",
}


def subcommand(args: Sequence[str]) -> str:
    """The Git command args run, after Git's global options."""
    options = iter(args)
    for arg in options:
        if arg in VALUED_OPTIONS:
            next(options, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def antigravity_root(scratch: Path) -> Path:
    """The run's host-only Antigravity state, beside the mounted scratch directory."""
    return scratch.with_name(f"{scratch.name}.antigravity")


def remove_scratch(path: Path | str, *, parent_fd: int | None = None) -> None:
    # Open only real directories and keep child operations relative to the open
    # parent so a symlink cannot redirect traversal or chmod outside scratch.
    try:
        fd = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
    except FileNotFoundError:
        if parent_fd is None:
            return
        raise
    except PermissionError:
        info = os.lstat(path, dir_fd=parent_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise
        mode = stat.S_IMODE(info.st_mode) | stat.S_IRWXU
        try:
            os.chmod(path, mode, dir_fd=parent_fd, follow_symlinks=False)
        except NotImplementedError:
            os.chmod(path, mode, dir_fd=parent_fd)
        fd = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
        )
    try:
        with os.scandir(fd) as scan:
            entries = list(scan)
        if entries and not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
            mode = stat.S_IMODE(os.fstat(fd).st_mode)
            os.fchmod(fd, mode | stat.S_IWUSR | stat.S_IXUSR)
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                remove_scratch(entry.name, parent_fd=fd)
            else:
                os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(path, dir_fd=parent_fd)


class LiveWorkspace:
    def __init__(
        self,
        root: Path,
        repo: str = "",
        *,
        clone: Path | None = None,
        clones: Path | None = None,
        related: Path | None = None,
        scratch: Path | None = None,
        containers: ContainerHost | None = None,
    ):
        self.root = root
        self.repo = repo
        self.clone = clone
        # A workspace that runs delivery names the shared clones, the run's own directory of related checkouts and the run's
        # scratch directory, which its attempt container mounts and where each worker call makes its attempt scratch.
        self.clones = clones
        self.related = related
        self.scratch = scratch
        self.skill_mounts: tuple[Path, ...] = ()
        self.containers: ContainerHost = containers or DockerHost()
        # The run's attempt container, built at its first use in this process.
        self._container: str | None = None
        self._urls: list[str] = []
        self._identity: dict[str, str] | None = None
        self._lock: TextIO | None = None
        self._review: tuple[tuple[str, str], ReviewScope, ReviewContext] | None = None

    @classmethod
    def for_run(
        cls,
        state_home: Path,
        repo: str,
        issue: int,
        *,
        saved: str | None = None,
        source: Path | None = None,
    ) -> "LiveWorkspace":
        """Select the run's checkout. Admission creates a new managed worktree at the pinned base."""
        owner, name = repo.lower().split("/")
        home = (state_home / "foreman").resolve()
        runs = home / "runs" / owner / name
        clones = home / "checkouts"
        checkout = Path(saved) if saved else source
        if checkout is None:
            checkout = runs / f"{issue}-{uuid4().hex}"
        # A saved managed checkout can also have the old issue-only name.
        managed = (
            (bool(saved) or source is None)
            and checkout.parent == runs
            and re.fullmatch(rf"{issue}(?:-[0-9a-f]{{32}})?", checkout.name) is not None
        )
        stem = checkout.name if managed else str(issue)
        return cls(
            checkout if managed else source or checkout,
            repo,
            clone=clones / owner / name if managed else None,
            clones=clones,
            related=runs / f"{stem}.related",
            scratch=runs / f"{stem}.scratch",
        )

    @property
    def _home(self) -> Path:
        # Before admission and after release, a managed workspace reads its repository through the shared clone.
        return (
            self.clone
            if self.clone is not None and not (self.root / ".git").exists()
            else self.root
        )

    @contextmanager
    def _shared(self) -> Generator[None]:
        """Hold the repository lock while writing the shared clone. It is short, blocking and never passed to workers."""
        if self.clone is None or self._lock is not None:
            yield
            return
        with lock_file("repo", self.repo.lower()).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._lock = lock
            try:
                yield
            finally:
                self._lock = None

    @property
    def _label(self) -> str:
        # The run's containers carry its checkout's path, which one issue's run holds at a time under the issue lock.
        return str(self.root.resolve())

    def _contract(self, base: str) -> Contract:
        """The contract at the run's pinned base, which admission validated."""
        text = self.tracked_file(base, CONTRACT_PATH)
        if text is None:
            raise WorktreeInspectionFailed(
                f"The pinned base {base} tracks no {CONTRACT_PATH}."
            )
        return parse_contract(text)

    def _build(self, checkout: Path, contract: Contract, log: CheckLog | None) -> str:
        """A fresh container for the checkout, from the contract's image, with each setup command run in order in the checkout.
        It has thirty minutes to be ready, from the start of the image pull to the end of the last setup command."""
        deadline = time.monotonic() + SETUP_SECONDS
        values = {
            name: os.environ.get(f"FOREMAN_TEST_{name}", "")
            for name in contract.secrets
        }
        if missing := [
            f"FOREMAN_TEST_{name}"
            for name, value in values.items()
            if not value.strip()
        ]:
            raise SetupFailed(
                f"{', '.join(missing)} is not set on the Foreman host. Set each to the secret's test value "
                "in the environment Foreman runs in, then add Ready."
            )
        # Registered before anything runs in the container, so no text Foreman writes from now on holds a value.
        register_test_values(values.values())
        # Each related repository's checkout, pinned at admission, is mounted read-only with its Git directory (item 4).
        related = [
            (item, self._related_root(item.repository))
            for item in contract.related_repositories
        ]
        mounts = [Mount(checkout), Mount(self._common_dir(checkout), read_only=True)]
        if self.scratch:
            self.scratch.mkdir(parents=True, exist_ok=True)
            mounts.append(Mount(self.scratch))
        if checkout == self.root:
            if self.scratch:
                skill_root = self.scratch / VERIFY_SKILL_MOUNT
                skill_root.mkdir(exist_ok=True)
                mounts.append(Mount(skill_root, read_only=True))
            mounts.extend(Mount(root, read_only=True) for root in self.skill_mounts)
        mounts.extend(
            mount
            for _, root in related
            for mount in (
                Mount(root, read_only=True),
                Mount(self._common_dir(root), read_only=True),
            )
        )
        if self.scratch and (drawings := self.scratch / "large-plan").is_dir():
            mounts.append(Mount(drawings, read_only=True))
        name = self.containers.create(
            ContainerSpec(self._label, contract.image, checkout, tuple(mounts), values),
            deadline - time.monotonic(),
        )
        try:
            # The container host shares only some host paths, such as the home directory under colima. Docker refuses a path
            # it cannot see, or mounts it empty.
            if (
                self.containers.run(
                    name,
                    "test -e .git",
                    cwd=checkout,
                    log=None,
                    timeout=max(1.0, deadline - time.monotonic()),
                )
                != 0
            ):
                raise ContainerUnavailable(
                    f"The checkout {checkout} is empty inside the container: its .git is not there. "
                    "Keep Foreman's state under a path the container host shares."
                )
            for command in contract.setup:
                output = CheckOutput(log)
                result = self.containers.run(
                    name,
                    command,
                    cwd=checkout,
                    log=output,
                    timeout=max(0.0, deadline - time.monotonic()),
                )
                if isinstance(result, TimedOut):
                    raise SetupFailed(
                        f"Setup command {command!r} was still running when the thirty minutes a container "
                        f"has to be ready ran out.\n\n{output.text}"
                    )
                if result:
                    raise SetupFailed(
                        f"Setup command {command!r} exited with {result}.\n\n{output.text}"
                    )
            if contract.network == "setup":
                self.containers.isolate(name)
            # Each related service starts from its checkout, answers its health command within its own time limit and keeps
            # running for the workers that use it.
            for item, root in related:
                launched = self.containers.run(
                    name,
                    f"({item.start}) >/dev/null 2>&1 &",
                    cwd=root,
                    log=None,
                    timeout=max(1.0, deadline - time.monotonic()),
                )
                if launched != 0:
                    raise RelatedServiceFailed(
                        item.repository,
                        f"The start command {item.start!r} of the related repository {item.repository} "
                        f"{ended(launched)} in its checkout {root}",
                    )
                up = time.monotonic() + item.timeout_seconds
                while (
                    self.containers.run(
                        name,
                        item.health,
                        cwd=root,
                        log=None,
                        timeout=max(1.0, up - time.monotonic()),
                    )
                    != 0
                ):
                    if time.monotonic() >= up:
                        raise RelatedServiceFailed(
                            item.repository,
                            f"The health command {item.health!r} of the related repository {item.repository} "
                            f"did not answer within {item.timeout_seconds} seconds of {item.start!r}",
                        )
                    time.sleep(HEALTH_INTERVAL_SECONDS)
        except BaseException:
            self.containers.stop([name])
            raise
        return name

    def _common_dir(self, checkout: Path) -> Path:
        return Path(
            os.fsdecode(
                self._git(
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                    cwd=checkout,
                )
            ).removesuffix("\n")
        )

    def _related_root(self, repo: str) -> Path:
        """Where the run checks out a related repository, in the run's related directory."""
        assert self.related is not None
        owner, name = repo.lower().split("/")
        return self.related / owner / name

    def prepare_container(self, *, base: str, log: CheckLog | None) -> None:
        """Build the run's container when this process has none, or the one it had is gone, first removing any container a
        cut-off process left with the run's label."""
        if self._container is not None and self.containers.running(self._container):
            return
        self._container = None
        self.remove_leftover_containers()
        self._container = self._build(self.root, self._contract(base), log)

    def container_route(self, base: str) -> tuple[str, float]:
        """The run's container, built when this process has none, and the seconds each command in it is allowed."""
        self.prepare_container(base=base, log=None)
        assert self._container is not None
        return self._container, self._contract(base).check_timeout_seconds

    def remove_container(self, *, unless: Callable[[], bool] = lambda: False) -> None:
        """Remove the run's container, when this process built one, unless the condition holds then."""
        if self._container is not None and not unless():
            self.containers.stop([self._container])
            self._container = None

    def remove_leftover_containers(self) -> None:
        """Remove every container with the run's label, which only a cut-off process can have left."""
        self._container = None
        self.containers.stop(self.containers.leftovers(self._label))

    def _exec(
        self,
        name: str,
        checkout: Path,
        command: str,
        seconds: float,
        log: CheckLog | None,
    ) -> int | TimedOut:
        result = self.containers.run(
            name, command, cwd=checkout, log=log, timeout=seconds
        )
        if (
            result != 0
            and not isinstance(result, TimedOut)
            and not self.containers.running(name)
        ):
            raise ContainerUnavailable(
                f"The container that ran {command!r} is gone, so its exit is no check result. "
                "Add Ready to build a new one."
            )
        return result

    def run(self, command: str, *, base: str, log: CheckLog | None) -> int | TimedOut:
        """Run the command in the run's container, allowed the contract's check_timeout_seconds. A command ended at its limit
        does not end what it started, so its container is removed and the next use builds a new one."""
        self.prepare_container(base=base, log=log)
        return self._run_prepared(
            command, self._contract(base).check_timeout_seconds, log
        )

    def _run_prepared(
        self, command: str, seconds: float, log: CheckLog | None
    ) -> int | TimedOut:
        assert self._container is not None
        result = self._exec(self._container, self.root, command, seconds, log)
        if isinstance(result, TimedOut):
            self.remove_container()
        return result

    @property
    def demonstrations(self) -> Path | None:
        """Where a review demonstration's test files land: the run's scratch, which its container mounts, outside the checkout."""
        return self.scratch / "demonstrations" if self.scratch else None

    def demonstrate(
        self, command: str, files: Mapping[str, str], *, base: str, log: CheckLog | None
    ) -> int | TimedOut:
        """Write a review demonstration's test files under the demonstration directory, so nothing commits them, then run its
        command in the run's container at the checked-out head."""
        if files and self.demonstrations is None:
            raise ContainerUnavailable(
                "The run has no scratch directory for a demonstration's test file."
            )
        for path, content in files.items():
            assert self.demonstrations is not None
            target = self.demonstrations / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        return self.run(command, base=base, log=log)

    @contextmanager
    def detached_checkout(self, commit: str) -> Generator[Path]:
        with TemporaryDirectory(
            prefix=f"{self.root.name}.base-", dir=self.root.parent
        ) as directory:
            checkout = Path(directory) / "checkout"
            with self._shared():
                self._git(
                    "worktree", "add", "--quiet", "--detach", str(checkout), commit
                )
            try:
                yield checkout
            finally:
                with self._shared():
                    self._git("worktree", "remove", "--force", str(checkout))

    @contextmanager
    def container_at(
        self, commit: str, *, base: str, log: CheckLog | None
    ) -> Generator[DetachedContainer]:
        """Run checks against a separate detached checkout in a disposable container."""
        contract = self._contract(base)
        with self.detached_checkout(commit) as checkout:
            name = self._build(checkout, contract, log)
            try:

                def run(command: str, seconds: float) -> int | TimedOut:
                    return self._exec(name, checkout, command, seconds, log)

                yield DetachedContainer(
                    run,
                    lambda: check_reports(
                        checkout,
                        contract.reports,
                        lambda: run(contract.check, contract.check_timeout_seconds),
                    ),
                )
            finally:
                self.containers.stop([name])

    def check(
        self, *, base: str, log: CheckLog | None, commit: str | None = None
    ) -> CheckEvidence:
        if commit is not None:
            with self.container_at(commit, base=base, log=log) as container:
                return container.check()
        self.prepare_container(base=base, log=log)
        contract = self._contract(base)
        return check_reports(
            self.root,
            contract.reports,
            lambda: self._run_prepared(
                contract.check, contract.check_timeout_seconds, log
            ),
        )

    def inspect(self) -> WorktreeState:
        head = os.fsdecode(self._git("rev-parse", "HEAD")).strip()
        if commit_sha(head) is None:
            raise WorktreeInspectionFailed("Git did not report a full 40-hex HEAD SHA.")
        status = self._git(
            "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"
        )
        paths = tuple(os.fsdecode(entry[3:]) for entry in status.split(b"\0") if entry)
        branch = os.fsdecode(self._git("branch", "--show-current")).strip()
        return WorktreeState(head, not paths, branch or None, paths)

    def filesystem_path_key(self) -> Callable[[str], str]:
        ignore_case, precompose = (
            self._git("config", "--bool", "--get", setting, allowed_returncodes=(0, 1))
            == b"true\n"
            for setting in ("core.ignoreCase", "core.precomposeUnicode")
        )

        def key(path: str) -> str:
            path = path.casefold() if ignore_case else path
            return normalize("NFC", path) if precompose else path

        return key

    def tracked_entries(self, base: str) -> dict[str, PathKind]:
        listing = self._git(
            "--no-replace-objects", "ls-tree", "-rtz", "--full-tree", base
        )
        return {
            os.fsdecode(name): TREE_MODES[meta.split(b" ", 1)[0]]
            for meta, _, name in (
                entry.partition(b"\t") for entry in listing.split(b"\0") if entry
            )
        }

    def tracked_path(self, base: str, path: str) -> PathKind | None:
        """What the commit tracks at the path, or None when repository_parts refuses it. A path under a tracked symlink or
        submodule is that symlink or submodule, since the path resolves through it."""
        if (parts := repository_parts(path)) is None:
            return None
        prefixes = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
        listing = self._git(
            "--no-replace-objects",
            "--literal-pathspecs",
            "ls-tree",
            "-t",
            "--full-tree",
            "-z",
            base,
            "--",
            *prefixes,
        )
        modes = {
            os.fsdecode(name): meta.split(b" ", 1)[0]
            for meta, _, name in (
                entry.partition(b"\t") for entry in listing.split(b"\0") if entry
            )
        }
        for prefix in prefixes[:-1]:
            if (kind := TREE_MODES.get(modes.get(prefix, b""))) in (
                "symlink",
                "submodule",
            ):
                return kind
            if kind != "directory":
                return "absent"
        return TREE_MODES[modes[path]] if path in modes else "absent"

    def tracked_file(self, base: str, path: str) -> bytes | None:
        """The content of a Git-tracked regular file at the commit, or None when the commit tracks no such file."""
        if self.tracked_path(base, path) != "file":
            return None
        return self._git("--no-replace-objects", "cat-file", "blob", f"{base}:{path}")

    def verify_skill_tree(self, base: str, entry: str) -> dict[str, bool]:
        """The regular files in the pinned skill directory, keyed by path with their executable bit."""
        directory = verify_directory(entry)
        if not directory:
            raise InvalidVerifySkill(
                f"the verify skill {entry} must be in a dedicated directory below the checkout root"
            )
        if self.tracked_path(base, entry) != "file":
            raise InvalidVerifySkill(
                f"the verify skill {entry} that the contract names is not a tracked regular file at the base commit {base}"
            )
        listing = self._git(
            "--no-replace-objects",
            "--literal-pathspecs",
            "ls-tree",
            "-rz",
            "--full-tree",
            base,
            "--",
            directory,
        )
        files: dict[str, bool] = {}
        for record in filter(None, listing.split(b"\0")):
            metadata, _, name = record.partition(b"\t")
            mode = metadata.split(b" ", 1)[0]
            path = os.fsdecode(name)
            if TREE_MODES[mode] != "file":
                raise InvalidVerifySkill(
                    f"the verify skill directory contains {path}, a tracked {TREE_MODES[mode]} at {base}"
                )
            files[path] = mode == b"100755"
        return files

    def pin_verify_skill(self, base: str, entry: str) -> Path:
        """Materialize the pinned skill atomically in the run's read-only container mount."""
        if self.scratch is None:
            raise InvalidVerifySkill(
                "Verify needs the run's scratch directory for its pinned skill."
            )
        mount = self.scratch.resolve() / VERIFY_SKILL_MOUNT
        root = mount / base
        try:
            if not root.exists():
                files = self.verify_skill_tree(base, entry)
                mount.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=mount) as temp:
                    export = Path(temp) / "tree"
                    for path, executable in files.items():
                        blob = self.tracked_file(base, path)
                        if blob is None:
                            raise InvalidVerifySkill(
                                f"The pinned verify skill file {path} is missing at {base}."
                            )
                        copy = export / path
                        copy.parent.mkdir(parents=True, exist_ok=True)
                        copy.write_bytes(blob)
                        copy.chmod(0o555 if executable else 0o444)
                    for directory in export.rglob("*"):
                        if directory.is_dir():
                            directory.chmod(0o555)
                    export.rename(root)
            root.chmod(0o555)
        except OSError as exc:
            raise InvalidVerifySkill(
                f"Could not copy the verify skill {entry} at {base}: {exc}"
            ) from exc
        return root

    def fetch_commit(self, revision: str) -> None:
        if commit_sha(revision) is None:
            raise WorkspaceError(
                f"Expected a full drawing commit SHA, got {revision!r}."
            )
        self._git(
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "origin",
            revision,
            cwd=self._home,
        )
        self._git(
            "--no-replace-objects",
            "rev-parse",
            "--verify",
            f"{revision}^{{commit}}",
            cwd=self._home,
        )

    def contains_commit(self, base: str, commit: str) -> bool:
        if commit_sha(commit) is None:
            return False
        kind = self._git(
            "--no-replace-objects",
            "cat-file",
            "--batch-check=%(objecttype)",
            input_paths=os.fsencode(commit + "\n"),
        )
        return kind == b"commit\n" and self._git(
            "--no-replace-objects",
            "merge-base",
            base,
            commit,
            allowed_returncodes=(0, 1),
        ).strip() == os.fsencode(commit.lower())

    def validate_origin(self, repo: str) -> None:
        if self.clone is not None:
            # Foreman owns the shared clone. Init and configuration are idempotent, so an interrupted creation completes.
            with self._shared():
                self.clone.mkdir(parents=True, exist_ok=True)
                self._git("init", "--quiet", "--template=", cwd=self.clone)
                self._git(
                    "config",
                    "remote.origin.url",
                    f"https://github.com/{repo}",
                    cwd=self.clone,
                )
                self._git(
                    "config",
                    "remote.origin.fetch",
                    "+refs/heads/*:refs/remotes/origin/*",
                    cwd=self.clone,
                )
        self._urls = self._validate_remote(repo)

    def base_head(self, base: str, *, observe: "GitRead | None" = None) -> str:
        """Fetch the base branch and return its head."""
        base_ref = f"refs/remotes/origin/{base}"

        def fetch() -> None:
            self._git(
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--refmap=",
                "origin",
                f"+refs/heads/{base}:{base_ref}",
                cwd=self._home,
            )

        if observe is None:
            fetch()
        else:
            observe(fetch)
        return os.fsdecode(
            self._git("rev-parse", "--verify", f"{base_ref}^{{commit}}", cwd=self._home)
        ).strip()

    def pin_base(self, base: str, *, observe: "GitRead | None" = None) -> str:
        with self._shared():
            pinned = self.base_head(base, observe=observe)
            if self.clone is not None:
                # Only admission pins a base, so this allocates the run's checkout exactly once.
                listed = self._git(
                    "worktree", "list", "--porcelain", "-z", cwd=self.clone
                ).split(b"\0")
                if (
                    self.root.exists()
                    and os.fsencode(f"worktree {self.root}") in listed
                ):
                    # A crash before the admission checkpoint left the worktree. Nothing has edited it yet.
                    self._git("checkout", "--quiet", "--detach", pinned)
                else:
                    # Git adds into a missing or empty directory and refuses anything else, which is preserved.
                    self._git("worktree", "prune", cwd=self.clone)
                    self._git(
                        "worktree",
                        "add",
                        "--quiet",
                        "--detach",
                        str(self.root),
                        pinned,
                        cwd=self.clone,
                    )
        return pinned

    def check_out_related(self, repo: str, branch: str) -> RelatedCheckout:
        """Pin a related repository at its branch head in a worktree of that repository's shared clone, in the run's related directory."""
        assert self.clones is not None
        owner, name = repo.lower().split("/")
        related = LiveWorkspace(
            self._related_root(repo), repo, clone=self.clones / owner / name
        )
        related.validate_origin(repo)
        return RelatedCheckout(
            repository=repo, commit=related.pin_base(branch), checkout=str(related.root)
        )

    def release(self, heads: Collection[str]) -> bool:
        """Remove a finished run's managed worktree, with its scratch directory, when it is clean at a head the run recorded."""
        if self.clone is None or not self.root.exists():
            return False
        observed = self.inspect()
        if not observed.clean or observed.head not in heads:
            return False
        with self._shared():
            self._git("worktree", "remove", str(self.root), cwd=self.clone)
        if self.scratch is not None:
            for path in (antigravity_root(self.scratch), self.scratch):
                try:
                    remove_scratch(path)
                except OSError as exc:
                    raise WorkspaceError(
                        f"could not remove scratch {path}: {exc}"
                    ) from exc
        return True

    def create_branch(self, branch: str, base: str, *, pinned: str = "") -> None:
        branch = redact(branch)
        refs = self._git("for-each-ref", "--format=%(refname)", f"refs/heads/{branch}")
        exists = f"refs/heads/{branch}" in os.fsdecode(refs).splitlines()
        if (
            exists
            and os.fsdecode(self._git("branch", "--show-current")).strip() == branch
        ):
            return
        head = pinned or self.pin_base(base)
        if exists:
            existing = os.fsdecode(
                self._git("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
            ).strip()
            if existing != head:
                raise WorktreeInspectionFailed(
                    f"Branch {branch} at {existing} differs from origin/{base} at {head}. Checkout preserved. "
                    f"Switch to {branch} to reuse it, or delete that branch before rerunning."
                )
            self._git("switch", branch)
        else:
            self._git(*branch_command(branch, head)[1:])

    def refresh(self, branch: str, head: str) -> None:
        current = self.inspect()
        if not current.clean or current.branch != branch:
            raise WorkspaceError(
                "Restore a clean PR branch before adopting its repaired head."
            )
        self._git("fetch", "--no-tags", "origin", f"refs/heads/{branch}")
        fetched = os.fsdecode(self._git("rev-parse", "FETCH_HEAD")).strip()
        if fetched != head:
            raise WorkspaceError(
                "PR head changed during fetch. Resume with a fresh observation."
            )
        self.fast_forward(fetched)

    def merge(self, head: str) -> list[str]:
        """Start merging head into the branch without committing, and name the files Git could not merge.

        Foreman's commit completes the merge, so the builder never writes Git's own files."""
        self._git(
            "merge",
            "--no-commit",
            "--no-ff",
            "--no-edit",
            "--quiet",
            head,
            allowed_returncodes=(0, 1),
            environment=MERGE_ENVIRONMENT,
        )
        if self._merging() != head:
            raise WorktreeInspectionFailed(
                f"Git could not start merging the base head {head}. Checkout preserved."
            )
        return sorted(
            os.fsdecode(name)
            for name in self._git(
                "diff-files", "--name-only", "--diff-filter=U", "-z"
            ).split(b"\0")
            if name
        )

    def _merging(self) -> str:
        return os.fsdecode(
            self._git(
                "rev-parse",
                "--verify",
                "--quiet",
                "MERGE_HEAD",
                allowed_returncodes=(0, 1),
            )
        ).strip()

    def abandon_merge(self, branch: str, parent: str, base_branch: str) -> None:
        """Abandon the unfinished base merge a prepare that stopped inside it left, which saved nothing of it.

        Foreman recognizes its own merge only when the checkout is on branch at parent, merging a commit this clone fetched
        as the base branch's head, and holds exactly what that merge produces, so the abort throws away no one's edit. Until
        the abort it only reads. Any other change raises UnrecognizedCheckout."""

        def read(*args: str, index: dict[str, str] | None = None) -> set[bytes]:
            return {
                name
                for name in self._git(
                    *args, environment={**MERGE_ENVIRONMENT, **(index or {})}
                ).split(b"\0")
                if name
            }

        def unrecognized(cause: str, paths: Collection[bytes]) -> UnrecognizedCheckout:
            return UnrecognizedCheckout(
                dirty_report(self.root, cause, {os.fsdecode(path) for path in paths})
            )

        changed = {
            entry[3:]
            for entry in read(
                "status",
                "--porcelain=v1",
                "-z",
                "--no-renames",
                "--untracked-files=all",
            )
        }
        merging = self._merging()
        if not merging:
            if changed:
                raise unrecognized(
                    "No merge is under way, and the checkout has changes.", changed
                )
            return
        head, on = (
            os.fsdecode(self._git(*args)).strip()
            for args in (("rev-parse", "HEAD"), ("branch", "--show-current"))
        )
        if (on, head) != (branch, parent):
            raise unrecognized(
                f"A merge is under way on {on or 'a detached HEAD'} at {head}, not on {branch} at {parent}.",
                changed,
            )
        tracking = f"refs/remotes/origin/{base_branch}"
        known = self._git(
            "rev-parse",
            "--verify",
            "--quiet",
            tracking,
            allowed_returncodes=(0, 1),
            cwd=self._home,
        )
        fetched = (
            os.fsdecode(
                self._git(
                    "reflog", "show", "--format=%H", tracking, "--", cwd=self._home
                )
            ).split()
            if known
            else []
        )
        if merging not in fetched:
            raise unrecognized(
                f"A merge of {merging} is under way, which this clone never fetched as the head of {base_branch}.",
                changed,
            )
        # Merge-tree makes the same merge without a checkout. HEAD is named as merge named it, so the conflict labels match.
        tree, *conflicts = (
            self._git(
                "merge-tree",
                "--write-tree",
                "-z",
                "HEAD",
                merging,
                allowed_returncodes=(0, 1),
                environment=MERGE_ENVIRONMENT,
            )
            .split(b"\0\0", 1)[0]
            .split(b"\0")
        )
        produced = {entry for entry in conflicts if entry}
        conflicted = {entry.split(b"\t", 1)[1] for entry in produced}
        differs = {
            entry.split(b"\t", 1)[1]
            for entry in produced ^ read("ls-files", "-u", "-z")
        }
        with self._private_index() as index:
            differs |= read(
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                os.fsdecode(tree),
                index=index,
            )
        differs |= (
            read(
                "diff",
                "--cached",
                "--name-only",
                "--no-renames",
                "-z",
                os.fsdecode(tree),
            )
            - conflicted
        )
        differs |= read("ls-files", "--others", "--exclude-standard", "-z")
        if differs:
            raise unrecognized(
                f"The checkout differs from Foreman's unfinished merge of {merging}.",
                differs,
            )
        try:
            self._git("merge", "--abort", environment=MERGE_ENVIRONMENT)
        except WorkspaceError as exc:
            raise WorktreeInspectionFailed(
                f"Git could not abandon Foreman's unfinished merge of {merging} in {self.root}: {exc} "
                "The checkout is preserved."
            ) from None

    def fingerprint(self) -> str:
        digest = hashlib.sha256(
            self._git(
                "diff-index",
                "--patch",
                "--find-renames",
                "--binary",
                "--no-ext-diff",
                "--no-textconv",
                "HEAD",
            )
        )
        for name in self._git("ls-files", "--others", "--exclude-standard", "-z").split(
            b"\0"
        ):
            if name:
                digest.update(name)
                path = self.root / os.fsdecode(name)
                digest.update(
                    os.fsencode(os.readlink(path))
                    if path.is_symlink()
                    else path.read_bytes()
                )
        return digest.hexdigest()

    def commit(self, message: str, *, allow_empty: bool = False) -> None:
        for command in commit_commands(message, allow_empty=allow_empty):
            self._git(*command[1:])

    def _bot_identity(self) -> dict[str, str]:
        from foreman.github import ForgeError, LiveForge

        if self._identity is None:
            try:
                self._identity = LiveForge().bot_identity(self.repo)
            except ForgeError as exc:
                raise WorktreeInspectionFailed(str(exc)) from None
        return self._identity

    def committed(self, parents: Sequence[str], message: str) -> bool:
        if credentials.configured:
            identity = self._bot_identity()
            actual = os.fsdecode(
                self._git("show", "-s", "--format=%an%n%ae%n%cn%n%ce", "HEAD")
            ).splitlines()
            if actual != [
                identity[f"GIT_{role}_{field}"]
                for role in ("AUTHOR", "COMMITTER")
                for field in ("NAME", "EMAIL")
            ]:
                return False
        return (
            os.fsdecode(self._git("show", "-s", "--format=%P%n%B", "HEAD")).strip()
            == f"{' '.join(parents)}\n{redact(message)}".strip()
        )

    def slice_history(self, base: str, head: str) -> list[tuple[str, str, str]]:
        log = self._git(
            "--no-replace-objects",
            "log",
            "--no-show-signature",
            "--reverse",
            "--first-parent",
            "--format=%H%x00%P%x00%(trailers:key=Foreman-Slice,valueonly,unfold,separator=%x1f)",
            f"{base}..{head}",
            "--",
        )
        rows: list[tuple[str, str, str]] = []
        for line in os.fsdecode(log).splitlines():
            sha, parents, trailer = line.split("\0", 2)
            rows.append((sha, parents, trailer))
        return rows

    def tree(self, head: str | None) -> str:
        """Resolve a revision, or snapshot the next commit tree through a private index."""
        if head is None:
            try:
                with self._private_index() as index:
                    self._git("add", "--all", environment=index)
                    return os.fsdecode(
                        self._git("write-tree", environment=index)
                    ).strip()
            except OSError as exc:
                raise WorktreeInspectionFailed(
                    f"Could not snapshot the candidate: {exc}."
                ) from exc
        return os.fsdecode(
            self._git("--no-replace-objects", "rev-parse", f"{head}^{{tree}}")
        ).strip()

    def tree_entries(self, revision: str) -> dict[bytes, bytes]:
        """Return exact Git paths and their mode/object entries."""
        result: dict[bytes, bytes] = {}
        for row in filter(
            None,
            self._git("--no-replace-objects", "ls-tree", "-rz", revision).split(b"\0"),
        ):
            meta, path = row.split(b"\t", 1)
            mode, _, oid = meta.split()
            result[path] = mode + b" " + oid
        return result

    def write_tree(self, base: str, delta: bytes) -> str:
        """Apply Git index entries without changing the checkout's index."""
        with self._private_index() as index:
            self._git("--no-replace-objects", "read-tree", base, environment=index)
            self._git(
                "update-index",
                "-z",
                "--index-info",
                input_paths=delta,
                environment=index,
            )
            return os.fsdecode(self._git("write-tree", environment=index)).strip()

    def replace_tree_file(self, tree: str, path: str, content: bytes) -> str:
        key = os.fsencode(path)
        mode = self.tree_entries(tree)[key].split(b" ", 1)[0]
        blob = self._git("hash-object", "-w", "--stdin", input_paths=content).strip()
        return self.write_tree(tree, mode + b" " + blob + b"\t" + key + b"\0")

    def commit_tree(
        self, tree: str, parents: Sequence[str], message: str, *, stable: bool = False
    ) -> str:
        env = self._bot_identity() if not stable and credentials.configured else {}
        if stable:
            date = os.fsdecode(
                self._git("show", "-s", "--format=%ct", parents[0])
            ).strip()
            env = {
                f"GIT_{role}_{key}": value
                for role in ("AUTHOR", "COMMITTER")
                for key, value in (
                    ("NAME", "Foreman"),
                    ("EMAIL", "foreman@localhost"),
                    ("DATE", f"@{date} +0000"),
                )
            }
        return os.fsdecode(
            self._git(
                "-c",
                "commit.gpgSign=false",
                "commit-tree",
                tree,
                *(arg for parent in parents for arg in ("-p", parent)),
                "-F",
                "-",
                input_paths=os.fsencode(message if stable else redact(message)),
                environment=env,
            )
        ).strip()

    def fast_forward(self, head: str) -> None:
        self._git("merge", "--ff-only", head)

    def changed_files(self, base: str, tree: str) -> frozenset[str]:
        """The paths a tree adds, changes or deletes from a commit."""
        before, after = changed_paths(
            self._git(
                "--no-replace-objects",
                "diff-tree",
                "-r",
                "-z",
                "--no-renames",
                "--name-status",
                base,
                tree,
                "--",
            )
        )
        return before | after

    def changed_lines(self, base: str, tree: str) -> list[str]:
        """Each line a tree adds or changes from a commit, as path:line in path and line order (item 15)."""
        patch = self._git(
            "--no-replace-objects",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--unified=0",
            base,
            tree,
            "--",
        )
        lines = added_lines(os.fsdecode(patch))
        if lines is None:
            raise WorktreeInspectionFailed(
                f"Git's diff of {tree} from {base} does not parse."
            )
        return [f"{path}:{line}" for path, line in sorted(lines)]

    def line_change_count(self, base: str, tree: str) -> int:
        counts = self._git(
            "--no-replace-objects",
            "diff",
            "--numstat",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            base,
            tree,
            "--",
        )
        return sum(
            int(count)
            for row in counts.split(b"\0")
            if row
            for count in row.split(b"\t", 2)[:2]
            if count != b"-"
        )

    @contextmanager
    def _private_index(self) -> Generator[dict[str, str], None, None]:
        """A copy of the checkout's index for Git to refresh or write, so the checkout's index lock is never taken."""
        with TemporaryDirectory(prefix="foreman-index-") as directory:
            index = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
            source = Path(
                os.fsdecode(
                    self._git(
                        "rev-parse", "--path-format=absolute", "--git-path", "index"
                    )
                ).removesuffix("\n")
            )
            if source.exists():
                # The copy keeps the index's time, by which Git tells which entries it must compare by content.
                shutil.copy2(source, index["GIT_INDEX_FILE"])
            else:
                self._git("read-tree", "--empty", environment=index)
            yield index

    def reconcile(
        self, parent: str, branch: str, base: str, *, allow_moved_head: bool = False
    ) -> ImplementationCandidate | None:
        """Compare the builder's candidate with its base. Commit also validates the branch head."""
        observed = self.inspect()
        if observed.branch != branch:
            raise ImplementationRejected(
                f"HEAD {observed.head} is not attached to delivery branch {branch}. Checkout preserved."
            )
        with self._private_index() as index:
            paths = set(
                self._inspection_git(
                    base,
                    "diff",
                    "--name-only",
                    "--no-renames",
                    "--diff-filter=d",
                    "-z",
                    parent,
                    "--",
                    environment=index,
                ).split(b"\0")
            )
        status = iter(
            self._inspection_git(
                base,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ).split(b"\0")
        )
        for entry in status:
            if entry:
                if b"D" not in entry[:2]:
                    paths.add(entry[3:])
                if b"R" in entry[:2] or b"C" in entry[:2]:
                    next(status)
        paths.discard(b"")
        if rejected := self._ignored_at(base, paths):
            names = ", ".join(repr(os.fsdecode(path)) for path in sorted(rejected))
            raise ImplementationRejected(
                f"Disposable paths rejected: {names}. Remove them, keep intended edits, then rerun. Checkout preserved."
            )
        if observed.head != parent and not allow_moved_head:
            raise UnrecognizedCheckout(
                dirty_report(
                    self.root,
                    f"HEAD {observed.head} differs from the attempt parent {parent}.",
                    (),
                )
            )
        return (
            None
            if observed.clean and observed.head == parent
            else {"tree": self.tree(None)}
        )

    def uncommit(self, parent: str) -> None:
        """Move the clean branch back to parent, dropping unpublished commits."""
        self._git("reset", "--keep", parent)

    def _validate_remote(self, repo: str) -> list[str]:
        try:
            return validate_remote(repo, self._home, app=credentials.configured)
        except CredentialFailure as exc:
            raise WorktreeInspectionFailed(str(exc)) from None
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise WorktreeInspectionFailed(
                "Cannot inspect origin transport. Repair the repository and resume."
            ) from None

    def push(self, branch: str, repo: str, *, head: CommitSHA | None = None) -> None:
        if credentials.configured:
            if repo != self.repo:
                raise WorkspaceError(
                    "Push repository differs from the authorized run repository."
                )
        else:
            self._validate_remote(repo)
        self._git(*push_command("origin", branch, head=head)[1:])

    def remote_head(self, branch: str) -> str | None:
        ref = f"refs/heads/{redact(branch)}"
        for line in os.fsdecode(
            self._git("ls-remote", "--refs", "origin", ref)
        ).splitlines():
            sha, _, name = line.partition("\t")
            if not name or commit_sha(sha) is None:
                raise WorktreeInspectionFailed(
                    f"Git did not report a valid remote ref for {ref}."
                )
            if name == ref:
                return sha
        return None

    def _review_base(self, base: str, head: str) -> str:
        if not (FULL_SHA.fullmatch(base) and FULL_SHA.fullmatch(head)):
            raise WorktreeInspectionFailed("Review requires full base and head SHAs.")
        self._git("fetch", "--no-tags", "origin", base, head, timeout=30)
        merge_base = os.fsdecode(
            self._git("--no-replace-objects", "merge-base", base, head)
        ).strip()
        if not FULL_SHA.fullmatch(merge_base):
            raise WorktreeInspectionFailed("Git did not report a full merge-base SHA.")
        return merge_base

    def review_diff(self, base: str, head: str) -> ReviewDiff:
        return self._review_diff(self._review_base(base, head), head)

    def _review_diff(self, merge_base: str, head: str) -> ReviewDiff:
        args = (
            "--no-replace-objects",
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--find-renames",
            merge_base,
            head,
            "--",
        )
        command = shlex.join(("git", *args))
        command = f"# base = PR merge-base {merge_base}\n# head = current verified head {head}\n# Full PR diff: old = merge-base (base); new = head\n{command}"
        return ReviewDiff(command, os.fsdecode(self._git(*args)))

    def review_scope(self, base: str, head: str) -> ReviewScope:
        pair = (base, head)
        if self._review and self._review[0] == pair:
            return self._review[1]
        merge_base = self._review_base(base, head)
        pr = self._review_diff(merge_base, head)
        context = self._review_context(merge_base, head)
        assert self.scratch is not None
        path = self.scratch / f"review-{base}-{head}.patch"
        try:
            self.scratch.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(dir=self.scratch) as directory:
                pending = Path(directory) / path.name
                pending.write_bytes(os.fsencode(pr.patch))
                pending.chmod(0o444)
                pending.replace(path)
        except OSError as exc:
            raise WorktreeInspectionFailed(
                f"Could not serve the review patch for {head}: {exc}."
            ) from exc
        header = pr.command.rpartition("\n")[0]
        scope = ReviewScope(
            f"{header}\n{shlex.join(('cat', str(path)))}", added_lines(pr.patch)
        )
        self._review = pair, scope, context
        return scope

    def _ignored_at(self, commit: str, paths: set[bytes]) -> set[bytes]:
        names = self._inspection_git(
            commit, "ls-tree", "-rz", "--name-only", commit
        ).split(b"\0")
        ignores = [
            os.fsdecode(name)
            for name in names
            if name and PurePosixPath(os.fsdecode(name)).name == ".gitignore"
        ]
        if not paths or not ignores:
            return set()
        archive = self._inspection_git(commit, "archive", commit, "--", *ignores)
        with TemporaryDirectory(prefix="foreman-ignore-") as directory:
            policy = LiveWorkspace(Path(directory))
            policy._git("init", "--quiet", "--template=")
            with tarfile.open(fileobj=BytesIO(archive)) as tree:
                for entry in tree:
                    if entry.isfile():
                        content = tree.extractfile(entry)
                        assert content is not None
                        path = policy.root / entry.name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(content.read())
            ignored = policy._git(
                "-c",
                "core.excludesFile=/dev/null",
                "check-ignore",
                "--no-index",
                "-z",
                "--stdin",
                input_paths=b"\0".join(b"./" + path for path in sorted(paths)) + b"\0",
                allowed_returncodes=(0, 1),
            )
        return {path.removeprefix(b"./") for path in ignored.split(b"\0") if path}

    def review_context(self, base: str, head: str) -> ReviewContext:
        if self._review and self._review[0] == (base, head):
            return self._review[2]
        return self._review_context(self._review_base(base, head), head)

    def _review_context(self, merge_base: str, head: str) -> ReviewContext:
        before, after = changed_paths(
            self._inspection_git(
                merge_base,
                "diff-tree",
                "-r",
                "-z",
                "--name-status",
                "-M",
                merge_base,
                head,
                "--",
            )
        )
        return ReviewContext(
            self._review_side(merge_base, before, merge_base),
            self._review_side(head, after, merge_base),
        )

    def _review_side(
        self, sha: str, changed: frozenset[str], attribute_source: str
    ) -> ReviewSide:
        files = frozenset(
            os.fsdecode(path)
            for path in self._inspection_git(
                attribute_source,
                "ls-tree",
                "-rz",
                "--name-only",
                "--full-tree",
                sha,
                "--",
            ).split(b"\0")
            if path
        )
        raw = self._inspection_git(
            attribute_source,
            "grep",
            "-c",
            "-I",
            "-z",
            "--no-textconv",
            "-e",
            "^",
            sha,
            "--",
            allowed_returncodes=(0, 1),
        )
        return ReviewSide(sha, files, line_counts(raw, sha), changed)

    def _inspection_git(
        self,
        attribute_source: str,
        command: str,
        *args: str,
        input_paths: bytes | None = None,
        allowed_returncodes: tuple[int, ...] = (0,),
        environment: dict[str, str] | None = None,
    ) -> bytes:
        attributes = Path(
            os.fsdecode(
                self._git(
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-path",
                    "info/attributes",
                )
            ).removesuffix("\n")
        )
        try:
            if attributes.stat().st_size:
                raise WorktreeInspectionFailed(
                    f"{attributes} must be empty to inspect a pull request."
                )
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise WorktreeInspectionFailed(
                f"Could not inspect {attributes}: {exc}"
            ) from exc
        pattern_options = (
            ("-G", "--no-color", "--no-recurse-submodules") if command == "grep" else ()
        )
        return self._git(
            "--no-replace-objects",
            "--literal-pathspecs",
            "-c",
            "core.attributesFile=/dev/null",
            f"--attr-source={attribute_source}",
            command,
            *pattern_options,
            *args,
            input_paths=input_paths,
            allowed_returncodes=allowed_returncodes,
            environment=environment,
        )

    def _git(
        self,
        *args: str,
        input_paths: bytes | None = None,
        timeout: float | None = None,
        allowed_returncodes: tuple[int, ...] = (0,),
        environment: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> bytes:
        command = subcommand(args)
        operation = f"git {command}"
        # Optional locks off, so status refreshes the index only in memory and never takes the index lock.
        env = {
            **os.environ,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
        }
        if command == "commit" and credentials.configured:
            env.update(self._bot_identity())
        env.update(environment or {})
        auth: tuple[str, ...] = ()
        if command in NETWORK_TIMEOUTS:
            timeout = NETWORK_TIMEOUTS[command] if timeout is None else timeout
            if credentials.configured and not self._urls:
                self._urls = self._validate_remote(self.repo)
            try:
                app_env = credentials.environment(self.repo)
            except CredentialFailure as exc:
                raise WorktreeInspectionFailed(
                    str(exc), status=exc.status, rate_limited=exc.rate_limited
                ) from None
            if app_env is not None:
                timeout = min(timeout, COMMAND_TIMEOUT)
                auth = git_auth(self._urls)
                env = app_env
        elif timeout is None:
            timeout = GIT_TIMEOUTS.get(command, 10)
        started = time.time_ns()
        try:
            with self._shared() if command in SHARED_WRITES else nullcontext():
                result = subprocess.run(
                    ["git", *auth, *args],
                    cwd=cwd or self.root,
                    capture_output=True,
                    input=input_paths,
                    env=env,
                    stdin=subprocess.DEVNULL if input_paths is None else None,
                    timeout=timeout,
                )
        except subprocess.TimeoutExpired as exc:
            if command in INDEX_WRITES:
                # Run killed the command and waited for it to end, so an index lock made since it started is one it left.
                self._release_index_lock(cwd or self.root, env, started)
            raise WorktreeInspectionFailed(
                f"{operation} timed out after {timeout} seconds; rerun to resume."
            ) from exc
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise WorktreeInspectionFailed(
                redact(f"{operation} failed ({exc}).", credentials_only=True)
            ) from None
        if result.returncode not in allowed_returncodes:
            detail = os.fsdecode(result.stderr)
            status = (
                re.search(r"(?:HTTP |error: )(\d{3})", detail)
                if command in NETWORK_TIMEOUTS
                else None
            )
            code = (
                401
                if auth and "Authentication failed" in detail
                else int(status[1])
                if status
                else None
            )
            limited = "rate limit" in detail.lower()
            if auth:
                if code == 401:
                    credentials.invalidate()
                if code is not None:
                    raise WorktreeInspectionFailed(
                        failure(code, limited), status=code, rate_limited=limited
                    )
            raise WorktreeInspectionFailed(
                redact(detail.strip(), credentials_only=True)
                or f"{operation} exited with code {result.returncode}.",
                status=code,
                rate_limited=limited,
            )
        return result.stdout

    @staticmethod
    def _release_index_lock(cwd: Path, env: dict[str, str], since: int) -> None:
        try:
            index = subprocess.run(
                ["git", "rev-parse", "--path-format=absolute", "--git-path", "index"],
                cwd=cwd,
                env=env,
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=10,
            )
            lock = Path(os.fsdecode(index.stdout).removesuffix("\n") + ".lock")
            if not index.returncode and lock.stat().st_mtime_ns >= since:
                lock.unlink()
        except (OSError, subprocess.SubprocessError):
            # Without the lock's path or its file there is nothing Foreman knows it left.
            pass


def related_path(related: RelatedCheckout, path: str) -> PathKind | None:
    """What a related repository checkout tracks at the path at its pinned commit (rules.paths), as tracked_path reads it."""
    return LiveWorkspace(Path(related.checkout), related.repository).tracked_path(
        related.commit, path
    )
