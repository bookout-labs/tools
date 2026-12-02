import tests

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import socketserver
import struct
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from foreman.github import BOT_LOGIN, LiveForge
from foreman.github_http import CommandFailed, CommandTimedOut
from foreman.state import RunState
from foreman.steps.research import post


REPO = "Example/Engine"


@contextmanager
def transport(server, scheme="http"):
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with (
            httpx.Client(
                base_url=f"{scheme}://127.0.0.1:{server.server_address[1]}",
                timeout=0.15,
                trust_env=False,
            ) as client,
            patch("foreman.github_http.client", client),
            patch("foreman.github.credentials.token", return_value="app-test-token"),
            patch("foreman.github_http.sleep") as clock,
        ):
            yield clock
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, body, **headers):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.requests.append((self.command, self.path, self.client_address[1]))
        self.reply(*self.server.failure[:2], **self.server.failure[2])


class SocketHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.server.requests.append(self.client_address)
        if self.server.reset:
            self.request.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
            return
        self.server.release.wait(5)


class GitHubHttpTest(unittest.TestCase):
    def halt(self):
        return post(
            {"run": RunState(repo=REPO, issue=8)}, SimpleNamespace(forge=LiveForge())
        )

    def test_http_failures_keep_status_and_short_details_then_halt(self):
        for status, body, headers, waits, detail in (
            (
                504,
                b"<!DOCTYPE html><html><title>Gateway timeout</title><body>omit this</body></html>",
                {"Content-Type": "text/html"},
                [2, 5, 15, 30],
                "Gateway timeout",
            ),
            (
                502,
                b'{"message":"upstream failed with app-test-token"}',
                {"Content-Type": "application/json"},
                [2, 5, 15, 30],
                "upstream failed",
            ),
            (
                503,
                b'{"message":"unavailable"}',
                {"Retry-After": "7"},
                [7, 7, 7, 7],
                "unavailable",
            ),
            (
                403,
                b'{"message":"secondary rate limit"}',
                {"Retry-After": "7"},
                [],
                "rate limit",
            ),
        ):
            with self.subTest(status=status):
                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                server.requests, server.failure = [], (status, body, headers)
                with transport(server) as clock:
                    result = self.halt()
                self.assertEqual(result["halt"], "git_failed")
                self.assertIn(f"HTTP {status}", result["halt_detail"])
                self.assertIn(
                    f"GET /repos/{REPO}/issues/8/comments", result["halt_detail"]
                )
                self.assertIn(detail, result["halt_detail"])
                self.assertNotIn("omit this", result["halt_detail"])
                self.assertNotIn("app-test-token", result["halt_detail"])
                self.assertEqual([call.args[0] for call in clock.call_args_list], waits)
                self.assertEqual(len(server.requests), len(waits) + 1)
                self.assertEqual(len({port for _, _, port in server.requests}), 1)

    def test_reset_connection_and_slow_tls_handshake_then_halt(self):
        for reset in (True, False):
            with self.subTest(reset=reset):
                server = socketserver.ThreadingTCPServer(
                    ("127.0.0.1", 0), SocketHandler
                )
                server.daemon_threads = True
                server.requests, server.reset, server.release = [], reset, Event()
                with transport(server, scheme="http" if reset else "https") as clock:
                    try:
                        result = self.halt()
                    finally:
                        server.release.set()
                self.assertEqual(result["halt"], "git_failed")
                self.assertIn(
                    f"GET /repos/{REPO}/issues/8/comments", result["halt_detail"]
                )
                self.assertIn(
                    "no response" if reset else "timed out", result["halt_detail"]
                )
                self.assertEqual(
                    [call.args[0] for call in clock.call_args_list], [2, 5, 15, 30]
                )
                self.assertEqual(len(server.requests), 5)

    def test_comment_write_uses_readback_before_repeating_or_adopts_the_comment(self):
        class Comments(Handler):
            def do_GET(self):
                self.server.requests.append("read")
                if self.server.readback_status != 200:
                    return self.reply(
                        self.server.readback_status, b'{"message":"Forbidden"}'
                    )
                if self.server.stale_first and self.server.requests.count("read") == 1:
                    return self.reply(200, b"[]")
                self.reply(200, json.dumps(self.server.comments).encode())

            def do_POST(self):
                self.server.requests.append("write")
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))[
                    "body"
                ]
                first = "read" not in self.server.requests
                if self.server.land_first or not first:
                    self.server.comments.append(
                        {"id": 7, "body": body, "user": {"login": BOT_LOGIN}}
                    )
                if first:
                    return self.reply(504, b"gateway", **{"Retry-After": "6"})
                self.reply(201, b'{"id":7}')

        for land_first, stale_first, status, requests, waits in (
            (True, False, 200, ["write", "read"], [6]),
            (True, True, 200, ["write", "read", "read"], [6, 2]),
            (False, False, 200, ["write", *["read"] * 5, "write"], [6, 2, 5, 15, 30]),
            (False, False, 403, ["write", "read"], [6]),
        ):
            with self.subTest(
                land_first=land_first, stale_first=stale_first, status=status
            ):
                server = ThreadingHTTPServer(("127.0.0.1", 0), Comments)
                server.requests, server.comments = [], []
                server.land_first, server.readback_status = land_first, status
                server.stale_first = stale_first
                with transport(server) as clock:
                    if status == 200:
                        comment = LiveForge().comment_issue(
                            REPO, 8, "Result.", marker="<!-- result -->"
                        )
                        self.assertEqual(comment, 7)
                    else:
                        with self.assertRaises(CommandFailed) as failure:
                            LiveForge().comment_issue(
                                REPO, 8, "Result.", marker="<!-- result -->"
                            )
                        self.assertEqual(failure.exception.status, 403)
                        self.assertEqual(failure.exception.__cause__.status, 504)
                self.assertEqual([call.args[0] for call in clock.call_args_list], waits)
                self.assertEqual(server.requests, requests)
                self.assertEqual(len(server.comments), int(status == 200))

    def test_research_post_with_persistent_504_uses_one_read_schedule(self):
        class UnavailableAfterPost(Handler):
            def do_GET(self):
                if not self.server.requests:
                    self.server.requests.append("GET")
                    return self.reply(200, b"[]")
                self.server.requests.append("GET")
                self.reply(504, b"gateway")

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.server.requests.append("POST")
                self.reply(504, b"gateway")

        server = ThreadingHTTPServer(("127.0.0.1", 0), UnavailableAfterPost)
        server.requests = []
        with transport(server) as clock:
            result = post(
                {"run": RunState(repo=REPO, issue=8), "research": "Result."},
                SimpleNamespace(forge=LiveForge()),
            )
        self.assertEqual(result["halt"], "publication_unreconciled")
        self.assertIn("HTTP 504", result["halt_detail"])
        self.assertEqual(server.requests, ["GET", "POST", *["GET"] * 5])
        self.assertEqual(
            [call.args[0] for call in clock.call_args_list], [2, 5, 15, 30]
        )
