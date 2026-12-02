from dataclasses import replace
import json
import os
import unittest
from unittest.mock import patch

import httpx

from foreman.otel import AttemptSpan, ExportResult, export_attempt_span


ENDPOINT = "https://collector.example"
SECRET = "ghp_0123456789abcdefghijklmnopqrstuvwxyz"
SPAN = AttemptSpan(
    run_id="run-123",
    repo="bookout-labs/tools",
    issue_number=24,
    step="implement",
    attempt=1,
    model="gpt-6.2-sol-high",
    status="halted",
    start_time_ns=1_764_626_400_123_456_789,
    end_time_ns=1_764_626_400_223_456_789,
    work_tokens=123,
    raw_tokens=456,
    usd_cost=0.125,
    halt_code="budget",
    detail=f"Worker printed {SECRET}",
)


class OtelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.requests: list[httpx.Request] = []
        self.response = httpx.Response(200, json={})
        self.client = self.enterContext(
            httpx.Client(
                transport=httpx.MockTransport(self.receive), follow_redirects=True
            )
        )

    def receive(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    def test_disabled_when_endpoint_is_absent_or_blank(self) -> None:
        self.assertEqual(
            export_attempt_span(SPAN, client=self.client), ExportResult("disabled")
        )
        for endpoint in ("", " \t"):
            with (
                self.subTest(endpoint=endpoint),
                patch.dict(os.environ, {"FOREMAN_OTEL_ENDPOINT": endpoint}),
            ):
                self.assertEqual(
                    export_attempt_span(SPAN, client=self.client),
                    ExportResult("disabled"),
                )
        self.assertEqual(self.requests, [])

    def test_otlp_payload(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        self.assertEqual(
            export_attempt_span(SPAN, client=self.client), ExportResult("sent", 200)
        )
        (request,) = self.requests
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["content-type"], "application/json")
        (resource_spans,) = json.loads(request.content)["resourceSpans"]
        self.assertEqual(
            resource_spans["resource"]["attributes"],
            [
                {"key": "service.name", "value": {"stringValue": "bookout-foreman"}},
            ],
        )
        (scope_spans,) = resource_spans["scopeSpans"]
        self.assertEqual(scope_spans["scope"], {"name": "foreman.otel"})
        (span,) = scope_spans["spans"]
        self.assertEqual(span["name"], "foreman.attempt")
        self.assertEqual(span["kind"], 1)
        self.assertEqual(span["startTimeUnixNano"], "1764626400123456789")
        self.assertEqual(span["endTimeUnixNano"], "1764626400223456789")
        self.assertNotIn(SECRET.encode(), request.content)
        self.assertEqual(
            {item["key"]: item["value"] for item in span["attributes"]},
            {
                "run_id": {"stringValue": "run-123"},
                "repo": {"stringValue": "bookout-labs/tools"},
                "issue_number": {"intValue": "24"},
                "step": {"stringValue": "implement"},
                "attempt": {"intValue": "1"},
                "model": {"stringValue": "gpt-6.2-sol-high"},
                "status": {"stringValue": "halted"},
                "work_tokens": {"intValue": "123"},
                "raw_tokens": {"intValue": "456"},
                "usd_cost": {"doubleValue": 0.125},
                "halt_code": {"stringValue": "budget"},
                "detail": {"stringValue": "Worker printed [redacted:GitHub Token]"},
            },
        )

    def test_trace_ids_group_attempts_by_run_and_span_ids_distinguish_steps_and_retries(
        self,
    ) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        for span in (
            SPAN,
            replace(SPAN, attempt=2),
            replace(SPAN, step="verify"),
            replace(SPAN, run_id="run-456"),
            replace(
                SPAN, detail=None, halt_code=None, end_time_ns=SPAN.end_time_ns + 1
            ),
        ):
            self.assertEqual(
                export_attempt_span(span, client=self.client).status, "sent"
            )
        spans = [
            json.loads(req.content)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            for req in self.requests
        ]
        first, retry, next_step, other_run, repeated = spans
        for span in spans:
            self.assertRegex(span["traceId"], r"^[0-9a-f]{32}$")
            self.assertRegex(span["spanId"], r"^[0-9a-f]{16}$")
            self.assertNotEqual(int(span["traceId"], 16), 0)
            self.assertNotEqual(int(span["spanId"], 16), 0)
        self.assertEqual(
            {span["traceId"] for span in (first, retry, next_step, repeated)},
            {first["traceId"]},
        )
        self.assertNotEqual(other_run["traceId"], first["traceId"])
        self.assertEqual(
            len({span["spanId"] for span in (first, retry, next_step, other_run)}), 4
        )
        self.assertEqual(repeated["spanId"], first["spanId"])
        self.assertTrue(
            {"detail", "halt_code"}.isdisjoint(
                item["key"] for item in repeated["attributes"]
            )
        )

    def test_endpoint_normalization(self) -> None:
        for endpoint, suffix in (
            (ENDPOINT, "/v1/traces"),
            (f" {ENDPOINT}/ ", "/v1/traces"),
            (f"{ENDPOINT}/v1/traces", "/v1/traces"),
            (f"{ENDPOINT}/prefix/v1/traces/", "/prefix/v1/traces"),
            (
                f"{ENDPOINT}/prefix%2Fproxy?tenant=foreman",
                "/prefix%2Fproxy/v1/traces?tenant=foreman",
            ),
        ):
            with (
                self.subTest(endpoint=endpoint),
                patch.dict(os.environ, {"FOREMAN_OTEL_ENDPOINT": endpoint}),
            ):
                self.assertEqual(
                    export_attempt_span(SPAN, client=self.client).status, "sent"
                )
                self.assertEqual(str(self.requests[-1].url), f"{ENDPOINT}{suffix}")

    def test_custom_headers_and_redaction_of_other_string_fields(self) -> None:
        os.environ.update(
            {
                "FOREMAN_OTEL_ENDPOINT": ENDPOINT,
                "FOREMAN_OTEL_SERVICE_NAME": f"custom-service {SECRET}",
                "FOREMAN_OTEL_HEADERS": "Authorization=Bearer collector-token, X-Proxy-Key=key=with-padding, Content-Type=text/plain",
            }
        )
        span = replace(
            SPAN,
            run_id=SECRET,
            repo=SECRET,
            step=SECRET,
            model=SECRET,
            status=SECRET,
            halt_code=SECRET,
        )
        self.assertEqual(export_attempt_span(span, client=self.client).status, "sent")
        (request,) = self.requests
        self.assertEqual(request.headers["authorization"], "Bearer collector-token")
        self.assertEqual(request.headers["x-proxy-key"], "key=with-padding")
        self.assertEqual(request.headers["content-type"], "application/json")
        self.assertNotIn(SECRET.encode(), request.content)
        (resource_spans,) = json.loads(request.content)["resourceSpans"]
        self.assertEqual(
            resource_spans["resource"]["attributes"],
            [
                {
                    "key": "service.name",
                    "value": {"stringValue": "custom-service [redacted:GitHub Token]"},
                },
            ],
        )

    def test_http_errors_report_status_without_exposing_response_body(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        for code in (302, 401, 415, 503):
            with self.subTest(code=code):
                self.response = httpx.Response(
                    code, text=SECRET, headers={"location": "https://redirect.example"}
                )
                result = export_attempt_span(SPAN, client=self.client)
                self.assertEqual((result.status, result.status_code), ("failed", code))
                self.assertNotIn(SECRET, result.detail or "")
        self.assertEqual(len(self.requests), 4)

    def test_invalid_otlp_responses_fail(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        for response, detail in (
            (httpx.Response(204), "HTTP 204"),
            (httpx.Response(200, html="<html>Collector UI</html>"), "application/json"),
            (httpx.Response(200, json=[]), "JSON object"),
            (
                httpx.Response(200, headers={"content-type": "application/json"}),
                "invalid JSON",
            ),
        ):
            with self.subTest(detail=detail):
                self.response = response
                result = export_attempt_span(SPAN, client=self.client)
                self.assertEqual(
                    (result.status, result.status_code),
                    ("failed", response.status_code),
                )
                self.assertIn(detail, result.detail or "")

    def test_json_response_allows_media_type_case_and_parameters(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        self.response = httpx.Response(
            200, json={}, headers={"content-type": "Application/JSON; charset=utf-8"}
        )
        self.assertEqual(
            export_attempt_span(SPAN, client=self.client), ExportResult("sent", 200)
        )

    def test_timeout_does_not_escape_and_request_uses_a_timeout(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT

        def slow_receiver(request: httpx.Request) -> httpx.Response:
            self.assertEqual(
                request.extensions["timeout"],
                dict.fromkeys(("connect", "read", "write", "pool"), 5.0),
            )
            raise httpx.ReadTimeout(f"timed out with {SECRET}", request=request)

        with httpx.Client(transport=httpx.MockTransport(slow_receiver)) as client:
            result = export_attempt_span(SPAN, client=client)
        self.assertEqual((result.status, result.status_code), ("failed", None))
        self.assertIn("timed out", result.detail or "")
        self.assertNotIn(SECRET, result.detail or "")

    def test_rejected_span_is_failed_even_when_receiver_returns_200(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        self.response = httpx.Response(
            200, json={"partialSuccess": {"rejectedSpans": "1", "errorMessage": SECRET}}
        )
        result = export_attempt_span(SPAN, client=self.client)
        self.assertEqual((result.status, result.status_code), ("failed", 200))
        self.assertNotIn(SECRET, result.detail or "")

    def test_invalid_config_fails_before_a_request(self) -> None:
        for config in (
            {"FOREMAN_OTEL_ENDPOINT": "collector.example"},
            {
                "FOREMAN_OTEL_ENDPOINT": ENDPOINT,
                "FOREMAN_OTEL_HEADERS": "missing-equals",
            },
        ):
            with self.subTest(config=config), patch.dict(os.environ, config):
                result = export_attempt_span(SPAN, client=self.client)
                self.assertEqual((result.status, result.status_code), ("failed", None))
        self.assertEqual(self.requests, [])

    def test_default_client_reports_tls_configuration_failure(self) -> None:
        os.environ["FOREMAN_OTEL_ENDPOINT"] = ENDPOINT
        os.environ["SSL_CERT_FILE"] = os.path.join(
            os.path.dirname(__file__), "missing-test-ca.pem"
        )
        result = export_attempt_span(SPAN)
        self.assertEqual((result.status, result.status_code), ("failed", None))
        self.assertIn("FileNotFoundError", result.detail or "")
