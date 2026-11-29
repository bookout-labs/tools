"""Look up the tools deploy before resuming merge confirmation."""

import http.client
from typing import Literal

from pydantic import BaseModel, ValidationError

from foreman.studio import PRODUCTION_PORT
from foreman.workspace import commit_sha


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
        return response.status != 200 or Receipt.model_validate_json(response.read()).status == "pending"
    except (OSError, http.client.HTTPException, ValidationError):
        return True
    finally:
        connection.close()
