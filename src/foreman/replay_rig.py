"""Run a pinned replay adapter with read-only exports and loopback-only networking."""

import subprocess
import tarfile
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated
from uuid import uuid4

from pydantic import BaseModel, Field, ValidationError

from foreman.container import ContainerUnavailable, Mount, mount_argument
from foreman.contract import RelativePath, under_directory, verify_directory
from foreman.contracts import InvalidOutput, Text
from foreman.stage_output import spec_digest
from foreman.synthetic_replay import (
    Exchange,
    ExpectedTrace,
    Mode,
    Operation,
    Replacement,
    ReplayIdentity,
    ReplayModel,
    SealedReplay,
    Values,
    compare,
    drawn_replacement,
    recover,
    seal,
)
from foreman.workspace import Workspace, WorkspaceError, commit_sha


class Fixture(ReplayModel):
    issue: Text
    replay: RelativePath
    image: Text
    timeout_seconds: Annotated[int, Field(gt=0, le=1800)]
    events: list[Values] = Field(min_length=1)
    observations: list[Text] = Field(min_length=1)


class Requirements(ReplayModel):
    replacements: list[Replacement]


def read_replay_pins(
    workspace: Workspace,
    base: str,
    drawing: str,
    skill: str,
    fixture_path: str,
    starting_state_path: str,
) -> tuple[Fixture, bytes, bytes, bytes]:
    fixture = workspace.tracked_file(drawing, fixture_path)
    state = workspace.tracked_file(drawing, starting_state_path)
    if fixture is None or state is None:
        raise InvalidOutput(
            "Replay fixture and starting state must be tracked at the approved drawing."
        )
    try:
        config = Fixture.model_validate_json(fixture)
    except ValidationError as exc:
        raise InvalidOutput(
            f"Correct the pinned replay fixture {fixture_path}: {exc}"
        ) from exc
    directory = verify_directory(skill)
    if not directory or not under_directory(config.replay, directory):
        raise InvalidOutput(
            f"Name a replay entry inside the pinned verify skill directory in {fixture_path}."
        )
    adapter = workspace.tracked_file(base, config.replay)
    if adapter is None:
        raise InvalidOutput(
            f"Replay entry {config.replay} must be a tracked regular file at the admitted base."
        )
    return config, fixture, state, adapter


def _run(args: list[str], *, timeout: float, data: bytes | None = None) -> bytes:
    try:
        return subprocess.run(
            args, input=data, capture_output=True, check=True, timeout=timeout
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        # Adapter stderr can contain uncontrolled candidate output. Keep it inside the rig.
        raise ContainerUnavailable(
            f"Replay {args[0]} {args[1]} failed ({exc.__class__.__name__})."
        ) from None


@dataclass(frozen=True)
class ReplayRig:
    workspace: Workspace
    base: str
    drawing: str
    verify_skill: str
    fixture_path: str
    starting_state_path: str
    evidence: Path

    def _inputs(self) -> tuple[Fixture, bytes, bytes, bytes]:
        try:
            return read_replay_pins(
                self.workspace,
                self.base,
                self.drawing,
                self.verify_skill,
                self.fixture_path,
                self.starting_state_path,
            )
        except (WorkspaceError, InvalidOutput) as exc:
            raise ContainerUnavailable(str(exc)) from exc

    @contextmanager
    def _open(
        self, inputs: tuple[Fixture, bytes, bytes, bytes], head: str | None
    ) -> Generator[Exchange]:
        config, fixture, state, adapter = inputs
        self.evidence.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="rig-", dir=self.evidence) as directory:
            root = Path(directory).resolve()
            root.chmod(0o755)
            for name, contents in (
                ("fixture.json", fixture),
                ("starting-state.json", state),
                ("replay.py", adapter),
            ):
                (root / name).write_bytes(contents)
                (root / name).chmod(0o444)
            candidate = root / "candidate"
            candidate.mkdir()
            if head is not None:
                if commit_sha(head) is None:
                    raise ContainerUnavailable(
                        "Replay requires an exact candidate commit."
                    )
                archive = root / "candidate.tar"
                _run(
                    [
                        "git",
                        "-C",
                        str(self.workspace.root),
                        "--no-replace-objects",
                        "archive",
                        f"--output={archive}",
                        f"{head}^{{commit}}",
                    ],
                    timeout=30,
                )
                with tarfile.open(archive) as tree:
                    tree.extractall(candidate, filter="data")
                archive.unlink()
            name = f"foreman-replay-{uuid4().hex}"
            deadline = monotonic() + config.timeout_seconds
            try:
                _run(
                    [
                        "docker",
                        "run",
                        "-d",
                        "--rm",
                        "--init",
                        "--pull=never",
                        "--name",
                        name,
                        "--network=none",
                        "--read-only",
                        "--cap-drop=ALL",
                        "--security-opt=no-new-privileges",
                        "--pids-limit=64",
                        "--memory=512m",
                        "--cpus=1",
                        "--user=65534:65534",
                        "--tmpfs=/rig:rw,nosuid,nodev,noexec,size=32m,mode=1777",
                        "--workdir=/rig",
                        "--env=HOME=/rig",
                        "--env=TMPDIR=/rig",
                        "--env=PYTHONDONTWRITEBYTECODE=1",
                        "--log-driver=none",
                        "--mount",
                        mount_argument(Mount(root, read_only=True)),
                        "--entrypoint=sleep",
                        "--",
                        config.image,
                        str(config.timeout_seconds),
                    ],
                    timeout=config.timeout_seconds,
                )

                def exchange(operation: Operation, payload: BaseModel | None) -> bytes:
                    return _run(
                        [
                            "docker",
                            "exec",
                            "-i",
                            name,
                            "sh",
                            "-c",
                            'python -I "$@" >/rig/reply 2>/dev/null && cat /rig/reply',
                            "replay",
                            str(root / "replay.py"),
                            operation,
                            str(root),
                        ],
                        timeout=max(0.001, deadline - monotonic()),
                        data=payload.model_dump_json().encode()
                        if payload is not None
                        else b"null",
                    )

                yield exchange
            finally:
                with suppress(ContainerUnavailable):
                    _run(["docker", "stop", "--time", "0", name], timeout=10)

    @staticmethod
    def _preflight(config: Fixture, trace: ExpectedTrace, exchange: Exchange) -> None:
        if missing := {f"{row.stage}.{row.step}" for row in trace.rows}.difference(
            config.observations
        ):
            raise ContainerUnavailable(
                f"Replay fixture does not observe {', '.join(sorted(missing))}."
            )
        exchange(
            "preflight",
            Requirements(
                replacements=[
                    replacement
                    for row in trace.rows
                    if (replacement := drawn_replacement(row)) is not None
                ]
            ),
        )

    def preflight(self, trace: ExpectedTrace) -> None:
        inputs = self._inputs()
        try:
            with self._open(inputs, None) as exchange:
                self._preflight(inputs[0], trace, exchange)
        except OSError as exc:
            raise ContainerUnavailable(
                f"Replay preflight could not create its read-only exports ({exc.__class__.__name__})."
            ) from None

    def _identity(
        self,
        admission: str,
        head: str,
        trace_digest: str,
        mode: Mode,
        fixture: bytes,
        starting_state: bytes,
    ) -> ReplayIdentity:
        return ReplayIdentity(
            admission=admission,
            head=head,
            trace=trace_digest,
            fixture=spec_digest(
                [self.drawing, self.fixture_path, sha256(fixture).hexdigest()]
            ),
            starting_state=spec_digest(
                [
                    self.drawing,
                    self.starting_state_path,
                    sha256(starting_state).hexdigest(),
                ]
            ),
            mode=mode,
        )

    def read(
        self, admission: str, head: str, trace_digest: str, mode: Mode
    ) -> SealedReplay | None:
        _, fixture, starting_state, _ = self._inputs()
        identity = self._identity(
            admission, head, trace_digest, mode, fixture, starting_state
        )
        return recover(self.evidence / identity.filename, identity)

    def replay(
        self,
        admission: str,
        head: str,
        trace_digest: str,
        trace: ExpectedTrace,
        mode: Mode,
    ) -> SealedReplay:
        """Run a validated trace whose digest is bound to the accepted checker receipt."""
        inputs = self._inputs()
        identity = self._identity(
            admission, head, trace_digest, mode, inputs[1], inputs[2]
        )
        path = self.evidence / identity.filename
        if (saved := recover(path, identity)) is not None:
            return saved
        try:
            with self._open(inputs, head) as exchange:
                self._preflight(inputs[0], trace, exchange)
                report = compare(identity, trace, exchange)
            return seal(path, report)
        except (OSError, tarfile.TarError, ValidationError) as exc:
            raise ContainerUnavailable(
                f"Replay could not complete and seal its report ({exc.__class__.__name__})."
            ) from None
