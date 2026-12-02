"""Exercise the private page, its API, and signed delivery on real local sockets."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from http.client import HTTPConnection
from io import StringIO
import json
import os
from pathlib import Path
import re
import threading
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from foreman.cli import main
from foreman.config import DEFAULT_PATH, load_config
from foreman.credentials import CredentialFailure
from foreman.receiver import listener, signature_for
from foreman.settings import MAX_SETTINGS_BYTES, SettingsStore
from foreman.studio.host import ACTIVE_PORT, CANDIDATE_PORT
from foreman.studio.server import listener as studio_listener
from test_accept import Saved, delivery
from test_settings import document, encode

SECRET = b"fixture webhook secret"
UI_PATHS = ("/settings", "/settings/app.css", "/settings/app.js", "/settings/data")
REVISION = "X-Settings-Revision"
CSRF = "X-Foreman-CSRF"


class SettingsUITest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("pathlib.Path.home", return_value=self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                {"FOREMAN_USE_SETTINGS": "1", "FOREMAN_MODELS": "grok-inherited"},
            )
        )
        self.enterContext(
            patch("foreman.studio.settings_ui.release", return_value="f" * 40)
        )
        self.store = SettingsStore()
        self.forge = Mock()
        self.command = Mock(return_value=0)
        self.port = self.serve(
            listener(
                ("127.0.0.1", 0),
                SECRET,
                Saved({}),
                self.command,
                lambda _: [],
                self.forge,
                managed=True,
                settings=self.store,
            )
        )
        self.authority = f"127.0.0.1:{self.port}"

    def serve(self, server):
        self.enterContext(server)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def request(self, method, path, *, headers=None, body=None, port=None):
        conn = HTTPConnection("127.0.0.1", port or self.port, timeout=3)
        try:
            headers = dict(headers or {})
            conn.putrequest(method, path, skip_host="Host" in headers)
            for key, value in headers.items():
                for item in value if isinstance(value, list) else [value]:
                    conn.putheader(key, item)
            if body is not None and "Content-Length" not in headers:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def write_headers(self, revision="missing"):
        status, _, page = self.request("GET", "/settings")
        self.assertEqual(status, 200)
        token = (
            re.search(rb'<meta name="foreman-csrf" content="([^"]+)">', page)
            .group(1)
            .decode()
        )
        return {
            "Origin": f"http://{self.authority}",
            CSRF: token,
            REVISION: revision,
            "Content-Type": "application/json",
        }

    def test_page_assets_saved_preview_and_signed_admission_agree(self):
        protected = (
            DEFAULT_PATH,
            DEFAULT_PATH.with_name("measure.toml"),
            DEFAULT_PATH.with_name("adapters") / "grok.py",
            Path("measure.toml"),
        )

        def hashes():
            return {
                path: sha256(path.read_bytes()).hexdigest() if path.exists() else None
                for path in protected
            }

        before = hashes()
        status, headers, raw = self.request("GET", "/settings/data")
        self.assertEqual((status, headers[REVISION]), (200, "missing"))
        self.assertEqual(
            json.loads(raw)["effective"],
            {
                "source": "environment",
                "release": "f" * 40,
                "model_orders": dict.fromkeys(
                    document()["profiles"]["Codex-first"]["model_orders"],
                    ["grok-inherited"],
                ),
                "review_family": "prefer_different",
            },
        )
        for path, content_type in zip(
            UI_PATHS,
            ["text/html", "text/css", "text/javascript", "application/json"],
            strict=True,
        ):
            with self.subTest(path=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(
                    (status, headers.get_content_type()), (200, content_type)
                )
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertIn(
                    "frame-ancestors 'none'", headers["Content-Security-Policy"]
                )
                self.assertNotIn("Access-Control-Allow-Origin", headers)
                self.assertEqual(len(body), int(headers["Content-Length"]))

        candidate = encode(document("Neon-first"))
        status, headers, raw = self.request(
            "PUT", "/settings/data", headers=self.write_headers(), body=candidate
        )
        self.assertEqual(
            (status, headers[REVISION]), (200, sha256(candidate).hexdigest())
        )
        saved = json.loads(raw)
        self.assertEqual(saved["settings"]["active_profile"], "Neon-first")
        self.assertNotIn("caps", saved)
        self.forge.variables.assert_not_called()
        status, loaded_headers, raw = self.request("GET", "/settings/data")
        self.assertEqual((status, loaded_headers[REVISION]), (200, headers[REVISION]))
        loaded = json.loads(raw)
        self.assertEqual(loaded["effective"], saved["effective"])

        admitted = []
        self.command.side_effect = lambda _: (
            admitted.append(load_config(fresh_delivery=True)) or 0
        )
        event = encode(delivery())
        signed = {
            "X-GitHub-Event": "issues",
            "X-Hub-Signature-256": signature_for(event, SECRET),
        }
        with redirect_stdout(StringIO()):
            status, _, reply = self.request("POST", "/", headers=signed, body=event)
            self.assertEqual((status, reply), (200, b"start Example/Engine#7\n"))
            signed["X-Hub-Signature-256"] = signature_for(event, b"wrong")
            self.assertEqual(
                self.request("POST", "/", headers=signed, body=event)[0], 401
            )
        self.command.assert_called_once_with(
            ["start", "--repo", "Example/Engine", "--issue", "7"]
        )
        self.assertEqual(
            {
                stage: [m.name for m in node.models]
                for stage, node in admitted[0].nodes.items()
            },
            loaded["effective"]["model_orders"],
        )
        self.assertEqual(
            admitted[0].review_family, loaded["effective"]["review_family"]
        )
        self.assertEqual(hashes(), before)

    def test_requires_single_host_origin_token_and_json(self):
        for path in UI_PATHS:
            for host in (
                [],
                "localhost",
                f"other:{self.port}",
                [self.authority, self.authority],
            ):
                self.assertEqual(
                    self.request("GET", path, headers={"Host": host})[0], 403
                )
        valid = self.write_headers()
        cases = {
            "Origin": [
                [],
                "null",
                "https://example.test",
                [valid["Origin"], valid["Origin"]],
            ],
            CSRF: [[], "wrong", [valid[CSRF], valid[CSRF]]],
            "Content-Type": [
                [],
                "text/plain",
                ["application/json", "application/json"],
            ],
        }
        for key, variants in cases.items():
            for value in variants:
                with self.subTest(key=key, value=value):
                    status, _, _ = self.request(
                        "PUT",
                        "/settings/data",
                        headers={**valid, key: value},
                        body=b"{}",
                    )
                    self.assertEqual(status, 415 if key == "Content-Type" else 403)
        self.assertEqual(
            self.request("POST", "/settings/data", headers=valid, body=b"{}")[0], 405
        )
        self.assertEqual(
            self.request(
                "PUT", "/settings/data", headers={**valid, REVISION: []}, body=b"{}"
            )[0],
            428,
        )
        self.assertEqual(
            self.request(
                "PUT",
                "/settings/data",
                headers={**valid, REVISION: ["missing", "missing"]},
                body=b"{}",
            )[0],
            400,
        )
        self.assertFalse(self.store.path.exists())

    def test_read_only_fields_request_limit_and_unreadable_store(self):
        headers = self.write_headers()
        raw = encode(document())
        status, saved_headers, _ = self.request(
            "PUT", "/settings/data", headers=headers, body=raw
        )
        self.assertEqual(status, 200)
        headers[REVISION] = saved_headers[REVISION]
        payload = document()
        payload["profiles"]["Codex-first"]["max_review_rounds"] = 100
        status, _, result = self.request(
            "PUT", "/settings/data", headers=headers, body=encode(payload)
        )
        self.assertEqual(status, 400)
        self.assertIn(
            "profiles.Codex-first.max_review_rounds", json.loads(result)["error"]
        )
        self.assertEqual(
            self.request(
                "PUT",
                "/settings/data",
                headers={**headers, "Content-Length": str(MAX_SETTINGS_BYTES + 1)},
            )[0],
            413,
        )
        self.assertEqual(
            self.request(
                "PUT",
                "/settings/data",
                headers={**headers, "Content-Length": ["2", "2"]},
                body=b"{}",
            )[0],
            411,
        )
        self.assertEqual(self.store.path.read_bytes(), raw)
        self.store.path.write_bytes(b"{")
        for method in ("GET", "PUT"):
            status, _, result = self.request(
                method,
                "/settings/data",
                headers=headers,
                body=raw if method == "PUT" else None,
            )
            self.assertEqual(status, 503)
            self.assertIn(
                f"Cannot read {self.store.path}. Repair the host settings file",
                json.loads(result)["error"],
            )
        self.assertEqual(self.store.path.read_bytes(), b"{")

    def test_concurrent_saves_require_reload_after_one_wins(self):
        headers = self.write_headers()
        candidates = [encode(document()), encode(document("Neon-first"))]
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(
                executor.map(
                    lambda body: self.request(
                        "PUT", "/settings/data", headers=headers, body=body
                    ),
                    candidates,
                )
            )
        self.assertCountEqual(
            [status for status, _, _ in outcomes], [200, 409], outcomes
        )
        for candidate, (status, response_headers, body) in zip(
            candidates, outcomes, strict=True
        ):
            if status == 200:
                self.assertEqual(self.store.path.read_bytes(), candidate)
                self.assertEqual(
                    response_headers[REVISION], sha256(candidate).hexdigest()
                )
            else:
                self.assertIn("Reload", json.loads(body)["error"])

    def test_uncertain_save_reports_reload_and_new_revision(self):
        raw = encode(document())
        self.store.save(raw, revision="missing")
        headers = self.write_headers(sha256(raw).hexdigest())
        changed = encode(document("Neon-first"))
        with patch(
            "foreman.settings.os.fsync",
            side_effect=[None, OSError("lost directory sync")],
        ):
            status, _, result = self.request(
                "PUT", "/settings/data", headers=headers, body=changed
            )
        self.assertEqual(status, 503)
        self.assertIn("Reload to confirm the revision", json.loads(result)["error"])
        self.assertEqual(
            self.request("GET", "/settings/data")[1][REVISION],
            sha256(changed).hexdigest(),
        )

    def test_budget_caps_use_forge_only_for_a_valid_repository(self):
        def read_budget(query=""):
            status, _, raw = self.request("GET", "/settings/data" + query)
            self.assertEqual(status, 200)
            caps = json.loads(raw)["caps"]
            self.assertIsNone(caps["measure"])
            self.assertEqual(
                caps["max_review_rounds"], load_config(DEFAULT_PATH).max_review_rounds
            )
            return caps["budget"]

        unavailable = {
            "source": "unavailable",
            "max_tokens": None,
            "max_budget_usd": None,
        }
        self.assertEqual(
            read_budget(),
            {"source": "defaults", "max_tokens": 20_000_000, "max_budget_usd": "3"},
        )
        self.assertEqual(read_budget("?repo=Owner%2F.."), unavailable)
        self.assertEqual(
            self.request("GET", "/settings/data?repo=Owner/first&repo=Owner/second")[0],
            400,
        )
        self.forge.variables.assert_not_called()
        self.forge.variables.return_value = {
            "FOREMAN_MAX_TOKENS": "500",
            "FOREMAN_MAX_BUDGET_USD": "3.50",
        }
        self.assertEqual(
            read_budget("?repo=Owner%2Fdemo"),
            {"source": "repository", "max_tokens": 500, "max_budget_usd": "3.5"},
        )
        self.forge.variables.assert_called_once_with("Owner/demo")
        self.forge.variables.return_value = {"FOREMAN_MAX_TOKENS": "-500"}
        self.assertEqual(read_budget("?repo=Owner/demo"), unavailable)
        self.forge.variables.side_effect = CredentialFailure(
            "fixture cannot mint credentials"
        )
        self.assertEqual(read_budget("?repo=Owner/demo"), unavailable)

    def test_other_listeners_serve_no_settings(self):
        candidate = self.serve(
            listener(
                ("127.0.0.1", 0),
                SECRET,
                Saved({}),
                self.command,
                lambda _: [],
                self.forge,
                managed=True,
            )
        )
        front = self.serve(studio_listener(Mock(), port=0))
        production = self.serve(studio_listener(Mock(), port=0, production=True))
        for port, expected in [(candidate, 501), (front, 404), (production, 404)]:
            for path in UI_PATHS:
                self.assertEqual(self.request("GET", path, port=port)[0], expected)
            self.assertEqual(
                self.request("PUT", "/settings/data", port=port, body=b"{}")[0], 501
            )
        for host in ("0.0.0.0", "localhost", "::1"):
            with self.assertRaisesRegex(ValueError, "literal 127.0.0.1"):
                listener(
                    (host, 0),
                    SECRET,
                    Saved({}),
                    self.command,
                    lambda _: [],
                    self.forge,
                    managed=True,
                    settings=self.store,
                )
        with self.assertRaisesRegex(ValueError, "managed receiver"):
            listener(
                ("127.0.0.1", 0),
                SECRET,
                Saved({}),
                self.command,
                lambda _: [],
                self.forge,
                settings=self.store,
            )

    def test_cli_enables_settings_for_only_the_opted_in_active_receiver(self):
        with (
            patch("foreman.cli.webhook_secret", return_value=SECRET),
            patch(
                "foreman.cli.listener", side_effect=OSError("fixture stopped")
            ) as listen,
            redirect_stderr(StringIO()),
        ):
            cases = [
                (ACTIVE_PORT, "127.0.0.1", True, "1", True),
                (ACTIVE_PORT, "127.0.0.1", True, "0", False),
                (ACTIVE_PORT, "127.0.0.1", False, "1", False),
                (ACTIVE_PORT, "0.0.0.0", True, "1", False),
                (CANDIDATE_PORT, "127.0.0.1", True, "1", False),
            ]
            for port, host, managed, enabled, expected in cases:
                with self.subTest(
                    port=port, host=host, managed=managed, enabled=enabled
                ):
                    args = ["receive", "--port", str(port), "--host", host] + (
                        ["--managed"] if managed else []
                    )
                    with patch.dict(os.environ, {"FOREMAN_SETTINGS_UI": enabled}):
                        self.assertEqual(
                            main(args, checkpoint=self.root / "test.sqlite3"), 1
                        )
                    self.assertEqual(
                        isinstance(
                            listen.call_args.kwargs.get("settings"), SettingsStore
                        ),
                        expected,
                    )
