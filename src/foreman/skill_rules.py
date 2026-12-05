"""Worker methods selected by delivery state."""

import fcntl
import os
import posixpath
import re
import subprocess
import tarfile
from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
from pathlib import Path, PurePosixPath
from time import sleep
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

from foreman.config import ModelSpec, SkillPin
from foreman.slices import active, only
from foreman.stage_output import WorkKind
from foreman.workspace import Workspace, WorkspaceError

if TYPE_CHECKING:
    from foreman.stage_output import AttemptRecord
    from foreman.state import BuilderSession, DeliveryState
    from foreman.worker import AttemptJournal

SkillSource = Callable[[SkillPin, SkillPin, Path], Path]

Condition = WorkKind | Literal["parent"]
Repository = Literal["pstack", "matt_skills"]
SkillFailureReason = Literal["pin_unavailable", "method_missing"]
PACKAGE_SKILLS = Path(__file__).resolve().with_name("skills")
# pstack create-verification-skill writes the target repository's own skill under one of these.
TARGET_SKILL_DIRECTORIES = (".cursor/skills", ".claude/skills")
SKILL_PATH = re.compile(
    r"`([\w./*?-]+)`|(?<![\w./~$-])([\w.*?-]+(?:/[\w.*?-]*)+|[\w-]+\.[\w.-]+)"
)
REMOTE_SCHEME = re.compile(r"^(?!file://)[a-z][a-z0-9+.-]*://", re.IGNORECASE)
TRANSIENT_FETCH_ERROR = re.compile(
    r"returned error: (?:408|429|500|502|503|504)\b"
    r"|curl (?:6|7|18|28|35|52|55|56|92)\b"
    r"|could not resolve (?:host|proxy)|failed to connect|couldn't connect"
    r"|connection (?:reset|refused|timed out)|operation timed out"
    r"|remote end hung up unexpectedly|early eof",
    re.IGNORECASE,
)


class SkillMethod(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    kind: Literal["skill", "leaf_prompt", "repository_skill", "target_skill"]
    repository: Repository = "pstack"

    def source(self, root: Path) -> Path:
        if self.kind == "repository_skill":
            return PACKAGE_SKILLS / Path(self.path).name
        return (
            root / self.path
            if self.repository == "pstack"
            else root / self.repository / self.path
        )


class SkillRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    skill: SkillMethod
    when: Condition | None = None

    def applies(self, state: "DeliveryState") -> bool:
        plan = state["plan"]
        match self.when:
            case None:
                return True
            case "parent":
                return plan.issue_kind == "parent"
            case work_kind:
                return plan.work_kind == work_kind


class SkillMissing(ValueError):
    halt: Literal["skill_missing"] = "skill_missing"

    def __init__(
        self,
        pin: SkillPin,
        method: str | None = None,
        detail: str | None = None,
        *,
        source: Repository = "pstack",
    ):
        self.reason: SkillFailureReason = (
            "pin_unavailable" if method is None else "method_missing"
        )
        reason = (
            "pin unavailable" if method is None else f"method missing at pin ({method})"
        )
        super().__init__(
            f"{source} {reason}, commit {pin.commit}"
            + (f": {detail}" if detail else "")
        )


def git(
    root: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    ).stdout.strip()


def _clear_fetch_locks(mirror: Path, commit: str) -> None:
    (mirror / "shallow.lock").unlink(missing_ok=True)
    (mirror / "refs" / "foreman" / "pins" / f"{commit}.lock").unlink(missing_ok=True)


def _fetch_skill_pin(mirror: Path, pin: SkillPin) -> None:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    for delay in (1, 2, None):
        _clear_fetch_locks(mirror, pin.commit)
        try:
            git(
                mirror,
                "--git-dir=.",
                "fetch",
                "--quiet",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-auto-maintenance",
                "--no-write-fetch-head",
                "--depth=1",
                "--",
                pin.repository,
                f"{pin.commit}:refs/foreman/pins/{pin.commit}",
                env=env,
                timeout=30,
            )
            return
        except subprocess.CalledProcessError as exc:
            if delay is None or not TRANSIENT_FETCH_ERROR.search(exc.stderr):
                raise
        except subprocess.TimeoutExpired:
            _clear_fetch_locks(mirror, pin.commit)
            if delay is None:
                raise
        sleep(delay)


def _archive_cached_pin(pin: SkillPin, archive: Path) -> None:
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not cache_home.is_absolute():
        cache_home = Path.home() / ".cache"
    cache = cache_home / "bookout-foreman" / "skill-repos"
    cache.mkdir(parents=True, exist_ok=True)
    key = sha256(pin.repository.encode()).hexdigest()
    mirror = cache / key
    with (cache / f"{key}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (mirror / "HEAD").is_file():
            mirror.mkdir(exist_ok=True)
            git(mirror, "--git-dir=.", "init", "--quiet", "--bare")
        bare = ("--git-dir=.", "--no-replace-objects")
        try:
            kind = git(mirror, *bare, "cat-file", "-t", pin.commit)
        except subprocess.CalledProcessError:
            _fetch_skill_pin(mirror, pin)
            kind = git(mirror, *bare, "cat-file", "-t", pin.commit)
        if kind != "commit":
            raise ValueError(f"Skill pin {pin.commit} is a {kind}, expected a commit")
        git(
            mirror,
            *bare,
            "archive",
            "--format=tar",
            f"--output={archive.resolve()}",
            f"{pin.commit}:{pin.directory}",
        )


def export_skills(pin: SkillPin, matt_skills: SkillPin, scratch: Path) -> Path:
    """Export the pstack skills to the returned root and the Matt Pocock skills under its matt_skills directory."""
    from foreman.stages import STAGES

    root = (scratch / "skills").resolve()
    pins: dict[Repository, SkillPin] = {"pstack": pin, "matt_skills": matt_skills}
    for name, source in pins.items():
        archive = scratch / f"{name}.tar"
        destination = root if name == "pstack" else root / name
        try:
            destination.mkdir(exist_ok=True)
            if REMOTE_SCHEME.match(source.repository):
                _archive_cached_pin(source, archive)
            else:
                checkout = scratch / f"{name}-source"
                checkout.mkdir()
                git(checkout, "init", "--quiet")
                git(
                    checkout,
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--depth=1",
                    "--",
                    source.repository,
                    source.commit,
                )
                git(
                    checkout,
                    "archive",
                    "--format=tar",
                    f"--output={archive.resolve()}",
                    f"FETCH_HEAD:{source.directory}",
                )
            with tarfile.open(archive) as bundle:
                bundle.extractall(destination, filter="data")
        except (
            OSError,
            subprocess.SubprocessError,
            tarfile.TarError,
            ValueError,
        ) as exc:
            raise SkillMissing(source, source=name) from exc

    for rule in (
        rule
        for stage in STAGES.values()
        for rule in stage.skills
        if rule.skill.kind in {"skill", "leaf_prompt"}
    ):
        method = rule.skill
        pin, name = pins[method.repository], method.path
        try:
            content = method.source(root).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise SkillMissing(pin, name, source=method.repository) from exc
        if not content.strip():
            raise SkillMissing(pin, name, "method is empty", source=method.repository)

    for path in sorted(root.rglob("*"), key=lambda entry: -len(entry.parts)):
        if not path.is_symlink():
            path.chmod(path.stat().st_mode & ~0o222)
    root.chmod(root.stat().st_mode & ~0o222)
    return root


class TargetSkillUnreadable(WorkspaceError):
    """Git could not list the target checkout's skills at its HEAD."""


def target_skills(workspace: str, path: str) -> list[Path]:
    """The target repository's own skills matching a `<name>` path: Git-tracked regular files at the checkout's HEAD.

    A symlink or an untracked file never counts. The first skills directory wins a name both directories hold.
    A dry run has no checkout, so it finds none."""
    if not workspace:
        return []
    checkout, pattern = Path(workspace), re.sub(r"<[a-z]+>", "*", path)
    depth = len(PurePosixPath(pattern).parts)
    try:
        listed = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "ls-tree",
                "-rz",
                "HEAD",
                "--",
                *TARGET_SKILL_DIRECTORIES,
            ],
            cwd=checkout,
            capture_output=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise TargetSkillUnreadable(
            f"The target checkout's skills could not be listed: {exc}"
        ) from exc
    files = {
        entry.split(b"\t", 1)[1].decode(): entry.split(b" ", 1)[0]
        for entry in listed.split(b"\0")
        if entry
    }
    found: dict[str, Path] = {}
    for directory in TARGET_SKILL_DIRECTORIES:
        for name, mode in sorted(files.items()):
            relative = (
                PurePosixPath(name).relative_to(directory)
                if name.startswith(f"{directory}/")
                else None
            )
            # match() anchors only at the right, so the depth must agree too.
            if (
                relative is not None
                and mode in (b"100644", b"100755")
                and len(relative.parts) == depth
                and relative.match(pattern)
            ):
                found.setdefault(relative.parts[0], checkout / name)
    return list(found.values())


def _formal_scope(
    state: "DeliveryState", workspace: Workspace
) -> set[str] | frozenset[str]:
    plan = only(state["plan"], active(workspace, state))
    if declared := {name for item in plan.build_slices for name in item["files"]}:
        return declared
    work = state.get("work")
    base = (work.attempt_head if work else "") or state["run"].base_sha
    try:
        return (
            workspace.changed_files(base, workspace.tree(None)) if base else frozenset()
        )
    except WorkspaceError:
        return frozenset()


def _formal_skills(
    checkout: Path, skills: list[Path], touched: set[str] | frozenset[str]
) -> list[Path]:
    if not touched:
        return skills
    try:
        tracked = set(
            git(checkout, "ls-tree", "-rtz", "--name-only", "HEAD").split("\0")
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return skills
    affected = touched | {
        str(directory)
        for name in touched
        for directory in PurePosixPath(name).parents
        if directory.parts
    }

    def matches(ref: str, paths: set[str] | frozenset[str]) -> bool:
        return ref in paths or (
            ("*" in ref or "?" in ref)
            and any(PurePosixPath(f"/{name}").match(f"/{ref}") for name in paths)
        )

    selected: list[Path] = []
    for skill in skills:
        try:
            content = skill.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            selected.append(skill)
            continue
        folder = skill.parent.relative_to(checkout).as_posix()
        references = set[str]()
        for quoted, plain in SKILL_PATH.findall(content):
            ref = quoted or plain.rstrip(".")
            if ref.startswith("../"):
                ref = posixpath.join(folder, ref)
            references.add(posixpath.normpath(ref))
        if any(matches(ref, affected) for ref in references) or not any(
            matches(ref, tracked) for ref in references
        ):
            selected.append(skill)
    return selected


def loaded_builder_methods(
    builder: "BuilderSession",
    attempts: Sequence["AttemptRecord"],
    pin: SkillPin,
    journal: "AttemptJournal | None",
) -> Sequence[str]:
    # Claude and Codex require the named conversation. Other adapters can start without it.
    if journal is None or ModelSpec.parse(builder["model"]).family not in {
        "claude",
        "gpt",
    }:
        return ()
    for attempt in reversed(attempts):
        if (
            attempt["stage"] != "implement"
            or attempt["model"] != builder["model"]
            or not (key := attempt.get("attempt_id"))
        ):
            continue
        receipt = journal.read(key)
        if (
            not isinstance(receipt, bool)
            and receipt.outcome.session == builder["session"]
        ):
            return (
                attempt["methods"]
                if attempt["outcome"] == "ran" and attempt["commit"] == pin.commit
                else ()
            )
    return ()


def stage_methods(
    stage: str,
    state: "DeliveryState",
    root: Path | None,
    workspace: Workspace,
    *,
    loaded_methods: Sequence[str] = (),
) -> tuple[str, list[str], list[str]]:
    from foreman.stages import STAGES, VERIFY_SKILL

    instructions: list[str] = []
    pinned: set[str] = set()
    methods: list[str] = []
    roots: list[str] = []
    for rule in STAGES[stage].skills:
        if not rule.applies(state):
            continue
        method = rule.skill
        if method == VERIFY_SKILL:
            checks = state["checks"]
            path, base = (
                checks.verify_skill,
                checks.candidate_base(state["run"].base_sha),
            )
            if path and (copy := workspace.pin_verify_skill(base, path)) is not None:
                entry = copy / path
                try:
                    skill = entry.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    raise TargetSkillUnreadable(
                        f"The verify skill {path} at {base} could not be read as UTF-8: {exc}"
                    ) from exc
                methods.append(path)
                roots.append(str(entry.parent))
                instructions.append(
                    f"Foreman read {path} at the candidate's base {base}. Follow the entry point text below. "
                    f"The read-only entry point is {entry}. "
                    f"Open its recipes and helpers relative to {entry.parent}. Use the published checkout "
                    f"for references outside that directory. The entry point's full text follows.\n{skill}"
                )
            continue
        if method.kind == "target_skill":
            checkout = state["run"].workspace
            found_skills = target_skills(checkout, method.path)
            if found_skills and method.path.startswith("formal-"):
                found_skills = _formal_skills(
                    Path(checkout), found_skills, _formal_scope(state, workspace)
                )
            for found in found_skills:
                methods.append(found.relative_to(checkout).as_posix())
                instructions.append(
                    f"Read {found} in full and follow it to verify the change."
                )
            continue
        directory = PACKAGE_SKILLS if method.kind == "repository_skill" else root
        assert directory is not None
        path = method.source(directory)
        read_root = str(directory.resolve())
        if read_root not in roots:
            roots.append(read_root)
        methods.append(method.path)
        read = f"Read {path} in full and follow it."
        instructions.append(read)
        if method.repository == "pstack" and method.kind in {"skill", "leaf_prompt"}:
            pinned.add(read)
    if pinned and methods == list(loaded_methods):
        instructions = [
            "Continue applying the pinned skills from the earlier turn.",
            *(read for read in instructions if read not in pinned),
        ]
    return "\n\n".join(instructions), methods, roots


def review_skill_files(
    methods: Sequence[str], read_roots: Sequence[Path]
) -> tuple[Path, ...]:
    from foreman.stages import STAGES

    # Review's method roots precede its drawing and related checkout roots.
    export = next((root for root in read_roots if root != PACKAGE_SKILLS), None)
    return tuple(
        method.source(export or PACKAGE_SKILLS)
        for rule in STAGES["review"].skills
        if (method := rule.skill).path in methods
        and (method.kind == "repository_skill" or export is not None)
    )
