"""The Studio release publisher, scoped to the tools repository and App installation."""

from datetime import UTC, datetime
import re
from typing import Literal

from httpx import Response
from pydantic import BaseModel, Field, NonNegativeInt, RootModel
from typing_extensions import override

from foreman.credentials import CredentialFailure, credentials
from foreman.github import BOT_LOGIN, ForgeError, LiveForge
from foreman.github_http import CommandFailed, observe_write, retry_write
from foreman.studio import TOOLS
from foreman.studio.journal import Deployment
from foreman.workspace import commit_sha

TAG = re.compile(r"refs/tags/delivery-(\d+)")


class Object(BaseModel):
    sha: str
    type: Literal["tag", "commit"]


class Reference(BaseModel):
    ref: str
    object: Object


class Annotation(BaseModel):
    tag: str
    message: str
    object: Object
    sha: str


class Entries(BaseModel):
    totalCount: NonNegativeInt


class Queue(BaseModel):
    entries: Entries


class Target(BaseModel):
    oid: str


class RefTarget(BaseModel):
    target: Target


class Batch(BaseModel):
    main: RefTarget
    queue: Queue = Field(alias="mergeQueue")

    @property
    def sha(self) -> str:
        sha = self.main.target.oid
        if not commit_sha(sha):
            raise ForgeError("GitHub did not return a full commit SHA for tools main.")
        return sha


class TagConflict(ForgeError):
    pass


def annotation(deployment: Deployment) -> str:
    return (
        f"{deployment.tag}\n\nCommit: {deployment.sha}\nSCHEMA_VERSION: {deployment.schema_version}\n"
        f"\nRelease smoke:\n{deployment.evidence.rstrip()}\n"
    )


class Publisher(LiveForge):
    @override
    def _send(
        self,
        repo: str,
        method: str,
        path: str,
        *,
        payload: object = None,
        operation: str | None = None,
        retry: bool = True,
    ) -> Response:
        if repo != TOOLS or not credentials.configured:
            raise ForgeError("Studio publishing requires the tools App installation.")
        return super()._send(
            repo, method, path, payload=payload, operation=operation, retry=retry
        )

    def preflight(self) -> None:
        try:
            installation = credentials.subscription(TOOLS)
        except CredentialFailure as exc:
            raise self._credential_error(exc) from None
        if installation is None or any(
            installation.permissions.get(permission) != "write"
            for permission in ("contents", "issues")
        ):
            raise ForgeError(
                "The Studio App requires contents and issues write access on tools."
            )

    def batch(self) -> Batch:
        query = """query StudioBatch {
          repository(owner: "bookout-labs", name: "tools") {
            main: ref(qualifiedName: "refs/heads/main") { target { oid } }
            mergeQueue(branch: "main") { entries(first: 1) { totalCount } }
          }
        }"""
        return self._graphql(TOOLS, Batch, query, {}, "repository")

    def next_tag(self) -> str:
        refs = self._rest(
            TOOLS,
            RootModel[list[Reference]],
            f"repos/{TOOLS}/git/matching-refs/tags/delivery-",
        )
        largest = max(
            (int(match[1]) for ref in refs.root if (match := TAG.fullmatch(ref.ref))),
            default=0,
        )
        return f"delivery-{largest + 1}"

    def ref(self, name: str) -> Reference | None:
        try:
            return self._rest(TOOLS, Reference, f"repos/{TOOLS}/git/ref/tags/{name}")
        except CommandFailed as exc:
            if exc.status != 404:
                raise
            return None

    def tag(self, deployment: Deployment) -> None:
        name, message = deployment.tag, annotation(deployment)
        path = f"repos/{TOOLS}/git"

        def read() -> bool | None:
            ref = self.ref(name)
            if ref is None:
                return None
            if ref.object.type == "tag":
                found = self._rest(TOOLS, Annotation, f"{path}/tags/{ref.object.sha}")
                if (found.tag, found.message, found.object.type, found.object.sha) == (
                    name,
                    message,
                    "commit",
                    deployment.sha,
                ):
                    return True
            raise TagConflict(
                f"Existing tag {name} differs from the journal; it was preserved."
            )

        if read():
            return
        created = self._create_annotation(deployment, message)
        payload = {"ref": f"refs/tags/{name}", "sha": created.sha}

        def publish() -> bool:
            try:
                self._rest(
                    TOOLS, Reference, f"{path}/refs", method="POST", payload=payload
                )
            except CommandFailed as exc:
                if exc.status == 422 and read():
                    return True
                raise
            return True

        retry_write(publish, read)
        if not observe_write(read, lagging=lambda found: found is None):
            raise ForgeError(f"GitHub did not confirm {name} after publishing it.")

    def _create_annotation(self, deployment: Deployment, message: str) -> Annotation:
        payload = {
            "tag": deployment.tag,
            "message": message,
            "object": deployment.sha,
            "type": "commit",
            "tagger": {
                "name": BOT_LOGIN,
                "email": "359513816+bookout-labs-foreman[bot]@users.noreply.github.com",
                "date": datetime.now(UTC).isoformat(),
            },
        }
        return self._rest(
            TOOLS, Annotation, f"repos/{TOOLS}/git/tags", method="POST", payload=payload
        )

    def report(self, deployment: Deployment) -> None:
        if deployment.phase == "failed":
            self.upsert_comment(
                TOOLS,
                516,
                f"Studio release failed for `{deployment.sha}`.",
                [deployment.evidence],
                marker=f"<!-- studio release failure {deployment.sha} -->",
            )
        else:
            self.upsert_comment(
                TOOLS,
                26,
                f"Studio released `{deployment.tag}`.",
                [
                    f"Commit: `{deployment.sha}`.",
                    f"SCHEMA_VERSION: `{deployment.schema_version}`.",
                ],
                marker=f"<!-- studio release {deployment.tag} -->",
            )
