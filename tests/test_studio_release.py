"""Offline release traces with local HTTP listeners, scratch state, and a GitHub double."""

import http.client
import json
import os
import runpy
import select
import signal
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack, redirect_stderr, suppress
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
from unittest.mock import Mock, patch

import httpx

from foreman.receiver import listener as receiver
from foreman.receiver import signature_for
from foreman.smoke import (
    RELEASE_PROOF,
    SMOKE_TARGETS,
    release_smoke_passed,
    t1_unavailable,
)
from foreman.state import CheckpointVersionError
from foreman.studio import PORT, PRODUCTION_PORT, TOOLS
from foreman.studio.controller import Controller
from foreman.studio.host import ACTIVE_PORT, CANDIDATE_PORT, Health, Host, Worker
from foreman.studio.intake import SMOKE_DRAIN_TIMEOUT, Intake
from foreman.studio.journal import Deployment, Envelope, Journal
from foreman.studio.publish import Batch, Publisher, TagConflict
from foreman.studio.server import listener, wakes_release

SECRET = b"scratch webhook secret"
OLD, NEW = "a" * 40, "b" * 40


class IntakeTest(unittest.TestCase):
    def test_managed_forward_timeout_keeps_the_delivery_for_replay(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        repo, issue = "example/production", 1
        body = json.dumps(
            {
                "repository": {"full_name": repo},
                "action": "labeled",
                "label": {"name": "Ready"},
                "issue": {"number": issue},
                "sender": {"login": "operator"},
            }
        ).encode()
        runs = Mock()
        runs.open.side_effect = CheckpointVersionError(48, f"{repo}#{issue}")
        runs.saving_commit.return_value = OLD
        self.enterContext(patch("foreman.receiver.release", return_value=NEW))
        forge = Mock()
        server = self.enterContext(
            receiver(
                ("127.0.0.1", 0), SECRET, runs, Mock(), Mock(), forge, managed=True
            )
        )
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        journal = Journal(root / "inbox.sqlite")
        intake = Intake(journal)
        Thread(target=intake.dispatch, daemon=True).start()
        port = server.server_address[1]

        for command in ("--help", "accept"):
            with self.subTest(command=command):
                envelope = Envelope(
                    command, "issues", signature_for(body, SECRET), body, repo
                )

                def saving_release(argv, *, command=command, **kwargs):
                    if argv[4] == command:
                        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
                    return subprocess.CompletedProcess(argv, 0, stdout="ignored\n")

                with (
                    patch(
                        "foreman.receiver.subprocess.run", side_effect=saving_release
                    ),
                    intake.changed,
                ):
                    self.assertTrue(intake.accept(envelope))
                    intake.replay(port)
                    self.assertTrue(
                        intake.changed.wait_for(
                            lambda *, envelope=envelope: (
                                envelope.id in intake.interrupted
                                or envelope not in journal.waiting()
                            ),
                            timeout=5,
                        )
                    )
                self.assertEqual(journal.waiting(), [envelope])
                forge.upsert_comment.assert_not_called()

                with (
                    patch(
                        "foreman.receiver.subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            [], 0, stdout="ignored\n"
                        ),
                    ),
                    intake.changed,
                ):
                    intake.replay(port)
                    self.assertTrue(
                        intake.changed.wait_for(
                            lambda: not journal.waiting(), timeout=5
                        )
                    )

    def test_signed_inbox_keeps_arrival_order_and_waits_for_dependents_at_switch(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        journal = Journal(root / "inbox.sqlite")
        intake = Intake(journal)
        started, finish_parent, child, finish_child, smoke, drained, replayed = (
            Event() for _ in range(7)
        )
        answers = []
        actual_repo = "example/production"

        def command(argv):
            repo, issue = argv[2], int(argv[4])
            answers.append((repo, issue))
            if issue == 1:
                started.set()
                self.assertTrue(finish_parent.wait(10))
            elif issue == 2:
                smoke.set()
            elif issue == 4:
                child.set()
                self.assertTrue(finish_child.wait(10))
            else:
                replayed.set()
            return 0

        def released(answer):
            return [f"{actual_repo}#4"] if answer.issue == 1 else []

        def drain():
            intake.drain()
            drained.set()

        def serve(stack, server):
            stack.enter_context(server)
            Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.shutdown)
            return server.server_address[1]

        runs = Mock()
        runs.open.return_value = None
        with ExitStack() as stack:
            stack.callback(finish_parent.set)
            stack.callback(finish_child.set)
            active = serve(
                stack,
                receiver(
                    ("127.0.0.1", 0),
                    SECRET,
                    runs,
                    command,
                    released,
                    Mock(),
                    managed=True,
                ),
            )
            candidate_runs = Mock()
            candidate = serve(
                stack,
                receiver(
                    ("127.0.0.1", 0),
                    SECRET,
                    candidate_runs,
                    command,
                    released,
                    Mock(),
                    managed=True,
                ),
            )
            controller = Controller(Host(root, root), intake, Mock(), SECRET)
            front = serve(stack, listener(controller, port=0))
            Thread(target=intake.dispatch, daemon=True).start()
            intake.replay(active)
            intake.route_smoke(candidate)

            def post(issue, repo, *, signature=True):
                body = json.dumps(
                    {
                        "repository": {"full_name": repo},
                        "action": "labeled",
                        "label": {"name": "Ready"},
                        "issue": {"number": issue},
                        "sender": {"login": "operator"},
                    },
                    indent=2,
                ).encode()
                connection = http.client.HTTPConnection("127.0.0.1", front, timeout=5)
                try:
                    connection.request(
                        "POST",
                        "/",
                        body,
                        {
                            "X-GitHub-Delivery": str(issue),
                            "X-GitHub-Event": "issues",
                            "X-Hub-Signature-256": signature_for(body, SECRET)
                            if signature
                            else "bad",
                        },
                    )
                    self.assertEqual(
                        connection.getresponse().status, 202 if signature else 401
                    )
                finally:
                    connection.close()
                return body

            post(99, actual_repo, signature=False)
            post(1, actual_repo)
            self.assertTrue(started.wait(5))
            post(2, SMOKE_TARGETS[0])
            self.assertTrue(smoke.wait(5))
            self.assertEqual(candidate_runs.open.call_args.args, (SMOKE_TARGETS[0], 2))
            self.assertEqual(runs.open.call_args.args, (actual_repo, 1))
            holding = Thread(target=drain, daemon=True)
            with intake.changed:
                holding.start()
                self.assertTrue(intake.changed.wait_for(lambda: intake.held, timeout=5))
            original = post(3, actual_repo)
            post(3, actual_repo)
            held = [
                entry
                for entry in Journal(journal.path).waiting()
                if entry.id in {"3", "99"}
            ]
            self.assertEqual(
                [(entry.id, entry.body) for entry in held], [("3", original)]
            )
            finish_parent.set()
            self.assertTrue(child.wait(5))
            self.assertFalse(drained.is_set())
            finish_child.set()
            self.assertTrue(drained.wait(5))
            self.assertFalse(replayed.is_set())
            intake.replay(active)
            self.assertTrue(replayed.wait(5))
            intake.drain()
            self.assertEqual(
                answers,
                [
                    (actual_repo, 1),
                    (SMOKE_TARGETS[0], 2),
                    (actual_repo, 4),
                    (actual_repo, 3),
                ],
            )
            self.assertEqual(journal.waiting(), [])

    def test_dequeue_and_main_push_wake_without_taking_the_payloads_tip(self):
        dequeue = {"action": "dequeued", "pull_request": {"base": {"ref": "main"}}}
        self.assertTrue(wakes_release("pull_request", TOOLS, dequeue))
        self.assertFalse(wakes_release("pull_request", SMOKE_TARGETS[0], dequeue))
        self.assertTrue(
            wakes_release("push", TOOLS, {"ref": "refs/heads/main", "after": OLD})
        )
        self.assertFalse(wakes_release("push", TOOLS, {"ref": "refs/heads/feature"}))


def batch(sha=NEW, queue=0):
    return Batch.model_validate(
        {
            "main": {"target": {"oid": sha}},
            "mergeQueue": {"entries": {"totalCount": queue}},
        }
    )


class ControllerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root)}))
        self.journal = Journal(self.root / "release.sqlite")
        self.journal.save(
            Deployment(
                sha=OLD,
                previous=OLD,
                phase="active",
                tag="delivery-30",
                schema_version=47,
            )
        )
        self.intake = Intake(self.journal)
        self.host = Host(self.root, self.root)
        self.active = None
        self.start = self.enterContext(
            patch.object(self.host, "start", side_effect=self.start_worker)
        )
        self.enterContext(patch.object(self.host, "fetch"))
        self.smoke = self.enterContext(
            patch.object(self.host, "smoke", return_value=(0, "both targets passed"))
        )
        self.enterContext(
            patch("foreman.studio.controller.health", side_effect=lambda _: self.active)
        )
        self.publisher = Mock(spec=Publisher)
        self.publisher.batch.return_value = batch()
        self.publisher.next_tag.return_value = "delivery-31"
        self.controller = Controller(self.host, self.intake, self.publisher, SECRET)

    def start_worker(self, sha, port):
        worker = Mock()
        worker.process.poll.return_value = None
        worker.health = Health(sha=sha, schema_version=47 if sha == OLD else 48)
        if port == ACTIVE_PORT:
            self.active = worker.health
        return worker

    def test_studio_ports_avoid_8788_and_stay_distinct(self):
        self.assertEqual(
            (PORT, ACTIVE_PORT, CANDIDATE_PORT, PRODUCTION_PORT),
            (8787, 8791, 8789, 8790),
        )

    def test_passing_smoke_waits_for_queue_at_switch_then_is_reused(self):
        self.publisher.batch.side_effect = [
            batch(queue=1),
            batch(),
            batch(),
            batch(queue=1),
            batch(),
            batch(),
            batch(),
        ]

        def smoke(sha):
            self.assertEqual(
                (self.intake.active, self.intake.candidate, self.intake.held),
                (ACTIVE_PORT, CANDIDATE_PORT, False),
            )
            self.assertEqual(self.host.pin.read_text().strip(), OLD)
            return 0, "both targets passed"

        self.smoke.side_effect = smoke
        self.controller.update()
        self.smoke.assert_not_called()
        self.controller.update()
        self.publisher.tag.assert_not_called()
        self.assertFalse(self.intake.held)
        self.controller.update()
        self.smoke.assert_called_once_with(NEW)
        tagged = self.publisher.tag.call_args.args[0]
        self.assertEqual(
            (tagged.tag, tagged.sha, tagged.schema_version), ("delivery-31", NEW, 48)
        )
        self.assertEqual(self.host.pin.read_text().strip(), NEW)
        self.assertEqual(self.controller.production(NEW), ("deployed", NEW))
        self.assertFalse(self.intake.held)
        self.assertEqual([entry.event for entry in self.journal.waiting()], ["status"])

    def test_failed_release_comment_still_reopens_intake_on_the_new_release(self):
        self.publisher.report.side_effect = OSError("comment write failed")
        with self.assertRaises(OSError):
            self.controller.update()
        self.assertEqual(self.controller.production(NEW), ("deployed", NEW))
        self.assertFalse(self.intake.held)
        self.assertEqual([entry.event for entry in self.journal.waiting()], ["status"])

    def test_failed_smoke_keeps_receiving_and_duplicate_wake_reports_once(self):
        def smoke(sha):
            self.assertFalse(self.intake.held)
            return 1, "smoke contract failed"

        self.smoke.side_effect = smoke
        self.controller.update()
        self.controller.update()
        self.smoke.assert_called_once_with(NEW)
        self.publisher.tag.assert_not_called()
        self.publisher.report.assert_called_once()
        failure = self.publisher.report.call_args.args[0]
        self.assertEqual((failure.phase, failure.sha), ("failed", NEW))
        self.assertEqual(self.controller.production(NEW), ("not_deployed", OLD))
        self.assertEqual(self.host.pin.read_text().strip(), OLD)
        self.assertFalse(self.intake.held)

    def test_hung_candidate_drain_stops_worker_and_records_failed_smoke(self):
        envelope = Envelope("hung", "issues", "", b"", SMOKE_TARGETS[0])
        candidate = self.start_worker(NEW, CANDIDATE_PORT)

        def run_smoke(sha):
            with self.intake.changed:
                self.intake.in_flight[envelope.id] = CANDIDATE_PORT
            raise subprocess.TimeoutExpired("smoke", 1)

        def stop():
            self.assertIsNone(self.intake.route(envelope))
            self.assertFalse(self.intake.held)
            closing = Timer(0.05, lambda: self.intake.done(envelope, settled=False))
            closing.start()
            self.addCleanup(closing.join)

        candidate.stop.side_effect = stop
        self.start.side_effect = lambda sha, port: (
            candidate if port == CANDIDATE_PORT else self.start_worker(sha, port)
        )
        self.smoke.side_effect = run_smoke
        self.assertGreaterEqual(SMOKE_DRAIN_TIMEOUT, 60)
        with patch("foreman.studio.intake.SMOKE_DRAIN_TIMEOUT", 0):
            self.controller.update()

        candidate.stop.assert_called_once()
        self.assertEqual(self.intake.in_flight, {})
        self.assertEqual(self.intake.route(envelope), ACTIVE_PORT)
        failure = self.journal.deployments()[-1]
        self.assertEqual(failure.phase, "failed")
        self.assertIn("Candidate receiver drain timed out", failure.evidence)
        self.publisher.report.assert_called_once_with(failure)
        self.publisher.tag.assert_not_called()

    def test_hung_active_drain_aborts_switch_and_reopens_intake(self):
        self.journal.save(
            Deployment(sha=NEW, previous=OLD, phase="passed", schema_version=48)
        )
        active = self.controller.start_active(OLD)
        self.intake.replay(ACTIVE_PORT)
        with self.intake.changed:
            self.intake.in_flight["hung"] = ACTIVE_PORT
        with (
            patch("foreman.studio.intake.SWITCH_DRAIN_TIMEOUT", 0),
            patch.object(self.journal, "save", wraps=self.journal.save) as save,
        ):
            self.controller.update()

        self.assertEqual(
            [call.args[0].phase for call in save.call_args_list], ["failed"]
        )
        failure = self.journal.deployments()[-1]
        self.assertIn("Active receiver drain timed out", failure.evidence)
        self.publisher.report.assert_called_once_with(failure)
        self.publisher.tag.assert_not_called()
        self.start.assert_called_once_with(OLD, ACTIVE_PORT)
        active.stop.assert_not_called()
        self.assertEqual(self.intake.in_flight, {"hung": ACTIVE_PORT})
        self.assertEqual(
            self.intake.route(
                Envelope("next", "issues", "", b"", "example/production")
            ),
            ACTIVE_PORT,
        )

    def test_startup_reconciles_an_interrupted_smoke_and_a_saved_switch(self):
        for phase, expected in (("smoking", "failed"), ("switching", "active")):
            with self.subTest(phase=phase):
                self.publisher.reset_mock()
                self.journal.save(
                    Deployment(
                        sha=NEW,
                        previous=OLD,
                        phase=phase,
                        tag="delivery-31",
                        schema_version=48,
                    )
                )
                intake = Intake(self.journal)
                controller = Controller(self.host, intake, self.publisher, SECRET)
                controller.update()
                self.smoke.assert_not_called()
                self.assertEqual(self.journal.deployments()[-1].phase, expected)
                self.assertEqual(
                    self.host.pin.read_text().strip(),
                    OLD if phase == "smoking" else NEW,
                )
                self.assertFalse(intake.held)

    def test_operator_retry_can_settle_the_same_sha_again(self):
        self.smoke.return_value = (1, "smoke contract failed")
        self.controller.update()
        self.assertTrue(self.journal.retry(NEW))
        self.controller.update()
        self.assertEqual(self.smoke.call_count, 2)
        completions = self.journal.waiting()
        self.assertEqual(len(completions), 2)
        self.assertNotEqual(completions[0].id, completions[1].id)

    def test_failed_restore_reports_recovery_and_keeps_inbox_held(self):
        self.journal.save(
            Deployment(sha=NEW, previous=OLD, phase="switching", schema_version=48)
        )
        self.start.side_effect = OSError("receiver did not start")
        with self.assertRaises(OSError):
            self.controller.update()
        self.assertTrue(self.intake.held)
        self.assertEqual(self.journal.deployments()[-1].phase, "rolling_back")
        self.assertIn(
            "Recovery required", self.publisher.report.call_args.args[0].evidence
        )

    def test_production_receipt_accepts_an_ancestor_in_real_git_history(self):
        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=self.root, text=True
            ).strip()

        git("init", "-q")
        for title in ("base", "first merge", "batch tip"):
            git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.com",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                title,
            )
        tip, earlier = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^")
        self.journal.save(
            Deployment(
                sha=tip,
                previous=OLD,
                phase="active",
                tag="delivery-31",
                schema_version=48,
            )
        )
        self.active = Health(sha=tip, schema_version=48)
        self.assertEqual(self.controller.production(earlier), ("deployed", tip))
        self.active = Health(sha=OLD, schema_version=47)
        self.assertEqual(self.controller.production(earlier), ("pending", ""))


class WorkerTest(unittest.TestCase):
    def test_settings_environment_is_scoped_to_the_managed_receivers(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for enabled, port, expected in (
            (
                True,
                ACTIVE_PORT,
                {"FOREMAN_USE_SETTINGS": "1", "FOREMAN_SETTINGS_UI": "1"},
            ),
            (True, CANDIDATE_PORT, {"FOREMAN_USE_SETTINGS": "1"}),
            (False, ACTIVE_PORT, {}),
        ):
            with (
                self.subTest(enabled=enabled, port=port),
                patch.dict(
                    os.environ,
                    {"FOREMAN_SETTINGS_UI": "1", "FOREMAN_MODELS": "grok-inherited"},
                ),
                patch("foreman.studio.host.Thread"),
                patch("foreman.studio.host.START_TIMEOUT", 0),
                patch("foreman.studio.host.stop_group"),
                patch("foreman.studio.host.subprocess.Popen") as launch,
            ):
                os.environ.pop("FOREMAN_USE_SETTINGS", None)
                with self.assertRaisesRegex(OSError, "did not start"):
                    Host(root, root, settings_ui=enabled).start(NEW, port)
                args, kwargs = launch.call_args
                self.assertEqual(
                    args[0][-4:], ["receive", "--managed", "--port", str(port)]
                )
                self.assertEqual(
                    {
                        key: value
                        for key, value in kwargs["env"].items()
                        if key in {"FOREMAN_SETTINGS_UI", "FOREMAN_USE_SETTINGS"}
                    },
                    expected,
                )
                self.assertEqual(kwargs["env"]["FOREMAN_MODELS"], "grok-inherited")

    def test_stop_kills_term_ignoring_child_after_leader_exits(self):
        child = """
import os
import signal
import time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
print(os.getpid(), flush=True)
time.sleep(60)
"""
        leader = f"""
import subprocess
import sys
subprocess.Popen([sys.executable, "-c", {child!r}]).wait()
"""
        process = subprocess.Popen(
            [sys.executable, "-c", leader],
            start_new_session=True,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(process.wait, timeout=5)

        def kill_group():
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)

        self.addCleanup(kill_group)
        self.assertIsNotNone(process.stdout)
        with process.stdout as output:
            self.assertTrue(
                select.select([output], [], [], 5)[0], "receiver child did not start"
            )
            self.assertTrue(output.readline().strip().isdigit())
            worker = Worker(CANDIDATE_PORT, process, Health(sha=NEW, schema_version=48))
            with patch("foreman.studio.host.STOP_GRACE", 0.1):
                worker.stop()
            self.assertEqual(process.returncode, -signal.SIGTERM)
            self.assertTrue(
                select.select([output], [], [], 5)[0],
                "receiver child kept its pipe open",
            )
            self.assertEqual(output.read(), "")


class PublishTest(unittest.TestCase):
    def test_app_creates_annotated_ref_and_adopts_write_after_timeout(self):
        refs, annotations, reports = {}, {}, []
        deployment = Deployment(
            sha=NEW,
            previous=OLD,
            phase="switching",
            schema_version=48,
            tag="delivery-31",
            evidence="Exit 0 from both targets.",
        )
        ref = f"refs/tags/{deployment.tag}"

        def github(request):
            self.assertEqual(
                request.headers["Authorization"], "Bearer scratch-app-token"
            )
            self.assertTrue(request.url.path.startswith("/repos/bookout-labs/tools/"))
            method, name = (
                request.method,
                request.url.path.removeprefix("/repos/bookout-labs/tools/"),
            )
            match method, name:
                case "POST", "git/tags":
                    tag = json.loads(request.content)
                    tag["sha"] = "c" * 40
                    tag["object"] = {"type": tag["type"], "sha": tag["object"]}
                    annotations[tag["sha"]] = tag
                    return httpx.Response(201, json=tag)
                case "POST", "git/refs":
                    payload = json.loads(request.content)
                    self.assertEqual(payload["ref"], ref)
                    refs[ref] = {
                        "ref": ref,
                        "object": {"type": "tag", "sha": payload["sha"]},
                    }
                    raise httpx.ReadTimeout("response lost after creating the ref")
                case "GET", "git/ref/tags/delivery-31":
                    return (
                        httpx.Response(200, json=refs[ref])
                        if ref in refs
                        else httpx.Response(404, json={})
                    )
                case "GET", path if path.startswith("git/tags/"):
                    return httpx.Response(
                        200, json=annotations[path.removeprefix("git/tags/")]
                    )
                case "GET", "issues/26/comments":
                    return httpx.Response(200, json=[])
                case "POST", "issues/26/comments":
                    reports.append(json.loads(request.content)["body"])
                    return httpx.Response(201, json={"id": 1})
            self.fail((method, name))

        client = httpx.Client(
            base_url="https://api.github.com", transport=httpx.MockTransport(github)
        )
        with (
            client,
            patch("foreman.github_http.client", client),
            patch(
                "foreman.credentials.credentials.token",
                return_value="scratch-app-token",
            ),
            patch.dict(os.environ, {"FOREMAN_APP_ID": "1"}),
        ):
            publisher = Publisher()
            publisher.tag(deployment)
            publisher.tag(deployment)
            publisher.report(deployment.model_copy(update={"phase": "active"}))
            self.assertEqual(len(annotations), 1)
            self.assertEqual(len(reports), 1)
            self.assertIn(
                "SCHEMA_VERSION: 48", next(iter(annotations.values()))["message"]
            )
            self.assertIn(f"Commit: `{NEW}`", reports[0])
            self.assertIn("SCHEMA_VERSION: `48`", reports[0])
            with self.assertRaises(TagConflict):
                publisher.tag(deployment.model_copy(update={"sha": OLD}))
            self.assertEqual(len(annotations), 1)


class VerdictTest(unittest.TestCase):
    def test_exit_78_requires_exact_release_receipts_from_both_targets(self):
        def proof(repo, sha, code):
            return RELEASE_PROOF + json.dumps([repo, sha, code])

        proofs = [proof(SMOKE_TARGETS[0], NEW, 78), proof(SMOKE_TARGETS[1], NEW, 0)]
        self.assertTrue(release_smoke_passed(0, "", NEW))
        self.assertTrue(release_smoke_passed(78, "\n".join(proofs), NEW))
        self.assertFalse(release_smoke_passed(78, proofs[0], NEW))
        self.assertFalse(release_smoke_passed(78, "\n".join(proofs), OLD))
        self.assertFalse(release_smoke_passed(1, "\n".join(proofs), NEW))

    def test_only_t1_provider_exceptions_are_accepted(self):
        def attempt(model, stage, outcome):
            return {"model": model, "stage": stage, "outcome": outcome}

        grok = attempt("grok-4", "review", "cli_missing")
        codex_verify = attempt("gpt-6", "verify", "cli_missing")
        codex_quota = attempt("gpt-6", "implement", "quota")
        codex_ran = attempt("gpt-6", "spec", "ran")
        for attempts in (
            [grok],
            [codex_quota],
            [codex_verify, codex_quota],
            [codex_verify, codex_ran],
        ):
            self.assertTrue(t1_unavailable({"attempts": attempts}))
        for attempts in (
            [codex_verify],
            [attempt("claude-4", "review", "quota")],
            [attempt("gpt-6", "review", "cli_missing"), codex_ran],
        ):
            self.assertFalse(t1_unavailable({"attempts": attempts}))

    def test_studio_journal_uses_wal_normal_synchronous_and_busy_timeout(self):
        with TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "studio.sqlite3")
            with journal.connect() as db:
                mode = db.execute("PRAGMA journal_mode").fetchone()[0]
                synchronous = db.execute("PRAGMA synchronous").fetchone()[0]
                timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            self.assertEqual(synchronous, 1)
            self.assertGreaterEqual(timeout, 30000)

    def test_smoke_timeout_stops_the_smoke_runner(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / "source"
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-qm",
                "Smoke candidate",
            ],
            check=True,
            cwd=source,
        )
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=source, text=True
        ).strip()
        pidfile = root / "smoke.pid"
        launcher = root / "uv"
        launcher.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
import sys
import time

if sys.argv[1] == "-m":
    pidfile = Path({str(pidfile)!r})
    pending = pidfile.with_suffix(".pending")
    pending.write_text(str(os.getpid()))
    pending.replace(pidfile)
    time.sleep(60)
else:
    from foreman.smoke_command import smoke_command
    sys.executable = __file__
    sys.exit(smoke_command())
""")
        launcher.chmod(0o700)
        path = f"{root}{os.pathsep}{os.environ['PATH']}"
        smoke_timeout = 0
        wait = subprocess.Popen.wait

        def wait_after_child_starts(process, timeout=None):
            if timeout == smoke_timeout:
                deadline = time.monotonic() + 30
                while not pidfile.is_file():
                    self.assertIsNone(
                        process.poll(),
                        "smoke launcher exited before its child was ready",
                    )
                    if time.monotonic() >= deadline:
                        self.fail("smoke child did not report its PID")
                    time.sleep(0.01)
            return wait(process, timeout=timeout)

        try:
            with (
                patch.dict(os.environ, {"PATH": path}),
                patch("foreman.studio.host.SMOKE_TIMEOUT", smoke_timeout),
                patch.object(subprocess.Popen, "wait", wait_after_child_starts),
                self.assertRaises(subprocess.TimeoutExpired),
            ):
                Host(root, source).smoke(sha)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)
        finally:
            if pidfile.is_file():
                with suppress(ProcessLookupError):
                    os.kill(int(pidfile.read_text()), signal.SIGKILL)

    def test_production_check_keeps_malformed_tokens_out_of_diagnostics(self):
        script = Path(__file__).resolve().parents[1] / ".foreman/production-check.py"
        first, second = "synthetic-part-one", "synthetic-part-two"
        for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
            with self.subTest(variable=variable):
                tokens = dict.fromkeys(("GH_TOKEN", "GITHUB_TOKEN"), "")
                tokens[variable] = f"{first}\n{second}"
                stderr = StringIO()
                with (
                    patch.dict(os.environ, tokens),
                    patch("time.sleep"),
                    redirect_stderr(stderr),
                ):
                    main = runpy.run_path(str(script))["main"]
                    self.assertEqual(main(NEW), 3)
                self.assertTrue(stderr.getvalue())
                self.assertNotIn(first, stderr.getvalue())
                self.assertNotIn(second, stderr.getvalue())

    def test_studio_production_check_rejects_missing_or_invalid_sha(self):
        script = (
            Path(__file__).resolve().parents[1] / ".foreman/studio-production-check.py"
        )
        for argv in ([], ["../etc/passwd"], ["not-a-sha"]):
            with self.subTest(argv=argv):
                result = subprocess.run(
                    [sys.executable, str(script), *argv],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 3)
                self.assertIn("Expected a full commit SHA", result.stderr)
