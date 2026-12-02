"""GitHub HTTP transport and the retry schedule for its reads and writes."""

from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
import re
from time import sleep
from typing import TypeVar

import httpx

from foreman.redaction import redact

WAITS = (2, 5, 15, 30)
COMMAND_TIMEOUT = 30
Result = TypeVar("Result")

client = httpx.Client(
    base_url="https://api.github.com",
    headers={
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    },
    timeout=COMMAND_TIMEOUT,
    limits=httpx.Limits(keepalive_expiry=60),
    trust_env=False,
)


class ForgeError(RuntimeError):
    """A failed GitHub operation and the status GitHub returned, if any."""

    def __init__(
        self, message: str, status: int | None = None, *, rate_limited: bool = False
    ):
        super().__init__(message)
        self.status, self.rate_limited = status, rate_limited or status == 429

    @property
    def answer(self) -> str:
        if self.status is None:
            return (
                "answered with its rate limit"
                if self.rate_limited
                else "gave no answer"
            )
        return f"answered HTTP {self.status}" + (
            " for its rate limit" if self.rate_limited else ""
        )

    @property
    def unanswered(self) -> bool:
        return not self.rate_limited and (
            (self.status is not None and 500 <= self.status < 600)
            or isinstance(self, NoResponse)
            or (isinstance(self.__cause__, ForgeError) and self.__cause__.unanswered)
        )

    @property
    def rejected(self) -> bool:
        return not self.rate_limited and (
            (self.status is not None and 400 <= self.status < 500)
            or (isinstance(self, CommandFailed) and not self.unanswered)
        )


class CommandFailed(ForgeError):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        *,
        rate_limited: bool = False,
        retry_after: float | None = None,
        detail: str = "",
    ):
        super().__init__(message, status, rate_limited=rate_limited)
        self.retry_after, self.detail = retry_after, detail


class NoResponse(CommandFailed):
    pass


class CommandTimedOut(NoResponse):
    def __init__(self, operation: str):
        super().__init__(f"{operation} timed out.")
        self.operation = operation


def response_detail(response: httpx.Response) -> str:
    text = response.text
    if response.headers.get("Content-Type", "").lower().startswith(
        "text/html"
    ) or re.search(r"<!doctype\s+html\b|<html\b", text, re.I):
        title = re.search(r"<title\b[^>]*>([^<]*)</title\s*>", text, re.I)
        text = (
            f"Unexpected HTML response ({unescape(title[1])})."
            if title
            else "Unexpected HTML response."
        )
    if auth := response.request.headers.get("Authorization"):
        text = text.replace(auth.removeprefix("Bearer "), "[redacted:Credential]")
    return " ".join(redact(text, credentials_only=True).split())[:240]


def response_error(
    response: httpx.Response, operation: str, *, rate_limited: bool = False
) -> CommandFailed:
    status = response.status_code
    headers = response.headers
    detail = response_detail(response)
    limited = rate_limited or (
        status == 403
        and (
            headers.get("X-RateLimit-Remaining") == "0"
            or bool(headers.get("Retry-After"))
            or "rate limit" in detail.lower()
        )
    )
    retry_after = None
    if value := headers.get("Retry-After"):
        try:
            retry_after = (
                float(int(value))
                if value.isdecimal()
                else (
                    parsedate_to_datetime(value) - datetime.now(timezone.utc)
                ).total_seconds()
            )
            retry_after = max(0, retry_after)
        except (ValueError, TypeError, OverflowError):
            pass
    return CommandFailed(
        redact(
            f"{operation} (HTTP {status}). {detail or response.reason_phrase}",
            credentials_only=True,
        ),
        status,
        rate_limited=limited,
        retry_after=retry_after,
        detail=detail,
    )


def request(
    method: str,
    path: str,
    *,
    token: str | None,
    payload: object = None,
    operation: str | None = None,
) -> httpx.Response:
    operation = redact(
        operation or f"{method} /{path.lstrip('/').partition('?')[0]}",
        credentials_only=True,
    )
    try:
        response = client.request(
            method,
            path,
            json=payload,
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )
    except httpx.TimeoutException:
        raise CommandTimedOut(operation) from None
    except httpx.TransportError:
        raise NoResponse(f"{operation}. GitHub gave no response.") from None
    if not response.is_success:
        raise response_error(response, operation)
    return response


def retry_read(read: Callable[[], Result]) -> Result:
    for delay in (*WAITS, None):
        try:
            return read()
        except CommandFailed as exc:
            if delay is None or not exc.unanswered:
                raise
            sleep(exc.retry_after if exc.retry_after is not None else delay)
    raise AssertionError("Expected a final read attempt.")


def observe_write(
    read: Callable[[], Result], *, lagging: Callable[[Result], bool]
) -> Result:
    result = read()
    for delay in WAITS:
        if not lagging(result):
            break
        sleep(delay)
        latest = read()
        # An empty readback cannot erase evidence that a PR already exists.
        if latest is not None or result is None:
            result = latest
    return result


def retry_write(
    write: Callable[[], Result], readback: Callable[[], Result | None] | None
) -> Result:
    for delay in (*WAITS, None):
        try:
            return write()
        except CommandFailed as exc:
            if readback is None or not exc.unanswered:
                raise
            if delay is not None and exc.retry_after is not None:
                sleep(exc.retry_after)
            try:
                result = observe_write(readback, lagging=lambda found: found is None)
            except ForgeError as unread:
                raise unread from exc
            if result is not None:
                return result
            if delay is None:
                raise
            if exc.retry_after is None:
                sleep(delay)
    raise AssertionError("Expected a final write attempt.")
