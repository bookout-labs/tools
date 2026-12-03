"""Run a child as the leader of its own process group, which ends with the child and with Foreman."""

import os
import signal
import subprocess
import time
from collections.abc import Generator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from threading import Event
from typing import IO, Literal, TypedDict, Unpack, overload

_stopping = Event()


@contextmanager
def signals_end_foreman() -> Generator[None]:
    """Turn TERM and INT into SystemExit, so Foreman can close its resources."""

    def stop(signum: int, frame: object) -> None:
        _stopping.set()
        raise SystemExit(128 + signum)

    previous = {
        sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _stopping.clear()


class _GroupOptions(TypedDict, total=False):
    cwd: str | os.PathLike[str] | None
    env: Mapping[str, str] | None
    stdin: int | IO[str] | IO[bytes] | None
    stdout: int | IO[str] | IO[bytes] | None
    stderr: int | IO[str] | IO[bytes] | None
    pass_fds: Sequence[int]


@overload
def owned_group(
    command: Sequence[str],
    grace: float = 0,
    *,
    text: Literal[True],
    leave_running: bool = False,
    **options: Unpack[_GroupOptions],
) -> AbstractContextManager[subprocess.Popen[str]]: ...


@overload
def owned_group(
    command: Sequence[str],
    grace: float = 0,
    *,
    text: Literal[False] = False,
    leave_running: bool = False,
    **options: Unpack[_GroupOptions],
) -> AbstractContextManager[subprocess.Popen[bytes]]: ...


@contextmanager
def owned_group(
    command: Sequence[str],
    grace: float = 0,
    *,
    text: bool = False,
    leave_running: bool = False,
    **options: Unpack[_GroupOptions],
) -> Generator[subprocess.Popen[str] | subprocess.Popen[bytes]]:
    """Start a command in a new session. A sent worker call can finish after an exceptional exit.

    With a grace period the group gets TERM first. The block returns only after the group is gone, so nothing
    the child left behind keeps an inherited file descriptor open.
    """
    process = subprocess.Popen(command, start_new_session=True, text=text, **options)
    exited = False
    try:
        yield process
        exited = True
    finally:
        if exited or not leave_running:
            stop_group(process, grace=grace)
            # macOS answers EPERM while only zombies remain.
            with suppress(ProcessLookupError, PermissionError):
                while True:
                    os.killpg(process.pid, 0)
                    time.sleep(0.01)


def stop_group(
    process: subprocess.Popen[str] | subprocess.Popen[bytes],
    *,
    grace: float,
    kill_timeout: float | None = None,
) -> None:
    """Stop an isolated group, giving surviving members time to handle TERM."""
    # macOS can return EPERM for a process group containing only zombies.
    with suppress(ProcessLookupError, PermissionError):
        if grace:
            os.killpg(process.pid, signal.SIGTERM)
            deadline = time.monotonic() + grace
            while (remaining := deadline - time.monotonic()) > 0:
                process.poll()
                os.killpg(process.pid, 0)
                time.sleep(min(remaining, 0.01))
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=kill_timeout)


def wait_for_worker(process: subprocess.Popen[bytes], *, detached: bool) -> int:
    if not detached:
        return process.wait()
    # A graph worker may be waiting in an executor thread while the main thread handles TERM.
    while not _stopping.is_set():
        try:
            return process.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            continue
    raise SystemExit()
