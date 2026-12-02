"""Look up the tools deploy before resuming merge confirmation."""

import http.client
from typing import Literal, TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from foreman.contract import CONTRACT_PATH, parse_contract
from foreman.studio import PRODUCTION_COMMAND, PRODUCTION_PORT, TOOLS
from foreman.workspace import Workspace, commit_sha

if TYPE_CHECKING:
    from foreman.state import RunState


class Receipt(BaseModel):
    status: Literal["deployed", "pending", "not_deployed"]
    sha: str


def pending(sha: str) -> bool:
    if not commit_sha(sha):
        return True
    connection = http.client.HTTPConnection("127.0.0.1", PRODUCTION_PORT, timeout=5)
    try:
        connection.request("GET", f"/production/{sha}")
        response = connection.getresponse()
        return (
            response.status != 200
            or Receipt.model_validate_json(response.read()).status == "pending"
        )
    except (OSError, http.client.HTTPException, ValidationError):
        return True
    finally:
        connection.close()


def pending_release(target: "RunState", workspace: Workspace, sha: str) -> bool:
    if target.repo.casefold() != TOOLS:
        return False
    text = workspace.tracked_file(target.base_sha, CONTRACT_PATH)
    return (
        text is not None
        and parse_contract(text).production_check.command == PRODUCTION_COMMAND
        and pending(sha)
    )
