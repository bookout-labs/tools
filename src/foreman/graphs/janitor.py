"""Scan a checkout and bundle verified npm cleanups for human review."""

from base64 import b64encode
from dataclasses import dataclass, field
from os.path import normpath
from pathlib import Path
import re
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from textwrap import wrap
from typing import Annotated, Literal, NotRequired, Protocol
from urllib.parse import quote

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, field_validator

from foreman.github import ForgeError, GraphQLResponse, LiveForge
from foreman.github_http import observe_write
from foreman.graphs.runtime import (
    GraphCommand,
    Invocation,
    SharedInputError,
    SharedResult,
    SharedState,
    open_checkpoint,
)
from foreman.redaction import redact
from foreman.scanners import PINNED_SCANNERS, ScannerName, ScannerStatus, run_scanners

_JanitorScanner = Literal["knip", "osv_scanner", "semgrep", "gitleaks"]
_SCANNERS: tuple[_JanitorScanner, ...] = ("knip", "osv_scanner", "semgrep", "gitleaks")
_FILES = ("package.json", "package-lock.json")
_TITLE = "Remove unused npm dev dependencies"
_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
_COMMAND_ERRORS = (OSError, SubprocessError, UnicodeError, ValueError)
_PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")


class JanitorInput(BaseModel, strict=True, extra="forbid"):
    checkout: str = Field(min_length=1)
    base_branch: str = Field(
        default="main",
        pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*$",
    )
    max_cleanup_lines: int = Field(default=100, ge=1, le=400)
    max_cleanup_files: int = Field(default=2, ge=1, le=10)
    check_command: list[Annotated[str, Field(pattern=r"^[^\x00]*$")]] | None = Field(
        default=None, min_length=1
    )
    scanners: list[_JanitorScanner] = Field(
        default_factory=lambda: list(_SCANNERS), min_length=1, max_length=4
    )

    @field_validator("checkout")
    @classmethod
    def validate_checkout(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("checkout must be a printable filesystem path")
        return value

    @field_validator("base_branch")
    @classmethod
    def validate_branch(cls, value: str) -> str:
        if (
            ".." in value
            or any(part.endswith((".", ".lock")) for part in value.split("/"))
            or redact(value) != value
        ):
            raise ValueError(
                "base_branch must be a Git branch name without credentials"
            )
        return value

    @field_validator("check_command")
    @classmethod
    def validate_command(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and not value[0].strip():
            raise ValueError("check_command must start with an executable")
        return value

    @field_validator("scanners")
    @classmethod
    def validate_scanners(cls, value: list[_JanitorScanner]) -> list[_JanitorScanner]:
        if len(set(value)) != len(value):
            raise ValueError("scanners must be unique")
        return value


class JanitorForge(Protocol):
    def publish(
        self, repo: str, base: str, head: str, branch: str, files: dict[str, str]
    ) -> int: ...


class _Commit(BaseModel, strict=True):
    sha: str = Field(pattern=r"^[0-9a-f]{40}$")


class _Ref(BaseModel, strict=True):
    object: _Commit


class LiveJanitorForge(LiveForge):
    def publish(
        self, repo: str, base: str, head: str, branch: str, files: dict[str, str]
    ) -> int:
        ref = self._rest(
            repo, _Ref, f"repos/{repo}/git/ref/heads/{quote(base, safe='/')}"
        )
        if ref.object.sha != head:
            raise ForgeError("The checkout must match the pull request base branch.")
        self._send(
            repo,
            "POST",
            f"repos/{repo}/git/refs",
            payload={"ref": f"refs/heads/{branch}", "sha": head},
        )
        query = """mutation janitor($input: CreateCommitOnBranchInput!) {
          createCommitOnBranch(input: $input) { commit { oid } }
        }"""
        additions = [
            {"path": path, "contents": b64encode(text.encode("utf-8")).decode()}
            for path, text in files.items()
        ]
        info = {
            "branch": {"repositoryNameWithOwner": repo, "refName": branch},
            "expectedHeadOid": head,
            "message": {"headline": _TITLE},
            "fileChanges": {"additions": additions},
        }
        response = self._send(
            repo,
            "POST",
            "graphql",
            payload={"query": query, "variables": {"input": info}},
            operation="GraphQL janitor",
        )
        result = self._validate(GraphQLResponse, response, "GraphQL janitor")
        if result.errors or not result.data:
            raise ForgeError("GitHub rejected the cleanup commit.")
        self.open_pull_request(
            repo,
            branch,
            base,
            _TITLE,
            "Janitor verified this removal against the checkout and its cleanup caps.",
        )
        pull = observe_write(
            lambda: self.pull_request_for(repo, branch),
            lagging=lambda found: found is None,
        )
        if pull is None:
            raise ForgeError("GitHub did not return the cleanup pull request.")
        return pull.number


class _State(SharedState):
    head: str
    scanners: list[dict[str, JsonValue]]
    findings: list[dict[str, JsonValue]]
    packages: list[str]
    changed_files: NotRequired[int]
    changed_lines: NotRequired[int]
    pr: NotRequired[int]


@dataclass(frozen=True)
class _Services:
    invocation: Invocation
    request: JanitorInput
    checkout: Path
    scratch: Path
    forge: JanitorForge
    verified_files: dict[str, str] = field(default_factory=dict[str, str])

    def run(
        self,
        cwd: Path,
        argv: list[str],
        detail: str,
        *,
        env: dict[str, str] | None = None,
    ) -> str:
        try:
            result = self.invocation.worker_runner(argv, cwd, env or {})
        except _COMMAND_ERRORS:
            raise _Rejected(detail) from None
        if result.returncode:
            raise _Rejected(detail)
        return result.stdout

    def git(self, cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
        return self.run(
            cwd, ["git", *args], f"Git could not complete {args[0]}.", env=env
        )

    def clean_head(self) -> str:
        root = self.git(self.checkout, "rev-parse", "--show-toplevel").rstrip("\n")
        if Path(root) != self.checkout or self.git(
            self.checkout, "status", "--porcelain=v1", "--untracked-files=all"
        ):
            raise _Rejected("Provide the root of a clean Git checkout.")
        return self.git(self.checkout, "rev-parse", "--verify", "HEAD^{commit}").strip()


class _Rejected(ValueError):
    pass


def scan(state: _State, runtime: Runtime[_Services]) -> dict[str, object]:
    services = runtime.context
    try:
        head = services.clean_head()
    except _Rejected as exc:
        return {
            "status": "stopped",
            "reason": "checkout_unavailable",
            "detail": str(exc),
        }
    result = run_scanners(
        services.checkout,
        tuple(ScannerName(name) for name in services.request.scanners),
    )
    reports: list[dict[str, JsonValue]] = []
    findings: list[dict[str, JsonValue]] = []
    failure: str | None = None
    for row in result.results:
        pin = PINNED_SCANNERS[row.scanner].version
        reports.append(
            {
                "scanner": row.scanner.value,
                "status": row.status.value,
                "required_version": pin,
            }
        )
        if row.status not in {ScannerStatus.passed, ScannerStatus.findings}:
            failure = f"{row.scanner.value} returned {row.status.value}. Required version is {pin}."
        for finding in row.findings:
            path = Path(normpath(finding.path))
            if path.is_relative_to(services.checkout):
                path = path.relative_to(services.checkout)
            report: dict[str, JsonValue] = {
                "scanner": row.scanner.value,
                "rule_id": redact(finding.rule_id),
                "severity": redact(finding.severity),
                "path": redact(str(path)),
                "line": finding.line,
            }
            if (
                row.scanner == ScannerName.knip
                and finding.rule_id == "devDependencies"
                and path == Path(_FILES[0])
                and _PACKAGE.fullmatch(finding.message)
                and redact(finding.message) == finding.message
            ):
                report["package"] = finding.message
            findings.append(report)
    output: dict[str, object] = {
        "head": head,
        "scanners": reports,
        "findings": findings,
    }
    if (
        failure
        or result.stopped_reason
        or len(reports) != len(services.request.scanners)
    ):
        output.update(
            status="stopped",
            reason="scanner_unavailable",
            detail=failure or "The scanner run was incomplete.",
        )
    return output


def _read_json(text: str) -> dict[str, JsonValue]:
    return _JSON_OBJECT.validate_json(text, strict=True)


def _without_deps(
    manifest: dict[str, JsonValue], names: list[str]
) -> dict[str, JsonValue]:
    updated = manifest.copy()
    if isinstance(deps := updated.get("devDependencies"), dict):
        remaining = {
            name: version for name, version in deps.items() if name not in names
        }
        if remaining:
            updated["devDependencies"] = remaining
        else:
            updated.pop("devDependencies")
    return updated


def classify(state: _State, runtime: Runtime[_Services]) -> dict[str, object]:
    if not state["findings"]:
        return {"status": "no_change"}
    services = runtime.context
    names = {
        name for row in state["findings"] if isinstance(name := row.get("package"), str)
    }
    packages: list[str] = []
    # Findings on a file being edited need a human decision before that file is shipped.
    if names and not any(
        row["scanner"] != "knip" and row["path"] in _FILES for row in state["findings"]
    ):
        try:
            manifest, lock = (
                _read_json(
                    services.git(services.checkout, "show", f"{state['head']}:{name}")
                )
                for name in _FILES
            )
        except ValueError:
            manifest, lock = {}, {}
        if (
            "workspaces" not in manifest
            and lock.get("lockfileVersion") == 3
            and isinstance(deps := manifest.get("devDependencies"), dict)
        ):
            packages = sorted(names.intersection(deps))
    findings = [
        {
            "disposition": "cleanup_candidate"
            if row.get("package") in packages
            else "human_review",
            **row,
        }
        for row in state["findings"]
    ]
    if not packages:
        return {"status": "blocked", "reason": "human_review", "findings": findings}
    return {"findings": findings, "packages": packages}


def _verify_lock(
    before: dict[str, JsonValue], after: dict[str, JsonValue], names: list[str]
) -> bool:
    old, new = before.get("packages"), after.get("packages")
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    original, current = old.get(""), new.get("")
    return (
        isinstance(original, dict)
        and current == _without_deps(original, names)
        and all(path == "" or entry == old.get(path) for path, entry in new.items())
        and {key: value for key, value in before.items() if key != "packages"}
        == {key: value for key, value in after.items() if key != "packages"}
    )


def _read_files(cwd: Path) -> dict[str, str]:
    if any((cwd / name).is_symlink() or not (cwd / name).is_file() for name in _FILES):
        raise _Rejected("Cleanup requires regular npm manifest and lock files.")
    return {name: (cwd / name).read_bytes().decode("utf-8") for name in _FILES}


def _apply(state: _State, services: _Services, scratch: Path) -> dict[str, object]:
    request, head, names = services.request, state["head"], state["packages"]
    work = scratch / "checkout"
    services.git(
        scratch,
        "clone",
        "--shared",
        "--no-checkout",
        "--quiet",
        "--",
        str(services.checkout),
        str(work),
        env={"GIT_ALLOW_PROTOCOL": "file"},
    )
    services.git(work, "checkout", "--quiet", "--detach", head)
    before = _read_files(work)
    npm_env = {"npm_config_cache": str(scratch / "npm-cache")}
    services.run(
        work,
        [
            "npm",
            "uninstall",
            "--save",
            "--package-lock-only",
            "--ignore-scripts",
            "--offline",
            "--no-audit",
            "--no-fund",
            "--",
            *names,
        ],
        "npm could not remove the unused dev dependencies.",
        env=npm_env,
    )
    files = _read_files(work)
    if any(
        redact(text, credentials_only=True) != text
        for text in (*before.values(), *files.values())
    ):
        raise _Rejected(
            "The cleanup files contain credentials and require human review."
        )
    manifest, lock = _FILES
    if _read_json(files[manifest]) != _without_deps(
        _read_json(before[manifest]), names
    ) or not _verify_lock(_read_json(before[lock]), _read_json(files[lock]), names):
        raise _Rejected(
            "npm changed more than the unused dev dependencies and their lock entries."
        )
    options = ("--no-ext-diff", "--no-textconv", "--no-renames")
    stats = services.git(work, "diff", *options, "--numstat", head, "--").splitlines()
    changes = [row.split("\t") for row in stats]
    if (
        not changes
        or any(
            len(row) != 3 or not row[0].isdigit() or not row[1].isdigit()
            for row in changes
        )
        or {row[2] for row in changes} != set(_FILES)
    ):
        raise _Rejected("Cleanup must change only the npm manifest and lock file.")
    lines = sum(int(added) + int(removed) for added, removed, _ in changes)
    if len(changes) > request.max_cleanup_files or lines > request.max_cleanup_lines:
        raise _Rejected("The cleanup exceeds the requested file or line cap.")

    patch = services.git(work, "diff", *options, "--binary", head, "--")
    services.run(
        work,
        [
            "npm",
            "ci",
            "--dry-run",
            "--offline",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
        ],
        "npm could not verify the updated lock file.",
        env=npm_env,
    )
    if request.check_command is not None:
        services.run(work, request.check_command, "The cleanup check command failed.")
    if files != _read_files(work) or patch != services.git(
        work, "diff", *options, "--binary", head, "--"
    ):
        raise _Rejected("Verification changed the cleanup patch.")

    if services.invocation.publish:
        services.verified_files.update(files)
    else:
        patch_path = scratch / "cleanup.patch"
        patch_path.write_bytes(patch.encode("utf-8"))
        if services.clean_head() != head:
            raise _Rejected("The source checkout changed during cleanup.")
        services.git(services.checkout, "apply", "--whitespace=nowarn", str(patch_path))
    return {"status": "ok", "changed_files": len(changes), "changed_lines": lines}


def apply_and_verify(state: _State, runtime: Runtime[_Services]) -> dict[str, object]:
    services = runtime.context
    try:
        with TemporaryDirectory(dir=services.scratch) as directory:
            return _apply(state, services, Path(directory))
    except _Rejected as exc:
        return {"status": "blocked", "reason": "cleanup_rejected", "detail": str(exc)}
    except _COMMAND_ERRORS:
        return {
            "status": "stopped",
            "reason": "cleanup_unavailable",
            "detail": "The cleanup checkout could not be processed.",
        }


def publish(state: _State, runtime: Runtime[_Services]) -> dict[str, object]:
    services = runtime.context
    invocation = services.invocation
    if not invocation.publish or invocation.dry_run:
        return {}
    branch = "foreman/janitor-" + "-".join(wrap(invocation.run_id, 8))
    try:
        return {
            "pr": services.forge.publish(
                invocation.repo,
                services.request.base_branch,
                state["head"],
                branch,
                services.verified_files,
            )
        }
    except ForgeError as exc:
        return {
            "status": "stopped",
            "reason": "publication_failed",
            "detail": redact(str(exc)),
        }


@dataclass(frozen=True)
class JanitorCommand:
    forge: JanitorForge

    def run(self, raw: dict[str, JsonValue], invocation: Invocation) -> SharedResult:
        request = JanitorInput.model_validate(raw)
        if redact(invocation.repo) != invocation.repo:
            raise SharedInputError("--repo must not contain credentials")
        result = SharedResult(
            graph=invocation.graph,
            repo=invocation.repo,
            run_id=invocation.run_id,
            status="ok",
        )
        if invocation.dry_run:
            return result

        graph = StateGraph[_State, _Services, SharedState, _State](
            _State,
            context_schema=_Services,
            input_schema=SharedState,
            output_schema=_State,
        )
        graph.add_node("scan", scan)
        graph.add_node("classify", classify)
        graph.add_node("apply_and_verify", apply_and_verify)
        graph.add_node("publish", publish)
        graph.add_edge(START, "scan")
        graph.add_conditional_edges(
            "scan",
            lambda state: END if "status" in state else "classify",
            {END: END, "classify": "classify"},
        )
        graph.add_conditional_edges(
            "classify",
            lambda state: END if "status" in state else "apply_and_verify",
            {END: END, "apply_and_verify": "apply_and_verify"},
        )
        graph.add_conditional_edges(
            "apply_and_verify",
            lambda state: "publish" if state.get("status") == "ok" else END,
            {END: END, "publish": "publish"},
        )
        graph.add_edge("publish", END)
        with open_checkpoint(invocation) as checkpoint:
            checkout = Path(request.checkout).resolve()
            services = _Services(
                invocation, request, checkout, checkpoint.db_path.parent, self.forge
            )
            output = checkpoint.invoke(
                graph, {"run_id": invocation.run_id}, context=services
            )
        evidence: dict[str, JsonValue] = {
            "scanners": [row for row in output.get("scanners", [])],
            "findings": [row for row in output.get("findings", [])],
        }
        if "changed_files" in output:
            evidence["changed_files"] = output["changed_files"]
        if "changed_lines" in output:
            evidence["changed_lines"] = output["changed_lines"]
        if "pr" in output:
            evidence["pr"] = output["pr"]
        return result.model_copy(
            update={
                "status": output.get("status", "stopped"),
                "reason": output.get("reason"),
                "detail": output.get("detail"),
                "evidence": evidence,
            }
        )


command: GraphCommand = JanitorCommand(LiveJanitorForge())
