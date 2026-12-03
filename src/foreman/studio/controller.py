"""Read the queue, route the release smoke, then drain and switch on its verdict."""

import http.client
import json
import subprocess
from contextlib import suppress
from uuid import uuid4

from pydantic import ValidationError

from foreman.github import ForgeError
from foreman.github_http import CommandFailed
from foreman.receiver import signature_for
from foreman.redaction import redact
from foreman.smoke import release_smoke_passed
from foreman.smoke_ownership import studio_smoke_lock
from foreman.studio import TOOLS
from foreman.studio.host import ACTIVE_PORT, CANDIDATE_PORT, Host, Worker, health
from foreman.studio.intake import Intake
from foreman.studio.journal import Deployment, Envelope
from foreman.studio.publish import Publisher, TagConflict

LOCAL_FAILURE = (
    OSError,
    subprocess.SubprocessError,
    http.client.HTTPException,
    ValidationError,
)
HANDOFF_CLOSE_TIMEOUT = 2


class Controller:
    def __init__(self, host: Host, intake: Intake, publisher: Publisher, secret: bytes):
        self.host = host
        self.intake = intake
        self.journal = intake.journal
        self.publisher = publisher
        self.secret = secret
        self.changed = host.changed
        self.worker: Worker | None = None
        self.reported: set[str] = set()

    def serve(self) -> None:
        self.changed.set()
        while self.changed.wait():
            self.changed.clear()
            try:
                self.update()
            except (*LOCAL_FAILURE, ForgeError) as exc:
                print(f"Studio release: {redact(str(exc))}", flush=True)

    def active(self) -> Deployment:
        return next(
            item
            for item in reversed(self.journal.deployments())
            if item.phase == "active"
        )

    def start_active(self, sha: str) -> Worker:
        if self.worker is not None:
            if self.worker.health.sha == sha and self.worker.process.poll() is None:
                return self.worker
            self.worker.stop()
            self.worker = None
        self.host.write_pin(sha)
        self.worker = self.host.start(self.host.pin.read_text().strip(), ACTIVE_PORT)
        return self.worker

    def settle(self, deployment: Deployment) -> None:
        body = json.dumps({"repository": {"full_name": TOOLS}}).encode()
        completion = Envelope(
            f"studio:{uuid4().hex}",
            "status",
            signature_for(body, self.secret),
            body,
            TOOLS,
        )
        self.journal.save(deployment, completion)
        self.intake.replay(ACTIVE_PORT)

    def fail(self, deployment: Deployment, error: str) -> None:
        evidence = f"{deployment.evidence}\n{redact(error)}".strip()
        pending = deployment.model_copy(
            update={"phase": "rolling_back", "evidence": evidence}
        )
        self.journal.save(pending)
        self.rollback(pending)

    def rollback(self, pending: Deployment) -> None:
        try:
            self.start_active(pending.previous)
            restored = health(ACTIVE_PORT)
            if (restored.sha, restored.schema_version) != (
                pending.previous,
                self.active().schema_version,
            ):
                raise OSError(
                    "Restored receiver does not match the previous release receipt."
                )
        except LOCAL_FAILURE as exc:
            with suppress(TimeoutError):
                self.intake.drain()
            recovery = pending.model_copy(
                update={
                    "phase": "failed",
                    "evidence": (
                        f"{pending.evidence}\nRecovery required. Could not restore {pending.previous}: {redact(str(exc))}"
                    ),
                }
            )
            self.publisher.report(recovery)
            raise
        self.settle_failure(pending, f"Active receiver verified at {restored.sha}.")

    def settle_failure(self, deployment: Deployment, detail: str) -> None:
        evidence = f"{deployment.evidence}\n{detail}".strip()
        failed = deployment.model_copy(update={"phase": "failed", "evidence": evidence})
        self.settle(failed)
        self.publisher.report(failed)
        self.reported.add(failed.sha)

    def promote(self, switching: Deployment) -> None:
        self.intake.drain()
        try:
            running = self.start_active(switching.sha)
            if running.health.schema_version != switching.schema_version:
                raise OSError(
                    "The active receiver's schema differs from the smoked receiver."
                )
        except LOCAL_FAILURE as exc:
            self.fail(switching, f"Switch: {exc}")
            return
        try:
            self.publisher.tag(switching)
        except TagConflict as exc:
            self.fail(switching, f"Publish: {exc}")
            return
        except CommandFailed as exc:
            if exc.rejected and self.publisher.ref(switching.tag) is None:
                self.fail(switching, f"Publish: {exc}")
                return
            raise
        # The verified tag and live receiver reopen intake; the #26 mirror follows.
        active = switching.model_copy(update={"phase": "active"})
        self.settle(active)
        self.publisher.report(active)

    def smoke(self, deployment: Deployment) -> Deployment | None:
        self.journal.save(deployment)
        try:
            candidate = self.host.start(deployment.sha, CANDIDATE_PORT)
            self.intake.route_smoke(CANDIDATE_PORT)
            try:
                code, output = self.host.smoke(deployment.sha)
            finally:
                try:
                    try:
                        self.intake.drain(candidate=True)
                    finally:
                        candidate.stop()
                except TimeoutError:
                    with suppress(TimeoutError):
                        self.intake.drain(candidate=True, timeout=HANDOFF_CLOSE_TIMEOUT)
                    raise
                finally:
                    self.intake.route_smoke(None)
        except LOCAL_FAILURE as exc:
            self.fail(deployment, f"Smoke: {exc}")
            return None
        evidence = f"Smoke exit {code}.\n{redact(output)[-4600:]}"
        verdict = deployment.model_copy(
            update={
                "schema_version": candidate.health.schema_version,
                "evidence": evidence,
            }
        )
        if not release_smoke_passed(code, output, deployment.sha):
            self.fail(verdict, "Smoke did not meet T1.")
            return None
        passed = verdict.model_copy(update={"phase": "passed"})
        self.journal.save(passed)
        return passed

    def update(self) -> None:
        active = self.active()
        journal = self.journal.deployments()
        if switching := next(
            (item for item in journal if item.phase == "switching"), None
        ):
            self.promote(switching)
            active = self.active()
        else:
            if pending := next(
                (item for item in journal if item.phase in {"smoking", "rolling_back"}),
                None,
            ):
                if pending.phase == "smoking":
                    self.fail(
                        pending, "Studio restarted before the smoke recorded a verdict."
                    )
                else:
                    self.rollback(pending)
            else:
                if self.worker is None or self.worker.process.poll() is not None:
                    self.intake.drain()
                running = self.start_active(active.sha)
                if running.health.schema_version != active.schema_version:
                    raise OSError(
                        "Active receiver schema does not match its release receipt."
                    )
                self.intake.replay(ACTIVE_PORT)
        for failure in self.journal.deployments():
            if failure.phase == "failed" and failure.sha not in self.reported:
                self.publisher.report(failure)
                self.reported.add(failure.sha)
        observed = self.publisher.batch()
        if observed.queue.entries.totalCount or any(
            item.sha == observed.sha and item.phase in {"active", "failed"}
            for item in self.journal.deployments()
        ):
            return
        self.publisher.preflight()
        self.host.fetch(observed.sha)
        with studio_smoke_lock(wait=True):
            # No new release smoke starts on the evidence that preceded a daily smoke.
            fresh = self.publisher.batch()
            if fresh.queue.entries.totalCount or fresh.sha != observed.sha:
                self.changed.set()
                return
            passed = next(
                (
                    item
                    for item in self.journal.deployments()
                    if item.sha == fresh.sha and item.phase == "passed"
                ),
                None,
            )
            if passed is None:
                passed = self.smoke(
                    Deployment(sha=fresh.sha, previous=active.sha, phase="smoking")
                )
            if passed is None:
                return
            try:
                try:
                    self.intake.drain()
                except TimeoutError as exc:
                    self.settle_failure(passed, f"Switch: {redact(str(exc))}")
                    return
                final = self.publisher.batch()
                if final.queue.entries.totalCount or final.sha != passed.sha:
                    if final.sha != passed.sha and not final.queue.entries.totalCount:
                        self.changed.set()
                    return
                switching = passed.model_copy(
                    update={"phase": "switching", "tag": self.publisher.next_tag()}
                )
                self.journal.save(switching)
            finally:
                if self.intake.held and not any(
                    item.phase == "switching" for item in self.journal.deployments()
                ):
                    self.intake.replay(ACTIVE_PORT)
            self.promote(switching)
            self.changed.set()

    def production(self, sha: str) -> tuple[str, str]:
        active = self.active()
        try:
            running = health(ACTIVE_PORT)
        except LOCAL_FAILURE:
            return "pending", ""
        if running.sha != active.sha or running.schema_version != active.schema_version:
            return "pending", ""
        if self.host.ancestor(sha, active.sha):
            return "deployed", active.sha
        if any(
            item.phase == "failed" and self.host.ancestor(sha, item.sha)
            for item in self.journal.deployments()
        ):
            return "not_deployed", active.sha
        return "pending", active.sha
