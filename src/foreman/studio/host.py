"""Local processes and Git history used by Studio releases."""

import http.client
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryFile
from threading import Event, Thread

from pydantic import BaseModel

from foreman.process_group import owned_group, stop_group
from foreman.studio import TOOLS
from foreman.studio.journal import Envelope

LOCAL = "127.0.0.1"
ACTIVE_PORT = 8791
CANDIDATE_PORT = 8789
START_TIMEOUT = 180
STOP_GRACE = 2
GIT_TIMEOUT = 120
SMOKE_TIMEOUT = (
    3900  # The two-target deadline is 3605 seconds before launcher overhead.
)


class Health(BaseModel):
    sha: str
    schema_version: int


def health(port: int) -> Health:
    connection = http.client.HTTPConnection(LOCAL, port, timeout=5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"Receiver health returned HTTP {response.status}.")
        return Health.model_validate_json(response.read())
    finally:
        connection.close()


def handoff(
    port: int, envelope: Envelope
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    connection = http.client.HTTPConnection(LOCAL, port, timeout=30)
    try:
        connection.request(
            "POST",
            "/",
            body=envelope.body,
            headers={
                "X-GitHub-Delivery": envelope.id,
                "X-GitHub-Event": envelope.event,
                "X-Hub-Signature-256": envelope.signature,
            },
        )
        if connection.sock is not None:
            connection.sock.settimeout(None)
        return connection, connection.getresponse()
    except BaseException:
        connection.close()
        raise


@dataclass(frozen=True)
class Worker:
    port: int
    process: subprocess.Popen[str]
    health: Health

    def stop(self) -> None:
        stop_group(self.process, grace=STOP_GRACE, kill_timeout=STOP_GRACE)


class Host:
    def __init__(self, root: Path, source: Path, *, settings_ui: bool = False):
        self.root = root
        self.source = source
        self.settings_ui = settings_ui
        self.changed = Event()

    @property
    def pin(self) -> Path:
        return self.root / "active-pin"

    def write_pin(self, sha: str) -> None:
        with NamedTemporaryFile(
            mode="w", dir=self.root, prefix="pin-", delete=False
        ) as temporary:
            temporary.write(sha + "\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        Path(temporary.name).replace(self.pin)

    def start(self, sha: str, port: int) -> Worker:
        command = [
            "uvx",
            "--from",
            f"git+https://github.com/{TOOLS}@{sha}",
            "foreman",
            "receive",
            "--managed",
            "--port",
            str(port),
        ]
        env = os.environ.copy()
        env.pop("FOREMAN_SETTINGS_UI", None)
        if self.settings_ui:
            env["FOREMAN_USE_SETTINGS"] = "1"
            if port == ACTIVE_PORT:
                env["FOREMAN_SETTINGS_UI"] = "1"
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
            env=env,
        )
        ready = Event()
        installed = Event()

        def log() -> None:
            assert process.stdout is not None
            with process.stdout:
                for line in process.stdout:
                    print(line, end="", flush=True)
                    if line.rstrip() == f"receiving on {LOCAL}:{port}":
                        ready.set()
            ready.set()
            if installed.is_set():
                self.changed.set()

        Thread(target=log, daemon=True).start()
        try:
            if not ready.wait(START_TIMEOUT) or process.poll() is not None:
                raise OSError(f"Receiver {sha} did not start on port {port}.")
            running = health(port)
            if running.sha != sha:
                raise OSError(
                    f"Receiver on port {port} runs {running.sha}, expected {sha}."
                )
            installed.set()
            if process.poll() is not None:
                raise OSError(f"Receiver {sha} exited during startup.")
            return Worker(port, process, running)
        except (OSError, ValueError, http.client.HTTPException):
            stop_group(process, grace=STOP_GRACE, kill_timeout=STOP_GRACE)
            raise

    def fetch(self, sha: str) -> None:
        subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                f"https://github.com/{TOOLS}.git",
                "refs/heads/main:refs/remotes/studio/main",
            ],
            cwd=self.source,
            stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
            check=True,
        )
        if not self.ancestor(sha, "refs/remotes/studio/main"):
            raise OSError(f"Tools main no longer contains {sha}.")

    def verify_initial(self, tag: str, sha: str) -> None:
        ref = f"refs/tags/{tag}"
        kind = subprocess.check_output(
            ["git", "cat-file", "-t", ref],
            cwd=self.source,
            text=True,
            timeout=GIT_TIMEOUT,
        ).strip()
        target = subprocess.check_output(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=self.source,
            text=True,
            timeout=GIT_TIMEOUT,
        ).strip()
        if kind != "tag" or target != sha:
            raise ValueError(
                f"The annotated initial tag {tag} does not point to {sha}."
            )

    def ancestor(self, ancestor: str, sha: str) -> bool:
        if ancestor == sha:
            return True
        answer = subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, sha],
            cwd=self.source,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
            check=False,
        )
        return answer.returncode == 0

    def smoke(self, sha: str) -> tuple[int, str]:
        checkout = self.root / f"smoke-{sha}"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(checkout), sha],
            cwd=self.source,
            timeout=GIT_TIMEOUT,
            check=True,
        )
        try:
            with TemporaryFile(mode="w+t", dir=self.root) as output:
                with owned_group(
                    ["uv", "run", "--locked", "foreman", "smoke"],
                    cwd=checkout,
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, "FOREMAN_STUDIO_RELEASE_SMOKE": "1"},
                ) as process:
                    code = process.wait(timeout=SMOKE_TIMEOUT)
                output.seek(0)
                return code, output.read()
        finally:
            subprocess.run(
                ["git", "worktree", "remove", str(checkout)],
                cwd=self.source,
                timeout=GIT_TIMEOUT,
                check=True,
            )
