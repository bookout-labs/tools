"""The receiver: plain code on the Foreman host that takes each delivery from the App's webhook, verifies its signature and
hands it unchanged to accept, then runs its answers. It calls no model, and neither does accept."""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future, wait
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import NamedTemporaryFile

from typing_extensions import override

from foreman.accept import REPOSITORY, Accepted, AcceptError, SavedRuns, accept_event
from foreman.credentials import CredentialFailure, credentials
from foreman.github import STOPPED_LABEL, Forge, ForgeError
from foreman.redaction import redact
from foreman.release import release
from foreman.settings import SettingsStore
from foreman.state import SCHEMA_VERSION, CheckpointVersionError
from foreman.status import notify_command
from foreman.studio import PORT as PORT
from foreman.studio.host import LOCAL
from foreman.studio.settings_ui import SettingsUI, is_settings_path

SECRET_PATH = "~/.config/bookout-foreman/webhook-secret"
# GitHub waits 10 seconds for a reply and caps a delivery's payload at 25 MB.
TIMEOUT = 10
FORWARD_TIMEOUT = 60
MAX_BODY = 25 * 1024 * 1024

Command = Callable[[list[str]], int]
Released = Callable[[Accepted], list[str]]


class Refused(Exception):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status


def webhook_secret() -> bytes:
    """The App's webhook secret from the owner-only file FOREMAN_WEBHOOK_SECRET_PATH names. Its text is never shown."""
    path = Path(os.environ.get("FOREMAN_WEBHOOK_SECRET_PATH", SECRET_PATH)).expanduser()
    if path.stat().st_mode & 0o077:
        raise ValueError(f"{path} must have owner-only permissions")
    if not (secret := path.read_bytes().rstrip(b"\r\n")):
        raise ValueError(f"{path} is empty")
    return secret


def signature_for(body: bytes, secret: bytes) -> str:
    return "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()


def verified_payload(
    event: str | None, signature: str | None, body: bytes, secret: bytes
) -> object:
    expected = signature_for(body, secret)
    if signature is None or not hmac.compare_digest(
        expected.encode(), signature.encode()
    ):
        raise Refused(401, "bad signature")
    if not event:
        raise Refused(400, "no X-GitHub-Event")
    try:
        return json.loads(body)
    except ValueError:
        raise Refused(400, "body is not JSON") from None


def receive(
    event: str | None,
    signature: str | None,
    body: bytes,
    secret: bytes,
    runs: SavedRuns,
    merge_repository: Callable[[str], None],
) -> list[Accepted]:
    payload = verified_payload(event, signature, body, secret)
    assert event is not None
    try:
        return accept_event(event, payload, runs, merge_repository=merge_repository)
    except AcceptError as exc:
        raise Refused(400, str(exc)) from None


def answered(answers: list[Accepted]) -> str:
    """The line that reports accept's answers: ignored, or each start or wake."""
    return (
        ", ".join(f"{answer.action} {answer.repo}#{answer.issue}" for answer in answers)
        or "ignored"
    )


def run_answer(
    answer: Accepted, command: Command, released: Released, dependent_command: Command
) -> None:
    """Run start or wake, then start each issue the run's checkpoint saves as released, as an accepted delivery starts. A
    recheck runs no command: it starts each open dependent of the closed issue. The run's output carries the target
    repository's check output, so it is never read."""
    args = [answer.action, "--repo", answer.repo, "--issue", str(answer.issue)]
    if answer.merged_pr is not None:
        args.extend(("--merged-pr", str(answer.merged_pr)))
    if answer.action != "recheck" and (code := command(args)):
        print(f"{answer.action} {answer.repo}#{answer.issue} exited {code}", flush=True)
        if answer.action in ("start", "wake") and code not in (3, 75):
            notify_command(
                repo=answer.repo,
                number=answer.issue,
                label=STOPPED_LABEL,
                text=(
                    f"Foreman {answer.action} exited unexpectedly with code {code}. "
                    "Check the receiver log on the Foreman host; the GitHub issue label was not updated by this notice."
                ),
                facts=(f"Action: {answer.action}", f"Exit code: {code}"),
            )
    dependents: list[Future[None]] = []
    for issue in released(answer):
        repo, _, number = issue.rpartition("#")
        dependents.append(
            start(Accepted("start", repo, int(number)), dependent_command, released)
        )
    wait(dependents)
    for dependent in dependents:
        dependent.result()


def background(name: str, work: Callable[[], None]) -> Future[None]:
    completion: Future[None] = Future()

    def run() -> None:
        try:
            work()
        except Exception as exc:
            print(f"{name}: {redact(str(exc))}", flush=True)
            completion.set_exception(exc)
        else:
            completion.set_result(None)

    threading.Thread(target=run, name=name).start()
    return completion


def start(
    answer: Accepted,
    command: Command,
    released: Released,
    dependent_command: Command | None = None,
) -> Future[None]:
    return background(
        f"foreman {answer.action} {answer.repo}#{answer.issue}",
        partial(run_answer, answer, command, released, dependent_command or command),
    )


def run_foreman(args: list[str], *, cli: list[str] | None = None) -> int:
    """Run one foreman command in its own process, which shares the receiver's output, and return its exit code. A run sets
    signal handlers, which only a process's main thread can do, so it never runs in the receiver's thread."""
    env = None
    if args[0] == "wake":
        try:
            env = {**os.environ, **credentials.wake_environment(args[2])}
        except CredentialFailure as exc:
            # The delivery is already acknowledged, so the wake still runs and mints its own token.
            print(exc, file=sys.stderr, flush=True)
    return subprocess.run(
        [*(cli or [sys.executable, "-m", "foreman"]), *args], env=env, check=False
    ).returncode


def release_answers(line: str) -> list[Accepted]:
    """Read the answers printed by the saving release's accept command."""
    if line.strip() == "ignored":
        return []
    answers: list[Accepted] = []
    for item in line.strip().split(", "):
        match item.split():
            case ("start" | "wake" | "escape" | "recheck" as action, target):
                repo, _, issue = target.rpartition("#")
                if (
                    REPOSITORY.fullmatch(repo)
                    and issue.isascii()
                    and issue.isdecimal()
                    and int(issue) > 0
                ):
                    answers.append(Accepted(action, repo, int(issue)))
                    continue
            case _:
                pass
        raise AcceptError("saving release printed an invalid accept answer")
    return answers


def listener(
    address: tuple[str, int],
    secret: bytes,
    runs: SavedRuns,
    command: Command,
    released: Released,
    forge: Forge,
    *,
    managed: bool = False,
    settings: SettingsStore | None = None,
) -> ThreadingHTTPServer:
    """Read each delivery on its own connection, so a stalled one delays no other, and decide them one at a time. Each answer
    runs in its own thread once GitHub has its reply, so a long run delays no later delivery, and a wake for a running run
    waits for its lock there. The issue's lock serializes the runs of one issue."""
    if settings is not None and (not managed or address[0] != LOCAL):
        raise ValueError(
            "Settings require a managed receiver bound to literal 127.0.0.1"
        )
    deciding = threading.Lock()
    writing_notice = threading.Lock()
    waking: dict[tuple[str, int, str | None, str | None], Future[None]] = {}

    def wake(
        answer: Accepted, event: str | None, signature: str | None
    ) -> Future[None]:
        key = answer.repo.casefold(), answer.issue, event, signature

        def handle() -> None:
            try:
                run_answer(answer, command, released, command)
            finally:
                with deciding:
                    del waking[key]

        with deciding:
            if key not in waking:
                waking[key] = background(
                    f"foreman wake {answer.repo}#{answer.issue}", handle
                )
            return waking[key]

    def forward(repo: str, issue: int, delivery: tuple[str, bytes] | None) -> None:
        saved = runs.saving_commit(repo, issue)
        cli = [
            "uvx",
            "--from",
            f"git+https://github.com/bookout-labs/tools@{saved}",
            "foreman",
        ]
        try:
            startable = (
                saved is not None
                and subprocess.run(
                    [*cli, "--help"],
                    stdout=subprocess.DEVNULL,
                    timeout=FORWARD_TIMEOUT,
                    check=False,
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            if managed and isinstance(exc, subprocess.TimeoutExpired):
                raise
            startable = False
        if not startable:
            notice = f"Foreman could not continue {repo}#{issue} on its saving release."
            facts = [
                f"Saving commit: `{saved}`."
                if saved
                else "Saving commit: no saving commit recorded.",
                f"Receiver commit: `{release() or 'no receiver commit recorded'}`.",
            ]
            if delivery is None:
                print(notice, *facts, flush=True)
            else:
                try:
                    with writing_notice:
                        forge.upsert_comment(
                            repo,
                            issue,
                            notice
                            + " Pin the receiver to the saving commit until the run ends, "
                            "or open a new issue for the work.",
                            facts,
                            marker="<!-- foreman saving release refused -->",
                        )
                except ForgeError as exc:
                    print(
                        notice,
                        *facts,
                        f"Could not write the issue comment: {exc}",
                        flush=True,
                    )
            return
        if delivery is None:
            answers = [Accepted("wake", repo, issue)]
        else:
            event, body = delivery
            try:
                with NamedTemporaryFile(
                    prefix="foreman-delivery-", suffix=".json"
                ) as payload:
                    payload.write(body)
                    payload.flush()
                    accepted = subprocess.run(
                        [*cli, "accept", "--event", event, payload.name],
                        stdout=subprocess.PIPE,
                        text=True,
                        timeout=FORWARD_TIMEOUT,
                        check=False,
                    )
                if accepted.returncode:
                    print(
                        f"accept {repo}#{issue} exited {accepted.returncode}",
                        flush=True,
                    )
                    return
                answers = release_answers(accepted.stdout)
            except (OSError, subprocess.TimeoutExpired, AcceptError) as exc:
                if managed and isinstance(exc, subprocess.TimeoutExpired):
                    raise
                print(f"accept {repo}#{issue}: {exc}", flush=True)
                return

        children = [
            start(answer, partial(run_foreman, cli=cli), released, command)
            for answer in answers
        ]
        if managed:
            wait(children)
            for child in children:
                child.result()

    class Delivery(BaseHTTPRequestHandler):
        timeout = TIMEOUT

        def do_GET(self) -> None:
            if ui is not None and is_settings_path(self.path):
                ui.serve(self)
            elif managed and self.path == "/health":
                self.reply(
                    200,
                    "-",
                    json.dumps({"sha": release(), "schema_version": SCHEMA_VERSION}),
                )
            else:
                self.send_error(501)

        def do_PUT(self) -> None:
            if ui is not None and is_settings_path(self.path):
                ui.serve(self)
            else:
                self.send_error(501)

        def do_POST(self) -> None:
            if ui is not None and is_settings_path(self.path):
                return ui.serve(self)
            delivery = self.headers.get("X-GitHub-Delivery", "-")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or len(length) > 10:
                return self.reply(411, delivery, "refused no Content-Length")
            if int(length) > MAX_BODY:
                return self.reply(413, delivery, "refused body too large")
            try:
                body = self.rfile.read(int(length))
            except TimeoutError:
                return self.reply(408, delivery, "refused body not sent")
            routes: list[tuple[str, int, tuple[str, bytes] | None]] = []
            event = self.headers.get("X-GitHub-Event")
            signature = self.headers.get("X-Hub-Signature-256")

            def merge_repository(repo: str) -> None:
                routes.extend((repo, issue, None) for issue in runs.unreadable_in(repo))

            try:
                with deciding:
                    answers = receive(
                        event, signature, body, secret, runs, merge_repository
                    )
            except Refused as exc:
                return self.reply(exc.status, delivery, f"refused {exc}")
            except CheckpointVersionError as exc:
                assert event is not None
                repo, _, issue = exc.thread.rpartition("#")
                routes.append((repo, int(issue), (event, body)))
                answers = []
            line = (
                ", ".join(
                    filter(
                        None,
                        (
                            answered(answers) if answers else "",
                            f"forwarding {len(routes)}" if routes else "",
                        ),
                    )
                )
                or "ignored"
            )
            self.begin_reply(200 if managed else 202)
            if not managed:
                self.finish_reply(delivery, line)
            work = [
                wake(answer, event, signature)
                if answer.action == "wake"
                else start(answer, command, released)
                for answer in answers
            ]
            for repo, issue, request in routes:
                work.append(
                    background(
                        f"foreman forward {repo}#{issue}",
                        partial(forward, repo, issue, request),
                    )
                )
            if managed:
                wait(work)
                if all(future.exception() is None for future in work):
                    self.finish_reply(delivery, line)

        def reply(self, status: int, delivery: str, line: str) -> None:
            self.begin_reply(status)
            self.finish_reply(delivery, line)

        def begin_reply(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()

        def finish_reply(self, delivery: str, line: str) -> None:
            print(f"{delivery} {line}", flush=True)
            self.wfile.write(f"{line}\n".encode())

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(address, Delivery)
    ui = (
        SettingsUI(settings, forge, port=server.server_port)
        if settings is not None
        else None
    )
    return server
