"""Dispatch stored deliveries in order and track each admitted response through completion."""

import http.client
from threading import Condition, Thread

from foreman.smoke import SMOKE_TARGETS
from foreman.studio.host import handoff
from foreman.studio.journal import Envelope, Journal

SMOKE_DRAIN_TIMEOUT = 60
SWITCH_DRAIN_TIMEOUT = 1800


class Intake:
    def __init__(self, journal: Journal):
        self.journal = journal
        self.changed = Condition()
        self.active: int | None = None
        self.candidate: int | None = None
        self.draining_candidate = False
        self.held = True
        self.in_flight: dict[str, int] = {}
        self.interrupted: set[str] = set()

    def accept(self, envelope: Envelope) -> bool:
        with self.changed:
            inserted = self.journal.accept(envelope)
            self.interrupted.clear()
            self.changed.notify_all()
            return inserted

    def route(self, envelope: Envelope) -> int | None:
        if self.held:
            return None
        if envelope.repo in SMOKE_TARGETS and self.candidate is not None:
            return None if self.draining_candidate else self.candidate
        return self.active

    def drain(self, *, candidate: bool = False, timeout: float | None = None) -> None:
        with self.changed:
            if candidate:
                port = self.candidate
                self.draining_candidate = True
                if not self.changed.wait_for(
                    lambda: port not in self.in_flight.values(),
                    SMOKE_DRAIN_TIMEOUT if timeout is None else timeout,
                ):
                    raise TimeoutError("Candidate receiver drain timed out.")
            else:
                self.held = True
                self.changed.notify_all()
                if not self.changed.wait_for(
                    lambda: not self.in_flight,
                    SWITCH_DRAIN_TIMEOUT if timeout is None else timeout,
                ):
                    raise TimeoutError("Active receiver drain timed out.")

    def route_smoke(self, port: int | None) -> None:
        with self.changed:
            self.candidate = port
            self.draining_candidate = False
            self.changed.notify_all()

    def replay(self, port: int) -> None:
        with self.changed:
            self.active = port
            self.held = False
            self.interrupted.clear()
            self.changed.notify_all()

    def dispatch(self) -> None:
        while True:
            with self.changed:
                admitted = self.changed.wait_for(self.next_delivery)
                assert admitted is not None
                envelope, port = admitted
                self.in_flight[envelope.id] = port
            try:
                connection, response = handoff(port, envelope)
            except (OSError, http.client.HTTPException) as exc:
                print(f"{envelope.id} handoff interrupted: {exc}", flush=True)
                self.done(envelope, settled=False)
                continue
            Thread(
                target=self.complete, args=(envelope, connection, response), daemon=True
            ).start()

    def next_delivery(self) -> tuple[Envelope, int] | None:
        if self.held:
            return None
        for envelope in self.journal.waiting():
            if (
                envelope.id not in self.in_flight
                and envelope.id not in self.interrupted
            ):
                if (port := self.route(envelope)) is not None:
                    return envelope, port
        return None

    def complete(
        self,
        envelope: Envelope,
        conn: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
    ) -> None:
        try:
            with response:
                settled = response.read().endswith(b"\n") and (
                    response.status == 200 or 400 <= response.status < 500
                )
        except (OSError, http.client.HTTPException):
            settled = False
        finally:
            conn.close()
        self.done(envelope, settled=settled)

    def done(self, envelope: Envelope, *, settled: bool) -> None:
        with self.changed:
            if settled:
                self.journal.settle(envelope.id)
            else:
                self.interrupted.add(envelope.id)
            self.in_flight.pop(envelope.id)
            self.changed.notify_all()
