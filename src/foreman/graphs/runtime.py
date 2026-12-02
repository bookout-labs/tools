"""Typed CLI and checkpoint contracts for shared graphs."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
import json
from math import isfinite
from pathlib import Path
import re
import sys
from typing import (
    TYPE_CHECKING,
    Literal,
    NotRequired,
    Protocol,
    Self,
    TypedDict,
    TypeVar,
    runtime_checkable,
)
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import StateGraph
from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from foreman.graphs import GraphLoadError, GraphLookupError, load_graph
from foreman.redaction import redact
from foreman.state import state_home
from foreman.worker import CommandRunner

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

SharedStatus = Literal["ok", "no_change", "blocked", "stopped"]
_EXIT_CODES: dict[SharedStatus, int] = {
    "ok": 0,
    "no_change": 0,
    "blocked": 3,
    "stopped": 1,
}
_INPUT_LIMIT = 64 * 1024
_INPUT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


class SharedInputError(ValueError):
    pass


class SharedAttempt(TypedDict):
    node: str
    model: str | None
    outcome: str
    usage: dict[str, int | float | str | None] | None


class SharedState(TypedDict):
    run_id: str
    status: NotRequired[SharedStatus]
    reason: NotRequired[str | None]
    detail: NotRequired[str | None]
    attempts: NotRequired[list[SharedAttempt]]


class Invocation(BaseModel, strict=True, extra="forbid", frozen=True):
    graph: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    repo: str
    worker_runner: CommandRunner
    publish: bool = False
    dry_run: bool = False
    run_id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-f0-9]{32}$")

    @field_validator("repo")
    @classmethod
    def validate_repo(cls, repo: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[
            1
        ] in {".", ".."}:
            raise ValueError("--repo must be OWNER/NAME without dot segments")
        return repo

    @model_validator(mode="after")
    def validate_flags(self) -> Self:
        if self.dry_run and self.publish:
            raise ValueError("--dry-run and --publish cannot be combined")
        if self.graph == "migration-guard" and self.publish:
            raise ValueError("migration-guard does not accept --publish")
        return self


class SharedResult(BaseModel, strict=True, extra="forbid", frozen=True):
    graph: str
    repo: str
    run_id: str
    status: SharedStatus
    reason: str | None = None
    detail: str | None = None
    evidence: dict[str, JsonValue] = Field(default_factory=dict)


@runtime_checkable
class GraphCommand(Protocol):
    def run(self, raw: dict[str, JsonValue], invocation: Invocation) -> SharedResult:
        """Validate input strictly before opening services. In a dry run, return after validation."""
        ...


_State = TypeVar("_State")
_Context = TypeVar("_Context", bound="DataclassInstance | None")
_Input = TypeVar("_Input")
_Output = TypeVar("_Output")


@dataclass(frozen=True)
class SharedCheckpoint:
    db_path: Path
    run_id: str

    def invoke(
        self,
        graph: StateGraph[_State, _Context, _Input, _Output],
        inputs: _Input,
        *,
        context: _Context,
    ) -> _Output:
        with SqliteSaver.from_conn_string(str(self.db_path)) as saver:
            result = graph.compile(checkpointer=saver).invoke(
                inputs,
                {"configurable": {"thread_id": self.run_id}},
                context=context,
                durability="sync",
                version="v2",
            )
        return result.value


@contextmanager
def open_checkpoint(invocation: Invocation) -> Generator[SharedCheckpoint]:
    """Reserve one fresh SQLite checkpoint for a validated, non-dry invocation."""
    if invocation.dry_run:
        raise ValueError("a dry run cannot open a checkpoint")
    directory = (
        state_home() / "foreman" / "shared" / invocation.graph / invocation.run_id
    )
    directory.mkdir(mode=0o700, parents=True)
    yield SharedCheckpoint(directory / "checkpoint.sqlite3", invocation.run_id)


def _finite_number(token: str) -> float:
    value = float(token)
    if not isfinite(value):
        raise ValueError("JSON numbers must be finite")
    return value


def _read_input(path: Path | None) -> dict[str, JsonValue]:
    if path is None:
        return {}
    try:
        with path.open("rb") as source:
            data = source.read(_INPUT_LIMIT + 1)
    except OSError as exc:
        raise SharedInputError(
            f"cannot read --input ({exc.strerror or type(exc).__name__})"
        ) from exc
    if len(data) > _INPUT_LIMIT:
        raise SharedInputError("--input exceeds 64 KiB")
    try:
        raw: object = json.loads(
            data, parse_constant=_finite_number, parse_float=_finite_number
        )
        return _INPUT.validate_python(raw, strict=True)
    except (RecursionError, ValueError) as exc:
        raise SharedInputError("--input must contain a valid JSON object") from exc


def _input_error(error: ValidationError) -> str:
    return "; ".join(
        item["msg"]
        for item in error.errors(
            include_input=False, include_url=False, include_context=False
        )
    )


def run_shared(
    graph: str,
    repo: str,
    *,
    input_path: Path | None,
    publish: bool,
    dry_run: bool,
    worker_runner: CommandRunner,
) -> int:
    """Run one registered shared command and write its CLI result."""
    invocation: Invocation | None = None
    try:
        command = load_graph(graph)
        if command is None:
            raise GraphLookupError("delivery uses its own runner")
        invocation = Invocation(
            graph=graph,
            repo=repo,
            publish=publish,
            dry_run=dry_run,
            worker_runner=worker_runner,
        )
        result = command.run(_read_input(input_path), invocation)
        if (result.graph, result.repo, result.run_id) != (
            graph,
            repo,
            invocation.run_id,
        ):
            raise GraphLoadError(
                f"graph {graph!r} returned a result for a different invocation"
            )
        if dry_run and result.status in {"ok", "no_change"}:
            print(f"dry run {graph} {repo}")
        else:
            print(result.model_dump_json())
        return _EXIT_CODES[result.status]
    except (GraphLookupError, SharedInputError, ValidationError) as exc:
        print(
            redact(_input_error(exc) if isinstance(exc, ValidationError) else str(exc)),
            file=sys.stderr,
        )
        return 2
    except GraphLoadError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        run = f" in run {invocation.run_id}" if invocation else ""
        print(f"graph {graph!r} failed{run} ({type(exc).__name__})", file=sys.stderr)
        return 1
