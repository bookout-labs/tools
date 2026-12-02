"""Export Foreman attempt spans to an OTLP/HTTP JSON receiver.

Set FOREMAN_OTEL_ENDPOINT to enable export. For Phoenix, point it at an
OpenTelemetry Collector that forwards traces to Phoenix as binary Protobuf.
FOREMAN_OTEL_SERVICE_NAME overrides the resource service name, and
FOREMAN_OTEL_HEADERS accepts comma-separated name=value pairs.
"""

from dataclasses import dataclass
import os
from typing import Literal
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx

from foreman._raw import is_dict
from foreman.redaction import redact


@dataclass(frozen=True)
class AttemptSpan:
    run_id: str
    repo: str
    issue_number: int
    step: str
    attempt: int
    model: str
    status: str
    start_time_ns: int
    end_time_ns: int
    work_tokens: int
    raw_tokens: int
    usd_cost: float
    halt_code: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ExportResult:
    status: Literal["sent", "disabled", "failed"]
    status_code: int | None = None
    detail: str | None = None


def _traces_url(endpoint: str) -> str:
    url = urlsplit(endpoint)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("Expected an absolute HTTP or HTTPS endpoint")
    path = url.path.rstrip("/")
    if not path.endswith("/v1/traces"):
        path += "/v1/traces"
    return url._replace(path=path, fragment="").geturl()


def _headers(value: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    if value.strip():
        for entry in value.split(","):
            name, separator, header_value = entry.partition("=")
            name = name.strip().lower()
            if not separator or not name:
                raise ValueError("Expected comma-separated name=value headers")
            headers[name] = header_value.strip()
    headers["content-type"] = "application/json"
    return headers


def _attribute(key: str, value: str | int | float) -> dict[str, object]:
    if isinstance(value, str):
        return {"key": key, "value": {"stringValue": redact(value)}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"doubleValue": value}}


def _payload(span: AttemptSpan, service_name: str) -> dict[str, object]:
    values = {
        "run_id": span.run_id,
        "repo": span.repo,
        "issue_number": span.issue_number,
        "step": span.step,
        "attempt": span.attempt,
        "model": span.model,
        "status": span.status,
        "work_tokens": span.work_tokens,
        "raw_tokens": span.raw_tokens,
        "usd_cost": float(span.usd_cost),
        "halt_code": span.halt_code,
        "detail": span.detail,
    }
    trace_id = uuid5(NAMESPACE_URL, span.run_id)
    span_id = uuid5(trace_id, f"{span.step}:{span.attempt}")
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [_attribute("service.name", service_name)]},
                "scopeSpans": [
                    {
                        "scope": {"name": "foreman.otel"},
                        "spans": [
                            {
                                "traceId": trace_id.hex,
                                "spanId": span_id.hex[-16:],
                                "name": "foreman.attempt",
                                "kind": 1,
                                "startTimeUnixNano": str(span.start_time_ns),
                                "endTimeUnixNano": str(span.end_time_ns),
                                "attributes": [
                                    _attribute(key, value)
                                    for key, value in values.items()
                                    if value is not None
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _send(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
) -> ExportResult:
    response = client.post(
        url, headers=headers, json=payload, timeout=5.0, follow_redirects=False
    )
    code = response.status_code
    if code != 200:
        return ExportResult("failed", code, f"OTLP endpoint returned HTTP {code}")
    media_type = (
        response.headers.get("content-type", "").partition(";")[0].strip().lower()
    )
    if media_type != "application/json":
        return ExportResult(
            "failed",
            code,
            "OTLP receiver response Content-Type must be application/json",
        )
    try:
        body: object = response.json()
    except ValueError:
        return ExportResult("failed", code, "OTLP receiver returned invalid JSON")
    if not is_dict(body):
        return ExportResult(
            "failed", code, "OTLP receiver response must be a JSON object"
        )
    partial = body.get("partialSuccess")
    if is_dict(partial) and partial.get("rejectedSpans") not in (None, 0, "0"):
        return ExportResult("failed", code, "OTLP receiver rejected the span")
    return ExportResult("sent", code)


def export_attempt_span(
    span: AttemptSpan, *, client: httpx.Client | None = None
) -> ExportResult:
    """Send one span if FOREMAN_OTEL_ENDPOINT is set. The caller owns any supplied client."""
    endpoint = os.environ.get("FOREMAN_OTEL_ENDPOINT", "").strip()
    if not endpoint:
        return ExportResult("disabled")

    try:
        url = _traces_url(endpoint)
        headers = _headers(os.environ.get("FOREMAN_OTEL_HEADERS", ""))
        service_name = (
            os.environ.get("FOREMAN_OTEL_SERVICE_NAME", "").strip() or "bookout-foreman"
        )
        payload = _payload(span, service_name)
        if client is not None:
            return _send(client, url, headers, payload)
        with httpx.Client() as owned_client:
            return _send(owned_client, url, headers, payload)
    except httpx.TimeoutException:
        return ExportResult("failed", detail="OTLP export timed out")
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ImportError,
        ValueError,
    ) as error:
        return ExportResult(
            "failed", detail=f"OTLP export failed ({type(error).__name__})"
        )
