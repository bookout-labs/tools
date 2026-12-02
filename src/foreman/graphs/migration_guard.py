"""Rehearse SQL migrations and prove constraints on a disposable Neon branch.

The input names a checkout, a list of migration paths relative to that checkout
(directories are searched recursively), and trusted argv templates in commands.
The create and delete templates must each take a standalone {branch} argument.
Create must write only the new branch's PostgreSQL URL to stdout. Delete must
handle a missing branch, since create can fail after Neon has made the branch.
Apply, proof, and rollback receive DATABASE_URL and MIGRATION_GUARD_FILES (a JSON
array of checkout-relative SQL files). Commands run in the checkout. Configure
Neon credentials in the environment and put project/parent flags on create.
"""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, NotRequired, Self
from urllib.parse import urlsplit

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator
from typing_extensions import TypedDict

from foreman.graphs.runtime import (
    GraphCommand,
    Invocation,
    SharedResult,
    SharedStatus,
    open_checkpoint,
)
from foreman.redaction import redact
from foreman.scanners import ScannerName, ScannerStatus, run_scanners

_COMMAND_TIMEOUT_SECONDS = 300
_BRANCH_ARG = "{branch}"
_CONNECTION_URL = re.compile(r"""(?i)postgres(?:ql)?://[^\s"'<>\x60]+""")
_CREDENTIAL = re.compile(
    r"""(?i)\b(?:(?:[\w-]*token|[\w-]*api[_-]?key|password)\s*[:=]\s*|bearer\s+)["']?[^\s"'<>;,]+"""
)
_Argv = Annotated[list[str], Field(min_length=1)]


class _Commands(BaseModel, strict=True, extra="forbid", hide_input_in_errors=True):
    create: _Argv
    apply: _Argv
    proof: _Argv
    rollback: _Argv
    delete: _Argv

    @field_validator("create", "apply", "proof", "rollback", "delete")
    @classmethod
    def validate_argv(cls, argv: list[str]) -> list[str]:
        if (
            not argv[0].strip()
            or argv[0] == _BRANCH_ARG
            or any("\0" in arg for arg in argv)
        ):
            raise ValueError(
                "expected a command with an executable and valid arguments"
            )
        return argv

    @model_validator(mode="after")
    def validate_branch_templates(self) -> Self:
        if any(_BRANCH_ARG not in argv[1:] for argv in (self.create, self.delete)):
            raise ValueError(
                "create and delete must each take a standalone {branch} argument"
            )
        return self


class _Request(BaseModel, strict=True, extra="forbid", hide_input_in_errors=True):
    checkout: str
    migrations: list[str]
    commands: _Commands

    @field_validator("checkout")
    @classmethod
    def validate_checkout(cls, checkout: str) -> str:
        if not checkout.strip() or "\0" in checkout:
            raise ValueError("expected a checkout path")
        return checkout

    @field_validator("migrations")
    @classmethod
    def validate_migrations(cls, migrations: list[str]) -> list[str]:
        if any(
            not path.strip() or "\0" in path or Path(path).is_absolute()
            for path in migrations
        ):
            raise ValueError(
                "migration paths must be nonempty and relative to the checkout"
            )
        return migrations


@dataclass(frozen=True)
class _Context:
    checkout: Path
    migrations: list[str]
    commands: _Commands


class _Input(TypedDict):
    run_id: str


class _Output(TypedDict):
    status: SharedStatus
    reason: NotRequired[str]
    detail: NotRequired[str]
    evidence: dict[str, JsonValue]


class _Identity(_Input):
    graph: str
    repo: str


_Phase = Literal["created", "applied", "proved", "rolled_back", "deleted"]
_PHASES: tuple[_Phase, ...] = ("created", "applied", "proved", "rolled_back", "deleted")


class _State(_Input, _Output):
    squawk: NotRequired[dict[str, JsonValue]]
    branch: NotRequired[str]
    lifecycle: NotRequired[dict[_Phase, dict[str, JsonValue]]]


def _migration_files(checkout: Path, paths: list[str]) -> list[str]:
    files: dict[str, None] = {}
    for path in paths:
        target = (checkout / path).resolve(strict=True)
        target.relative_to(checkout)
        if target.is_dir():
            candidates = sorted(target.rglob("*.sql"))
        elif target.is_file() and target.suffix == ".sql":
            candidates = [target]
        else:
            raise ValueError("expected a SQL file or directory")
        for candidate in candidates:
            resolved = candidate.resolve(strict=True)
            relative = resolved.relative_to(checkout)
            if resolved.is_file() and resolved.suffix == ".sql":
                files[relative.as_posix()] = None
    return list(files)


def _redact_scan(text: str) -> str:
    if key := os.environ.get("NEON_API_KEY"):
        text = text.replace(key, "[redacted]")
    text = _CONNECTION_URL.sub("[redacted:connection URL]", text)
    return redact(_CREDENTIAL.sub("[redacted:credential]", text))


def squawk(state: _Input, runtime: Runtime[_Context]) -> dict[str, object]:
    context = runtime.context
    if not context.migrations:
        return {"status": "no_change", "reason": "no_migrations"}

    scan = run_scanners(
        context.checkout, (ScannerName.squawk,), squawk_paths=context.migrations
    )
    (result,) = scan.results
    findings: list[JsonValue] = [
        {
            "rule_id": _redact_scan(row.rule_id),
            "severity": _redact_scan(row.severity),
            "path": _redact_scan(row.path),
            "line": row.line,
            "message": _redact_scan(row.message),
        }
        for row in result.findings
    ]
    update: dict[str, object] = {
        "squawk": {
            "status": result.status.value,
            "pinned_version": result.pinned_version,
            "installed_version": _redact_scan(result.installed_version)
            if result.installed_version
            else None,
            "exit_code": result.exit_code,
            "findings": findings,
        }
    }
    if scan.stopped_reason or result.status not in (
        ScannerStatus.passed,
        ScannerStatus.findings,
    ):
        detail = scan.stopped_reason or result.detail or "Squawk did not complete."
        return {
            **update,
            "status": "stopped",
            "reason": f"squawk_{result.status.value}",
            "detail": _redact_scan(detail),
        }
    if result.status == ScannerStatus.findings:
        return {**update, "status": "blocked", "reason": "squawk_findings"}
    return {**update, "status": "ok"}


def _execute(
    argv: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    capture_url: bool = False,
) -> tuple[dict[str, JsonValue], str]:
    try:
        process = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture_url else subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "detail": "Command timed out."}, ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "failed", "detail": "Command could not run."}, ""
    if process.returncode:
        return {"status": "failed", "exit_code": process.returncode}, ""
    return {
        "status": "ok",
        "exit_code": 0,
    }, process.stdout.strip() if capture_url else ""


def _postgres_url(url: str) -> bool:
    if not url or any(char.isspace() or not char.isprintable() for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"postgres", "postgresql"} and bool(parsed.hostname)
    except ValueError:
        return False


def branch_apply_rollback(
    state: _State, runtime: Runtime[_Context]
) -> dict[str, object]:
    checkout = runtime.context.checkout
    commands = runtime.context.commands
    branch = f"foreman-migration-{state['run_id']}"
    env = dict(os.environ)
    env.pop("DATABASE_URL", None)
    create = [branch if arg == _BRANCH_ARG else arg for arg in commands.create]
    delete = [branch if arg == _BRANCH_ARG else arg for arg in commands.delete]
    steps: dict[_Phase, dict[str, JsonValue]] = {}
    try:
        steps["created"], url = _execute(create, checkout, env, capture_url=True)
        if steps["created"]["status"] == "ok":
            if not _postgres_url(url):
                steps["created"].update(
                    status="failed", detail="Create did not return a PostgreSQL URL."
                )
            else:
                db_env = {
                    **env,
                    "DATABASE_URL": url,
                    "MIGRATION_GUARD_FILES": json.dumps(runtime.context.migrations),
                }
                steps["applied"], _ = _execute(commands.apply, checkout, db_env)
                if steps["applied"]["status"] == "ok":
                    try:
                        steps["proved"], _ = _execute(commands.proof, checkout, db_env)
                    finally:
                        steps["rolled_back"], _ = _execute(
                            commands.rollback, checkout, db_env
                        )
    finally:
        steps["deleted"], _ = _execute(delete, checkout, env)

    update: dict[str, object] = {"branch": branch, "lifecycle": steps}
    for phase in ("deleted", "created", "applied", "rolled_back", "proved"):
        step = steps.get(phase)
        if step and step["status"] == "failed":
            exit_code = step.get("exit_code")
            status = (
                "blocked"
                if phase == "proved" and isinstance(exit_code, int) and exit_code > 0
                else "stopped"
            )
            return {**update, "status": status, "reason": f"branch_{phase}_failed"}
    return update


def _after_squawk(state: _State) -> SharedStatus:
    return state["status"]


def report(state: _State) -> dict[str, dict[str, JsonValue]]:
    steps = state.get("lifecycle", {})
    lifecycle: dict[str, JsonValue] = {
        phase: steps.get(phase, {"status": "skipped"}) for phase in _PHASES
    }
    return {
        "evidence": {
            "squawk": state.get("squawk"),
            "branch": state.get("branch"),
            "lifecycle": lifecycle,
        }
    }


class _MigrationGuardCommand:
    def run(self, raw: dict[str, JsonValue], invocation: Invocation) -> SharedResult:
        request = _Request.model_validate(raw)
        identity: _Identity = {
            "graph": invocation.graph,
            "repo": invocation.repo,
            "run_id": invocation.run_id,
        }
        if invocation.dry_run:
            return SharedResult(**identity, status="ok")
        try:
            checkout = Path(request.checkout).resolve(strict=True)
            if not checkout.is_dir():
                raise ValueError("expected a checkout directory")
            migrations = _migration_files(checkout, request.migrations)
        except (OSError, RuntimeError, ValueError):
            return SharedResult(
                **identity,
                status="stopped",
                reason="invalid_migration_paths",
                detail="Expected an existing checkout and SQL files or directories within it.",
            )

        graph = StateGraph[_State, _Context, _Input, _Output](
            _State,
            context_schema=_Context,
            input_schema=_Input,
            output_schema=_Output,
        )
        graph.add_node("squawk", squawk)
        graph.add_node("branch_apply_rollback", branch_apply_rollback)
        graph.add_node("report", report)
        graph.add_edge(START, "squawk")
        graph.add_conditional_edges(
            "squawk",
            _after_squawk,
            {
                "ok": "branch_apply_rollback",
                "no_change": "report",
                "blocked": "report",
                "stopped": "report",
            },
        )
        graph.add_edge("branch_apply_rollback", "report")
        graph.add_edge("report", END)
        with open_checkpoint(invocation) as checkpoint:
            output = checkpoint.invoke(
                graph,
                {"run_id": invocation.run_id},
                context=_Context(checkout, migrations, request.commands),
            )
        return SharedResult(**identity, **output)


command: GraphCommand = _MigrationGuardCommand()
