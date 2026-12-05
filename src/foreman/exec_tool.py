"""The one tool a worker runs commands with. Each command runs in the run's attempt container, never on the Foreman host
(target.yaml item 3), so the worker's CLI stays on the host with its login and the container holds no credential.

A stdio MCP server the worker's CLI starts: `python -m foreman.exec_tool CONTAINER WORKDIR SECONDS [COMMAND ...]`. Named
commands are the only ones it runs, as for a reviewer granted its diff command and the contract's check.
"""

import os
import sys
from collections.abc import Sequence
from concurrent.futures import Future
from pathlib import Path
from threading import Condition, Thread

from pydantic import BaseModel, TypeAdapter, ValidationError

from foreman.container import ContainerHost, ContainerUnavailable, DockerHost, ended

NAME = "exec"
DEFAULT_IDLE_TIMEOUT = 180.0
TOOL = {
    "name": NAME,
    "description": "Run one shell command in the run's attempt container, in the checkout, and return its output and how it ended.",
    "inputSchema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
        "additionalProperties": False,
    },
}


def idle_limit(seconds: float) -> float:
    try:
        configured = float(
            os.environ.get("FOREMAN_EXEC_IDLE_TIMEOUT_SECONDS", DEFAULT_IDLE_TIMEOUT)
        )
    except ValueError:
        configured = DEFAULT_IDLE_TIMEOUT
    return min(configured if configured > 0 else DEFAULT_IDLE_TIMEOUT, seconds)


def run(
    host: ContainerHost,
    container: str,
    workdir: Path,
    seconds: float,
    only: Sequence[str],
    command: str,
    cancel: Future[None] | None = None,
) -> tuple[str, bool]:
    """The tool's text and whether it is an error."""
    if only and command.strip() not in only:
        return f"Foreman runs only these commands here: {list(only)}.", True
    lines: list[str] = []
    try:
        result = host.run(
            container,
            command,
            cwd=workdir,
            log=lines.append,
            timeout=seconds,
            idle_timeout=idle_limit(seconds),
            cancel=cancel or Future(),
        )
    except ContainerUnavailable as exc:
        return str(exc), True
    return f"{''.join(lines)}\nThe command {ended(result)}.", result != 0


class Request(BaseModel):
    """One JSON-RPC message. A notification has no id and gets no answer."""

    id: int | str | None = None
    method: str
    params: dict[str, object] = {}


class Arguments(BaseModel):
    command: str


ANSWER = TypeAdapter(dict[str, object])


def answer(
    request: Request,
    host: ContainerHost,
    container: str,
    workdir: Path,
    seconds: float,
    only: Sequence[str],
    cancel: Future[None] | None = None,
) -> dict[str, object] | None:
    """The JSON-RPC response to one request, or None for a notification."""
    if request.id is None:
        return None
    params = request.params
    if request.method == "initialize":
        result: dict[str, object] = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "foreman", "version": "1"},
        }
    elif request.method == "tools/list":
        result = {"tools": [TOOL]}
    elif request.method == "tools/call" and params.get("name") == NAME:
        try:
            command = Arguments.model_validate(params.get("arguments")).command
        except ValidationError:
            text, error = "The exec tool takes one string, command.", True
        else:
            text, error = run(host, container, workdir, seconds, only, command, cancel)
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    elif request.method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": request.id,
            "error": {"code": -32601, "message": f"Unknown method {request.method!r}."},
        }
    return {"jsonrpc": "2.0", "id": request.id, "result": result}


def main(argv: Sequence[str] = sys.argv[1:], host: ContainerHost | None = None) -> None:
    container, directory, limit, *only = argv
    docker = host or DockerHost()
    workdir, seconds = Path(directory), float(limit)
    ready = Condition()
    # The first request owns the slot until its command exits, even after cancellation.
    pending: dict[int | str, tuple[Request, Future[None]]] = {}

    def write(response: dict[str, object]) -> None:
        sys.stdout.write(ANSWER.dump_json(response).decode() + "\n")
        sys.stdout.flush()

    def start_next() -> None:
        if pending:
            request_id = next(iter(pending))
            Thread(target=execute, args=(request_id, *pending[request_id])).start()
        else:
            ready.notify_all()

    def execute(request_id: int | str, request: Request, cancel: Future[None]) -> None:
        response = None
        try:
            response = answer(
                request, docker, container, workdir, seconds, only, cancel
            )
        finally:
            with ready:
                del pending[request_id]
                start_next()
                if response is not None and not cancel.cancelled():
                    write(response)

    for line in sys.stdin:
        if not line.strip():
            continue
        request = Request.model_validate_json(line)
        with ready:
            if request.method == "tools/call" and request.id is not None:
                pending[request.id] = request, Future()
                if len(pending) == 1:
                    start_next()
            elif request.method == "notifications/cancelled":
                cancelled = request.params.get("requestId")
                if isinstance(cancelled, (int, str)) and cancelled in pending:
                    if cancelled == next(iter(pending)):
                        pending[cancelled][1].cancel()
                    else:
                        del pending[cancelled]
            elif (
                response := answer(request, docker, container, workdir, seconds, only)
            ) is not None:
                write(response)
    with ready:
        ready.wait_for(lambda: not pending)


if __name__ == "__main__":
    main()
