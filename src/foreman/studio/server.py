"""The stable Studio service owns the signed public inbox and production receipt."""

import argparse
import fcntl
import json
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from typing_extensions import override

from foreman._raw import is_dict
from foreman.receiver import (
    MAX_BODY,
    PORT,
    TIMEOUT,
    Refused,
    verified_payload,
    webhook_secret,
)
from foreman.studio import PRODUCTION_PORT, TOOLS
from foreman.studio.controller import Controller
from foreman.studio.host import LOCAL, Host
from foreman.studio.intake import Intake
from foreman.studio.journal import Deployment, Envelope, Journal
from foreman.studio.publish import TAG, Publisher
from foreman.workspace import commit_sha


def wakes_release(event: str, repo: str, payload: object) -> bool:
    if repo != TOOLS or not is_dict(payload):
        return False
    if event == "push":
        return payload.get("ref") == "refs/heads/main"
    if (
        event == "pull_request"
        and is_dict(pr := payload.get("pull_request"))
        and is_dict(base := pr.get("base"))
    ):
        return base.get("ref") == "main" and (
            payload.get("action") == "dequeued"
            or payload.get("action") == "closed"
            and pr.get("merged") is True
        )
    return False


def listener(
    controller: Controller, port: int = PORT, *, production: bool = False
) -> ThreadingHTTPServer:
    class Delivery(BaseHTTPRequestHandler):
        timeout = TIMEOUT

        def do_POST(self) -> None:
            if production:
                return self.send_error(404)
            delivery = self.headers.get("X-GitHub-Delivery")
            length = self.headers.get("Content-Length", "")
            if not length.isdecimal() or len(length) > 10:
                return self.send_error(411)
            if int(length) > MAX_BODY:
                return self.send_error(413)
            if not delivery or len(delivery) > 128 or delivery.startswith("studio:"):
                return self.send_error(400)
            event, signature = (
                self.headers.get("X-GitHub-Event"),
                self.headers.get("X-Hub-Signature-256"),
            )
            try:
                body = self.rfile.read(int(length))
                if len(body) != int(length):
                    return self.send_error(400)
                payload = verified_payload(event, signature, body, controller.secret)
            except TimeoutError:
                return self.send_error(408)
            except Refused as exc:
                return self.send_error(exc.status, str(exc))
            assert event is not None and signature is not None
            repository = payload.get("repository") if is_dict(payload) else None
            name = repository.get("full_name") if is_dict(repository) else None
            repo = name.lower() if isinstance(name, str) else ""
            try:
                stored = controller.intake.accept(
                    Envelope(delivery, event, signature, body, repo)
                )
            except sqlite3.Error:
                return self.send_error(503, "The delivery could not be stored.")
            if stored and wakes_release(event, repo, payload):
                controller.changed.set()
            self.send_response(202)
            self.end_headers()

        def do_GET(self) -> None:
            sha = self.path.removeprefix("/production/")
            if (
                not production
                or not self.path.startswith("/production/")
                or not commit_sha(sha)
            ):
                return self.send_error(404)
            status, active = controller.production(sha)
            body = json.dumps({"status": status, "sha": active}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

    return ThreadingHTTPServer((LOCAL, port), Delivery)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument(
        "--source", type=Path, required=True, help="Dedicated tools Git clone"
    )
    parser.add_argument(
        "--initial-sha",
        required=True,
        help="The initial smoke-verified receiver commit",
    )
    parser.add_argument(
        "--initial-tag", required=True, help="The initial verified delivery-N tag"
    )
    parser.add_argument("--initial-schema", type=int, required=True)
    parser.add_argument(
        "--settings-ui",
        action="store_true",
        help="Enable host settings and the private active receiver page",
    )
    parser.add_argument(
        "--retry-sha", help="Record an explicit retry of a failed release and exit"
    )
    args = parser.parse_args()
    if (
        not commit_sha(args.initial_sha)
        or args.initial_schema < 1
        or not TAG.fullmatch(f"refs/tags/{args.initial_tag}")
    ):
        parser.error(
            "Supply an initial delivery-N tag, its full commit SHA and its schema version."
        )
    state = args.state.resolve()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    host = Host(state, args.source.resolve(), settings_ui=args.settings_ui)
    with (state / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = Journal(state / "release.sqlite3")
        if args.retry_sha is not None:
            if not commit_sha(args.retry_sha) or not journal.retry(args.retry_sha):
                parser.error("Supply the full SHA of a failed release in the journal.")
            return 0
        if not journal.deployments():
            host.verify_initial(args.initial_tag, args.initial_sha)
            journal.save(
                Deployment(
                    sha=args.initial_sha,
                    tag=args.initial_tag,
                    schema_version=args.initial_schema,
                    previous=args.initial_sha,
                    phase="active",
                    evidence="Operator-verified initial release.",
                )
            )
        controller = Controller(host, Intake(journal), Publisher(), webhook_secret())
        with (
            listener(controller) as server,
            listener(controller, PRODUCTION_PORT, production=True) as receipts,
        ):
            Thread(target=controller.intake.dispatch, daemon=True).start()
            Thread(target=controller.serve, daemon=True).start()
            Thread(target=receipts.serve_forever, daemon=True).start()
            server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
