"""The attempt container: the contract's image with its setup run, where the run's check runs (target.yaml item 3).

Workspace owns the run's container. This module is the container host it drives, the docker CLI on the Foreman host.
"""

import codecs
import csv
import io
import locale
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Protocol
from uuid import uuid4

from foreman.process_group import stop_group

CheckLog = Callable[[str], None]
# The contract's setup field: a container has thirty minutes to be ready, from the start of the image pull to the end of the
# last setup command.
SETUP_SECONDS = 1800
LABEL = "foreman.checkout"
# The host's read of a container's state, a network change or a stop, each bounded so a stuck daemon ends in a named failure.
DOCKER_SECONDS = 60


class ContainerUnavailable(RuntimeError):
    """A container that did not build, a setup command that failed or did not end in time, or a container that is gone.
    The step stops with env_unavailable, naming the command."""


class SetupFailed(ContainerUnavailable):
    """A setup command that failed or did not end in time, or a test value the setup needs that the host does not set."""


@dataclass(frozen=True)
class TimedOut:
    """A command Foreman ended at its limit. It is never an exit code."""

    seconds: float
    idle: bool = False


def ended(result: int | TimedOut) -> str:
    """How a command ended, for its evidence."""
    if not isinstance(result, TimedOut):
        return f"exited with {result}"
    if result.idle:
        return f"produced no output for {result.seconds:g} seconds and was stopped"
    return f"did not end within {result.seconds:.0f} seconds"


@dataclass(frozen=True)
class Mount:
    path: Path
    read_only: bool = False


@dataclass(frozen=True)
class ContainerSpec:
    """One attempt container. Each mount is at the same path inside the container as on the host."""

    label: str
    image: str
    workdir: Path
    mounts: tuple[Mount, ...]
    # Each test value is set in the container under its name. The docker client reads it from its own environment, so no
    # value is ever an argument.
    secrets: Mapping[str, str] = field(default_factory=dict[str, str], repr=False)


class ContainerHost(Protocol):
    def create(self, spec: ContainerSpec, timeout: float) -> str: ...
    def run(
        self,
        name: str,
        command: str,
        *,
        cwd: Path,
        log: CheckLog | None,
        timeout: float,
        idle_timeout: float | None = None,
        cancel: Future[None] | None = None,
    ) -> int | TimedOut: ...
    def running(self, name: str) -> bool: ...
    def isolate(self, name: str) -> None: ...
    def leftovers(self, label: str) -> list[str]: ...
    def stop(self, names: Sequence[str]) -> None: ...


def mount_argument(mount: Mount) -> str:
    """docker's --mount value, CSV-quoted so a comma or quote in the path stays part of it."""
    fields = [
        "type=bind",
        f"source={mount.path}",
        f"target={mount.path}",
        *(["readonly"] if mount.read_only else []),
    ]
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow(fields)
    return line.getvalue()


def create_arguments(name: str, spec: ContainerSpec) -> list[str]:
    """The docker run arguments: the image, its own network, its mounts and the names of its test values, and nothing else."""
    return [
        "run",
        "--detach",
        "--rm",
        "--init",
        "--name",
        name,
        "--label",
        f"{LABEL}={spec.label}",
        "--network",
        name,
        "--workdir",
        str(spec.workdir),
        *(
            argument
            for mount in spec.mounts
            for argument in ("--mount", mount_argument(mount))
        ),
        *(argument for secret in spec.secrets for argument in ("--env", secret)),
        spec.image,
        "tail",
        "-f",
        "/dev/null",
    ]


def stream(
    args: Sequence[str],
    log: CheckLog | None,
    timeout: float,
    *,
    idle_timeout: float | None = None,
    cancel: Future[None] | None = None,
) -> int | TimedOut:
    """Stream output and wait for exit. A supervised exec takes EOF as its stop signal."""
    with subprocess.Popen(
        args,
        stdin=subprocess.PIPE if cancel is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=cancel is None,
    ) as process:
        control = process.stdin
        if cancel is not None and control is not None:
            cancel.add_done_callback(lambda _: control.close())
        output = process.stdout
        assert isinstance(output, io.BufferedReader)
        last_output = monotonic()
        wall_deadline = last_output + timeout

        def pump() -> None:
            nonlocal last_output
            encoding = "utf-8" if sys.flags.utf8_mode else locale.getencoding()
            decoder = io.IncrementalNewlineDecoder(
                codecs.getincrementaldecoder(encoding)(errors="replace"), True
            )
            pending = ""
            while chunk := output.read1(io.DEFAULT_BUFFER_SIZE):
                last_output = monotonic()
                if log is not None:
                    *lines, tail = decoder.decode(chunk).split("\n")
                    if lines:
                        lines[0] = pending + lines[0]
                        for line in lines:
                            log(line + "\n")
                        pending = tail
                    else:
                        pending += tail
            if log is not None and (pending := pending + decoder.decode(b"", True)):
                log(pending)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()

        def wait() -> int | TimedOut:
            while True:
                observed = last_output
                deadline, expired = wall_deadline, TimedOut(timeout)
                if idle_timeout is not None and observed + idle_timeout < deadline:
                    deadline, expired = (
                        observed + idle_timeout,
                        TimedOut(idle_timeout, idle=True),
                    )
                reader.join(max(0, deadline - monotonic()))
                draining = reader.is_alive()
                if expired.idle and last_output != observed:
                    continue
                if not draining:
                    try:
                        return process.wait(max(0, deadline - monotonic()))
                    except subprocess.TimeoutExpired:
                        pass
                return expired

        try:
            return wait()
        finally:
            if process.returncode is None:
                if control is None:
                    stop_group(process, grace=0)
                else:
                    control.close()
                    process.wait()
                reader.join()


# Docker exec keeps its stdin open with --interactive. The command gets its own group and still reads /dev/null.
SUPERVISED_EXEC = """
stop() {
    # Signal the PID first in case it has yet to enter its own group.
    kill -s KILL "$child" "-$child" 2>/dev/null || :
    wait "$child" 2>/dev/null
    # Docker's init reaps orphaned descendants. Keep the slot until the group is gone.
    while kill -0 "-$child" 2>/dev/null; do sleep 0.01; done
    wait "$relay"
    exit 137
}
trap stop USR1
exec 3<&0

# Own the output pipe so Docker keeps stdin attached while any descendant holds output open.
pipe_dir=$(mktemp -d) || exit
mkfifo "$pipe_dir/output" || { rmdir "$pipe_dir"; exit 1; }
# FD 4 keeps both opens from blocking. Only the relay and command inherit the ends they use.
exec 4<>"$pipe_dir/output" 5<"$pipe_dir/output" 6>"$pipe_dir/output"
rm "$pipe_dir/output"
rmdir "$pipe_dir"
exec 4<&-
cat <&5 3<&- 5<&- 6>&- &
relay=$!
setsid sh -c "$1" </dev/null >&6 2>&1 3<&- 5<&- 6>&- &
child=$!
exec 5<&- 6>&-
(read -r interrupt; kill -s USR1 "$$") <&3 &
watcher=$!
wait "$child"
status=$?
wait "$relay"
kill "$watcher" 2>/dev/null || :
wait "$watcher" 2>/dev/null
exit "$status"
"""


class DockerHost:
    """The docker CLI. Each container gets a network of its own with the same name, removed with it."""

    def _docker(
        self,
        *args: str,
        timeout: float = DOCKER_SECONDS,
        env: Mapping[str, str] | None = None,
        ok: Sequence[int] = (0,),
    ) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(
                ["docker", *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                env=None if env is None else {**os.environ, **env},
            )
        except subprocess.TimeoutExpired:
            raise ContainerUnavailable(
                f"docker {args[0]} did not end within {timeout:.0f} seconds."
            ) from None
        except OSError as exc:
            raise ContainerUnavailable(
                f"docker could not run ({exc}). Install docker, or start colima, on the Foreman host."
            ) from None
        if result.returncode not in ok:
            raise ContainerUnavailable(
                f"docker {args[0]} exited with {result.returncode}: {result.stderr.strip()}"
            )
        return result

    def create(self, spec: ContainerSpec, timeout: float) -> str:
        name = f"foreman-{uuid4().hex[:16]}"
        self._docker("network", "create", "--label", f"{LABEL}={spec.label}", name)
        try:
            # docker run pulls a missing image, so the pull counts toward the time a container has to be ready.
            self._docker(
                *create_arguments(name, spec), timeout=timeout, env=spec.secrets
            )
        except BaseException:
            self.stop([name])
            raise
        return name

    def run(
        self,
        name: str,
        command: str,
        *,
        cwd: Path,
        log: CheckLog | None,
        timeout: float,
        idle_timeout: float | None = None,
        cancel: Future[None] | None = None,
    ) -> int | TimedOut:
        args = ["docker", "exec", "--workdir", str(cwd)]
        if cancel is None and idle_timeout is None:
            return stream([*args, name, "sh", "-c", command], log, timeout)
        return stream(
            [*args, "--interactive", name, "sh", "-c", SUPERVISED_EXEC, "sh", command],
            log,
            timeout,
            idle_timeout=idle_timeout,
            cancel=cancel or Future(),
        )

    def running(self, name: str) -> bool:
        state = self._docker(
            "container", "inspect", "--format", "{{.State.Running}}", name, ok=(0, 1)
        )
        return state.returncode == 0 and state.stdout.strip() == "true"

    def isolate(self, name: str) -> None:
        """After setup the container keeps loopback only."""
        self._docker("network", "disconnect", name, name)

    def leftovers(self, label: str) -> list[str]:
        listed = self._docker(
            "container",
            "ls",
            "--all",
            "--filter",
            f"label={LABEL}={label}",
            "--format",
            "{{.Names}}",
        )
        return listed.stdout.split()

    def stop(self, names: Sequence[str]) -> None:
        """Stop each container, which --rm then removes, and remove its network. A container already gone is not an error."""
        if not names:
            return
        self._docker("stop", "--time", "5", *names, ok=(0, 1))
        self._docker("network", "rm", *names, ok=(0, 1))
