"""The durable webhook inbox and deployment journal."""

import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel


@dataclass(frozen=True)
class Envelope:
    id: str
    event: str
    signature: str
    body: bytes
    repo: str


class Deployment(BaseModel):
    sha: str
    previous: str
    phase: Literal[
        "smoking", "passed", "switching", "rolling_back", "failed", "retry", "active"
    ]
    schema_version: int = 0
    evidence: str = ""
    tag: str = ""


class Journal:
    def __init__(self, path: Path):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inbox (
                    arrival INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, event TEXT NOT NULL,
                    signature TEXT NOT NULL, body BLOB NOT NULL, repo TEXT NOT NULL, settled TEXT
                );
                CREATE TABLE IF NOT EXISTS deployments (sha TEXT PRIMARY KEY, record TEXT NOT NULL);
            """)

    @contextmanager
    def connect(self) -> Generator[sqlite3.Connection, None, None]:
        with closing(sqlite3.connect(self.path, timeout=30.0)) as db, db:
            db.execute("PRAGMA busy_timeout = 30000")
            db.execute("PRAGMA synchronous = NORMAL")
            yield db

    @staticmethod
    def insert(db: sqlite3.Connection, envelope: Envelope) -> bool:
        return (
            db.execute(
                "INSERT OR IGNORE INTO inbox (id, event, signature, body, repo) VALUES (?, ?, ?, ?, ?)",
                (
                    envelope.id,
                    envelope.event,
                    envelope.signature,
                    envelope.body,
                    envelope.repo,
                ),
            ).rowcount
            == 1
        )

    def accept(self, envelope: Envelope) -> bool:
        with self.connect() as db:
            db.execute("DELETE FROM inbox WHERE settled < datetime('now','-3 days')")
            return self.insert(db, envelope)

    def waiting(self) -> list[Envelope]:
        with self.connect() as db:
            return [
                Envelope(*row)
                for row in db.execute(
                    "SELECT id, event, signature, body, repo FROM inbox WHERE settled IS NULL ORDER BY arrival"
                )
            ]

    def settle(self, delivery: str) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE inbox SET settled = datetime('now'), body = x'' WHERE id = ?",
                (delivery,),
            )

    def deployments(self) -> list[Deployment]:
        with self.connect() as db:
            return [
                Deployment.model_validate_json(record)
                for (record,) in db.execute(
                    "SELECT record FROM deployments ORDER BY rowid"
                )
            ]

    def save(self, deployment: Deployment, completion: Envelope | None = None) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO deployments VALUES (?, ?) ON CONFLICT (sha) DO UPDATE SET record = excluded.record",
                (deployment.sha, deployment.model_dump_json()),
            )
            if completion is not None:
                self.insert(db, completion)

    def retry(self, sha: str) -> bool:
        failed = next(
            (
                item
                for item in self.deployments()
                if item.sha == sha and item.phase == "failed"
            ),
            None,
        )
        if failed is None:
            return False
        self.save(failed.model_copy(update={"phase": "retry"}))
        return True
