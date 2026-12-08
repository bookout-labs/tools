import hashlib
import hmac
import io
import json
import os
import socket
import subprocess
import threading
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from langgraph.checkpoint.sqlite import SqliteSaver

from foreman.accept import Accepted, AcceptError, MergeRun, OpenRun, accept_event
from foreman.cli import main, started_by
from foreman.github import BATCH_CHILD, BOT_LOGIN, ForgeError
from foreman.receiver import MAX_BODY, listener, run_answer
from foreman.stage_output import (
    HumanPrompt,
    StoredSlice,
    load_stored_slice,
    merge_marker,
)
from foreman.state import SCHEMA_VERSION, checkpoint_serializer
from foreman.status import shows
from foreman.steps import CANCELLATION
from foreman.workspace import WorkspaceError
from publication_fixture import BRANCH, REPO, PublicationFixture
from test_runner import (
    APPROVE,
    EMPTY_SLICE,
    FINDING,
    MERGE_COMMIT,
    FakeGitHub,
    FakeWorkspace,
    WakeTest,
    checker_reply,
    comment,
    priced_quota,
    refusal,
    slice_body,
    worker_reply,
)
from tests import unittest


def setUpModule():
    unittest.enterModuleContext(patch.dict(os.environ, {"FOREMAN_NOTIFY_CMD": ""}))


def delivery(label="Ready", action="labeled", **issue):
    return {
        "action": action,
        "label": {"name": label},
        "issue": {
            "number": 7,
            "title": "Encode the timecode",
            "labels": [{"name": "bug"}, {"name": label}],
            **issue,
        },
        "repository": {"full_name": "Example/Engine"},
        "sender": {"login": "octocat"},
    }


@dataclass
class Saved:
    """Saved runs as accept reads them: each issue's open run, and each repository's runs in merge."""

    runs: dict[tuple[str, int], OpenRun] = field(
        default_factory=dict[tuple[str, int], OpenRun]
    )
    merging: dict[str, list[MergeRun]] = field(
        default_factory=dict[str, list[MergeRun]]
    )

    def open(self, repo, issue):
        return self.runs.get((repo, issue))

    merged_runs: dict[tuple[str, int], str] = field(
        default_factory=dict[tuple[str, int], str]
    )

    def in_merge(self, repo):
        return self.merging.get(repo, [])

    def unreadable_in(self, repo):
        return []

    def saving_commit(self, repo, issue):
        return None

    def merged(self, repo, issue):
        return self.merged_runs.get((repo, issue))


NO_RUN = Saved()


class AcceptTest(unittest.TestCase):
    def test_adding_ready_to_an_issue_starts_its_run(self):
        self.assertEqual(
            accept_event("issues", delivery(), NO_RUN),
            [Accepted("start", "Example/Engine", 7)],
        )

    def test_the_added_label_decides_not_the_issue_labels(self):
        # An unrelated label added to an issue that already carries Ready does not start it again.
        payload = delivery(label="bug")
        payload["issue"]["labels"].append({"name": "Ready"})
        self.assertEqual(accept_event("issues", payload, NO_RUN), [])

    def test_other_events_actions_and_pull_requests_are_ignored(self):
        self.assertEqual(accept_event("issue_comment", delivery(), NO_RUN), [])
        self.assertEqual(
            accept_event("issues", delivery(action="unlabeled"), NO_RUN), []
        )
        self.assertEqual(
            accept_event(
                "issues",
                delivery(pull_request={"url": "https://example.test/pull/7"}),
                NO_RUN,
            ),
            [],
        )

    def test_foreman_own_label_writes_never_start_a_run(self):
        # Spec labels each child Ready as the App, and the child starts once, from the receiver's start of what its run released.
        for login in ("bookout-labs-foreman[bot]", "Bookout-Labs-Foreman[bot]"):
            with self.subTest(login=login):
                self.assertEqual(
                    accept_event(
                        "issues", {**delivery(), "sender": {"login": login}}, NO_RUN
                    ),
                    [],
                )
        # A delivery without a sender, like the blueprint's synthetic one, is decided by its label.
        payload = delivery()
        del payload["sender"]
        self.assertEqual(
            accept_event("issues", payload, NO_RUN),
            [Accepted("start", "Example/Engine", 7)],
        )

    def test_a_closed_prerequisite_no_foreman_run_owns_is_rechecked_whoever_closed_it(
        self,
    ):
        """S26: an issues closed delivery on a real issue with no open run answers recheck from the delivery alone, for any
        sender, Foreman's App included. A closed issue an open run owns, or a closed pull request, is ignored."""

        def closed(login):
            return {**delivery(action="closed"), "sender": {"login": login}}

        for login in ("octocat", "bookout-labs-foreman[bot]"):
            with self.subTest(login=login):
                self.assertEqual(
                    accept_event("issues", closed(login), NO_RUN),
                    [Accepted("recheck", "Example/Engine", 7)],
                )
        self.assertEqual(
            accept_event(
                "issues",
                closed("octocat"),
                Saved({("Example/Engine", 7): OpenRun("fixture-owner", None)}),
            ),
            [],
        )
        self.assertEqual(
            accept_event(
                "issues",
                delivery(
                    action="closed", pull_request={"url": "https://example.test/pull/7"}
                ),
                NO_RUN,
            ),
            [],
        )
        with self.assertRaises(AcceptError):
            accept_event(
                "issues",
                {"action": "closed", "repository": {"full_name": "Example/Engine"}},
                NO_RUN,
            )

    def test_the_retired_factory_label_is_ignored(self):
        self.assertEqual(accept_event("issues", delivery(label="factory"), NO_RUN), [])

    def test_a_batch_child_closing_does_not_release_its_dependents(self):
        closed = delivery(
            action="closed",
            body=f"Child details\n\n{BATCH_CHILD}",
            user={"login": BOT_LOGIN},
        )
        self.assertEqual(accept_event("issues", closed, NO_RUN), [])
        closed["issue"]["user"]["login"] = "octocat"
        self.assertEqual(
            accept_event("issues", closed, NO_RUN),
            [Accepted("recheck", "Example/Engine", 7)],
        )

    def test_a_malformed_delivery_is_rejected(self):
        for payload in ([], {"action": "labeled", "label": {"name": "Ready"}}):
            with self.subTest(payload=payload), self.assertRaises(AcceptError):
                accept_event("issues", payload, NO_RUN)
        for repository, number in (
            ("not a repo", 7),
            ("Example/Engine", 0),
            ("Example/Engine", True),
        ):
            payload = delivery()
            payload["repository"]["full_name"], payload["issue"]["number"] = (
                repository,
                number,
            )
            with (
                self.subTest(repository=repository, number=number),
                self.assertRaises(AcceptError),
            ):
                accept_event("issues", payload, NO_RUN)

    def test_a_merge_delivery_wakes_runs_in_merge_by_pull_request_number_or_by_repository(
        self,
    ):
        """A pull_request or pull_request_review delivery wakes the run in merge whose saved pull request it names, whatever its
        action, and never by the issue's number or in another repository. A finished check wakes every run in merge in its
        repository, because no run saves the commit GitHub may record it on."""
        saved = Saved(
            merging={
                "Example/Engine": [MergeRun(8, 12), MergeRun(9, 13)],
                "Other/Engine": [MergeRun(8, 12)],
            }
        )

        def wake(*issues):
            return [Accepted("wake", "Example/Engine", issue) for issue in issues]

        def pull(event, number, action="closed", repo="Example/Engine"):
            return accept_event(
                event,
                {
                    "action": action,
                    "pull_request": {"number": number},
                    "repository": {"full_name": repo},
                },
                saved,
            )

        self.assertEqual(pull("pull_request", 12), wake(8))
        self.assertEqual(pull("pull_request", 13, action="dequeued"), wake(9))
        self.assertEqual(pull("pull_request_review", 12, action="submitted"), wake(8))
        self.assertEqual(pull("pull_request", 8), [])
        self.assertEqual(pull("pull_request", 12, repo="Third/Engine"), [])
        check = {
            "check_suite": {"head_sha": "cd" * 20, "pull_requests": []},
            "repository": {"full_name": "Example/Engine"},
        }
        self.assertEqual(
            accept_event("check_suite", {"action": "completed", **check}, saved),
            wake(8, 9),
        )
        self.assertEqual(
            accept_event("check_suite", {"action": "requested", **check}, saved), []
        )
        self.assertEqual(
            accept_event(
                "status",
                {
                    "sha": "ef" * 20,
                    "state": "success",
                    "repository": {"full_name": "Example/Engine"},
                },
                saved,
            ),
            wake(8, 9),
        )
        self.assertEqual(
            accept_event(
                "status",
                {"sha": "ef" * 20, "repository": {"full_name": "Third/Engine"}},
                saved,
            ),
            [],
        )
        for event, payload in (
            (
                "pull_request",
                {"action": "closed", "repository": {"full_name": "Example/Engine"}},
            ),
            (
                "pull_request",
                {
                    "action": "closed",
                    "pull_request": {"number": 0},
                    "repository": {"full_name": "Example/Engine"},
                },
            ),
            ("status", {"sha": "ef" * 20}),
        ):
            with self.subTest(payload=payload), self.assertRaises(AcceptError):
                accept_event(event, payload, saved)

    def test_the_command_reads_the_event_header_and_json_body(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "delivery.json"
            for name, payload, line in (
                ("issues", delivery(), "start Example/Engine#7"),
                ("issues", delivery(label="bug"), "ignored"),
            ):
                path.write_text(json.dumps(payload))
                output = io.StringIO()
                with self.subTest(line=line), redirect_stdout(output):
                    self.assertEqual(main(["accept", "--event", name, str(path)]), 0)
                    self.assertEqual(output.getvalue().strip(), line)
            path.write_text("{")
            self.assertEqual(main(["accept", "--event", "issues", str(path)]), 1)


class ReplyMarkerTest(unittest.TestCase):
    prompt = HumanPrompt(
        stage="implement", question="Keep the sort order?", revision="ab" * 32
    )

    def test_an_answer_is_the_text_under_a_first_line_that_is_exactly_the_marker(self):
        marker = self.prompt.answer_marker
        for body, answer in (
            (f"{marker}\nKeep it.", "Keep it."),
            (f"  {marker}\r\nKeep it.\r\nIn place.\r\n", "Keep it.\r\nIn place."),
            (f"{marker}\ncancel", "cancel"),
            (f"{marker}\n", None),
            (f"{marker} Keep it.", None),
            (f"Re: {marker}\nKeep it.", None),
            (f"Keep it.\n{marker}", None),
        ):
            with self.subTest(body=body):
                self.assertEqual(self.prompt.answer_in(body), answer)
        self.assertIsNone(
            self.prompt.model_copy(update={"revision": None}).answer_in(
                f"{marker}\nKeep it."
            )
        )

    def test_a_foreman_escape_comment_from_the_human_after_the_merge_records_an_escape(
        self,
    ):
        """scorers.escape_input: the App's issue comment webhook delivers it to the issue's merged run, read by the first-line rule."""
        merged = Saved(merged_runs={("Example/Engine", 8): "Fixture-Owner"})
        for runs, payload, escapes in (
            (merged, comment("foreman escape\nI fixed the timeout by hand."), True),
            (merged, comment("foreman escape", login="someone-else"), False),
            (merged, comment("Fixed it by hand.\nforeman escape"), False),
            (NO_RUN, comment("foreman escape"), False),
        ):
            with self.subTest(payload=payload["comment"]):
                self.assertEqual(
                    accept_event("issue_comment", payload, runs),
                    [Accepted("escape", "Example/Engine", 8)] if escapes else [],
                )
        # An escape starts nothing else: no released dependent is started again.
        self.assertEqual(
            started_by(
                Accepted("escape", "Example/Engine", 8),
                FakeGitHub(),
                Path("missing.sqlite3"),
            ),
            [],
        )

    def test_a_comment_wakes_only_the_paused_run_it_answers_and_a_stop_wakes_any_open_run(
        self,
    ):
        """An answer wakes only the run paused on its question. A stop wakes a run that is running, waiting, halted or paused
        at a gate. A run that ended with a result other than a halt is no open run, so nothing wakes it."""
        gate, other = (
            OpenRun("Fixture-Owner", self.prompt),
            OpenRun("fixture-owner", None),
        )
        answer, stop = (
            f"{self.prompt.answer_marker}\nKeep it.",
            "foreman stop\nNo longer needed.",
        )
        for run, payload, wakes in (
            (gate, comment(answer), "answer"),
            (gate, comment(answer, action="edited"), None),
            (gate, comment(answer, login="someone-else"), None),
            (gate, comment("Keep it."), None),
            (gate, comment(f"{self.prompt.answer_marker}\n"), None),
            (gate, comment(answer, pull_request={}), None),
            (gate, comment(stop), "stop"),
            (None, comment(answer), None),
            (None, comment(stop), None),
            (other, comment(stop), "stop"),
            (other, comment(stop, action="edited"), None),
            (other, comment("foreman stop", login="someone-else"), None),
            (other, comment(answer), None),
        ):
            with self.subTest(run=run, payload=payload):
                decision = accept_event(
                    "issue_comment",
                    payload,
                    Saved({("Example/Engine", 8): run} if run else {}),
                )
                self.assertEqual(
                    decision, [Accepted("wake", "Example/Engine", 8)] if wakes else []
                )
        with self.assertRaises(AcceptError):
            accept_event(
                "issue_comment",
                {"action": "created", "issue": {"number": 8}},
                Saved({("Example/Engine", 8): gate}),
            )


class ClosedPrerequisiteTest(WakeTest):
    """S26: when a prerequisite that no Foreman run owns closes, whoever closed it, each Ready dependent is rechecked."""

    def test_each_open_dependent_of_a_closed_unowned_prerequisite_is_rechecked_and_admitted_once(
        self,
    ):
        prerequisite = self.github.create_issue(
            "Example/Engine", "Prerequisite", "Done by hand.", [], marker=""
        )
        dependent = self.github.create_issue(
            "Example/Engine", "Dependent", "Body", ["slice", "Ready"], marker=""
        )
        done = self.github.create_issue(
            "Example/Engine", "Done", "Body", ["slice", "Ready"], marker=""
        )
        self.github.closed.update({prerequisite, done})
        self.github.bodies[("Example/Engine", 8)] = slice_body(
            {
                **EMPTY_SLICE,
                "depends_on": ["Prerequisite"],
                "blocker_numbers": [prerequisite],
            }
        )
        self.github.dependencies = {
            8: [prerequisite],
            dependent: [prerequisite],
            done: [prerequisite],
        }
        closed = {
            **delivery(action="closed", number=prerequisite),
            "sender": {"login": "someone-else"},
        }
        self.assertEqual(
            self.deliver("issues", closed), f"recheck Example/Engine#{prerequisite}"
        )
        recheck = Accepted("recheck", "Example/Engine", prerequisite)
        # The receiver starts each open dependent, read from GitHub once. Admission decides each from its own Ready label.
        reads = []
        blocking = self.github.blocking
        with patch.object(
            self.github,
            "blocking",
            side_effect=lambda *args: reads.append(args) or blocking(*args),
        ):
            self.assertEqual(
                started_by(recheck, self.github, self.checkpoint),
                ["Example/Engine#8", f"Example/Engine#{dependent}"],
            )
        self.assertEqual(reads, [("Example/Engine", prerequisite)])
        code, out, result = self.command(
            ["start", "--repo", "Example/Engine", "--issue", "8"],
            [{"triage": "plan"}, {"implementation": "built"}, APPROVE],
        )
        self.assertEqual((code, result["stop"]), (0, "merged"), out)
        # The closure delivered again rechecks again, and the dependent that has a run is not started a second time.
        self.assertEqual(
            self.deliver("issues", closed), f"recheck Example/Engine#{prerequisite}"
        )
        self.assertEqual(
            self.command(["start", "--repo", "Example/Engine", "--issue", "8"])[:2],
            (0, "already started example/engine#8\n"),
        )

    def test_a_failed_dependents_read_starts_nothing(self):
        with (
            patch.object(
                self.github, "blocking", side_effect=ForgeError("gh api failed", 502)
            ),
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(
                started_by(
                    Accepted("recheck", "Example/Engine", 7),
                    self.github,
                    self.checkpoint,
                ),
                [],
            )
        self.assertIn(
            "recheck Example/Engine#7 could not read its dependents: gh api failed",
            err.getvalue(),
        )


class RevertAdmissionTest(WakeTest):
    """TR8: admission accepts a revert slice only on the Ready issue merge.revert filed for the merge commit a saved run recorded."""

    def admit_stops(self, issue):
        calls = len(self.calls)
        ended = self.walk([], issue=issue)
        self.assertEqual(
            (ended.get("halt"), ended["steps"], ended["run"].base_sha),
            ("invalid_output", ["triage.admit"], ""),
            ended.get("halt_detail"),
        )
        # It stopped before any paid call or build checkout.
        self.assertEqual(len(self.calls), calls)

    def reverted(self):
        """A merged run whose production check failed, so merge.revert filed a Ready revert issue the run recorded."""
        with patch(
            "foreman.steps.merge.run_production_check",
            return_value=(1, "The app is down."),
        ):
            reverted = self.walk(
                [{"triage": "plan"}, {"implementation": "built"}, APPROVE]
            )
        self.assertEqual(reverted["stop"], "reverted", reverted.get("halt_detail"))
        number = reverted["merge"].revert_issue
        assert number is not None
        return number, self.github.bodies["Example/Engine", number]

    def test_TR8_the_apps_revert_issue_for_the_recorded_merge_commit_is_admitted(self):
        number, _ = self.reverted()
        admitted = self.walk(
            [{"triage": "plan"}, {"implementation": "built"}, APPROVE], issue=number
        )
        self.assertEqual(admitted["stop"], "merged", admitted.get("halt_detail"))
        self.assertEqual(
            (
                (admitted["plan"].slice or {}).get("kind"),
                (admitted["plan"].slice or {}).get("merge_commit_sha"),
            ),
            ("revert", MERGE_COMMIT),
        )

    def test_TR8_any_other_issue_carrying_a_revert_slice_stops_invalid_output(self):
        number, filed = self.reverted()
        other = "f" * 40
        # A person files the same revert slice and marker.
        self.github.bodies["Example/Engine", 9] = filed
        self.admit_stops(9)
        # The App filed one whose marker matches no recorded revert.
        item = StoredSlice.model_validate(
            {**load_stored_slice(filed).model_dump(), "merge_commit_sha": other}
        )
        unrecorded = self.github.create_issue(
            "Example/Engine",
            item.title,
            "Revert.",
            ["slice", "Ready"],
            marker=merge_marker("revert", "Example/Engine", other),
            child=item,
        )
        self.admit_stops(unrecorded)
        # The recorded revert issue, whose merge_commit_sha is not that run's merge commit.
        self.github.bodies["Example/Engine", number] = filed.replace(
            MERGE_COMMIT, other
        )
        self.admit_stops(number)

    def test_TR8_the_recorded_revert_issue_stops_invalid_output_when_a_person_filed_it(
        self,
    ):
        number, _ = self.reverted()
        load_issue = self.github.load_issue
        with patch.object(
            self.github,
            "load_issue",
            side_effect=lambda repo, issue, **kwargs: {
                **load_issue(repo, issue, **kwargs),
                "author": "octocat",
            },
        ):
            self.admit_stops(number)


class ReplacementCheckoutTest(PublicationFixture):
    def test_ready_after_cancelling_a_dirty_halted_run_prepares_a_clean_checkout(self):
        self.set_contract("test \"$(cat items.txt)\" != 'cancelled edit'")
        (self.checkout / "items.txt").write_text("base\n")
        self.git("add", "items.txt")
        self.git("commit", "-m", "Track the file the builder will edit")
        self.git("push", "origin", self.base)
        self.doctor_passed()
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FOREMAN_APP_ID": "1",
                    "XDG_STATE_HOME": str(self.checkpoint.parent / "state"),
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"url.{self.remote}.insteadOf",
                    "GIT_CONFIG_VALUE_0": f"https://github.com/{REPO}",
                },
            )
        )
        self.enterContext(
            patch(
                "foreman.cli.credentials.environment",
                return_value={**os.environ, "GH_TOKEN": "synthetic"},
            )
        )
        self.enterContext(
            patch("foreman.github.credentials.token", return_value="synthetic")
        )
        self.enterContext(patch("foreman.workspace.validate_remote", return_value=[]))

        results = []

        def run(command, builder=None):
            def worker(args, cwd, env):
                reply = checker_reply(args)
                if reply is None:
                    if "TriageOutput" in " ".join(args):
                        reply = {"triage": "plan"}
                    else:
                        self.assertIsNotNone(builder)
                        reply = builder(cwd)
                return worker_reply(args, reply)

            with (
                redirect_stdout(io.StringIO()) as out,
                redirect_stderr(io.StringIO()) as err,
            ):
                main(
                    [command, "--repo", REPO, "--issue", "8"],
                    checkpoint=self.checkpoint,
                    report=results.append,
                    worker_runner=worker,
                )
            self.assertTrue(results, out.getvalue() + err.getvalue())
            return results.pop()

        def edit(cwd):
            (cwd / "items.txt").write_text("cancelled edit\n")
            return {"implementation": "edited"}

        halted = run("start", edit)
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("failed_check_cap", "implement.edit"),
            halted.get("halt_detail"),
        )
        old_checkout = Path(halted["run"].workspace)
        self.assertEqual((old_checkout / "items.txt").read_text(), "cancelled edit\n")
        self.comments.append("foreman stop")
        self.comment_times["foreman stop"] = "2026-11-28T00:00:01Z"
        self.assertEqual(run("wake")["stop"], "cancelled")
        self.assertIn("Done", self.labels)

        head = self.advance_origin()
        self.labels.append("Ready")
        self.ready_at = "2026-11-28T00:00:02Z"
        self.ready_id += 1

        def ask(cwd):
            self.assertEqual((cwd / "items.txt").read_text(), "base\n")
            return {"implementation": "prepared", "human_question": "Keep this order?"}

        with patch(
            "foreman.delivery.uuid4", return_value=SimpleNamespace(hex="f" * 32)
        ):
            replacement = run("start", ask)
        self.assertEqual(
            (replacement["stop"], replacement["run"].base_sha),
            ("needs_human", head),
            replacement.get("halt_detail"),
        )
        self.assertNotEqual(replacement["run"].workspace, str(old_checkout))
        self.assertNotEqual(replacement["work"].branch, halted["work"].branch)
        self.assertEqual((old_checkout / "items.txt").read_text(), "cancelled edit\n")


class AnswerWakeTest(WakeTest):
    """The App's issue comment webhook wakes a run paused at a gate on its reply marker, and any open run on a stop
    (rules.gates.continuation). The wake is no start, so it runs no doctor and keeps the login and caps the start saved."""

    def test_an_answer_continues_the_paused_run_once_and_nothing_else_wakes_it(self):
        """TR14: a run paused at implement's gate. The saved login's comment whose first line is the reply marker is delivered
        twice and then edited. On a second paused run, Ready is added, another login posts the marker and the saved login
        posts a comment without it. Only the first delivery wakes a run, and it continues at edit without doctor."""
        question = "Keep the sort order?"
        paused = self.walk(
            [
                {"triage": "plan"},
                {"implementation": "built", "human_question": question},
            ]
        )
        self.assertEqual(paused["stop"], "needs_human")
        reads = list(self.github.variable_reads)
        self.github.settings.update(
            {"FOREMAN_HUMAN_LOGIN": "someone-else", "FOREMAN_MAX_BUDGET_USD": "4.5o"}
        )
        self.github.answer(self.question, "Keep it.")
        answer = self.github.rulings[-1].body
        self.assertEqual(
            self.deliver("issue_comment", comment(answer)), "wake Example/Engine#8"
        )
        code, _, woken = self.command(
            ["wake", "--repo", "Example/Engine", "--issue", "8"],
            [{"implementation": "built"}, APPROVE],
        )
        self.assertEqual(
            (code, woken["stop"], woken["human_answers"]), (0, "merged", ["Keep it."])
        )
        self.assertEqual(woken["plan"].human_qa[-1]["stage"], "implement")
        self.assertEqual(
            woken["steps"][len(paused["steps"]) :][:2],
            ["implement.mutate", "implement.commit"],
        )
        # A start would stop not_ready on the cap that won't parse. Only merge.arm reads a variable, its merge hold.
        self.assertEqual(
            (woken["start"].human_login, woken["start"].max_budget_usd),
            ("fixture-owner", "3"),
        )
        self.assertEqual(self.github.variable_reads, [*reads, "Example/Engine"])
        merged = len(self.github.merge_calls)
        self.assertEqual(self.deliver("issue_comment", comment(answer)), "ignored")
        self.assertEqual(
            self.deliver(
                "issue_comment", comment(answer + "\nIn place.", action="edited")
            ),
            "ignored",
        )
        self.assertEqual(
            self.command(["wake", "--repo", "Example/Engine", "--issue", "8"])[:2],
            (0, "not waiting example/engine#8\n"),
        )
        self.assertEqual(len(self.github.merge_calls), merged)

        self.checkpoint, self.github = self.cwd.parent / "second.sqlite3", FakeGitHub()
        self.assertEqual(
            self.walk(
                [
                    {"triage": "plan"},
                    {"implementation": "built", "human_question": question},
                ]
            )["stop"],
            "needs_human",
        )
        reads, writes, calls = (
            list(self.github.variable_reads),
            list(self.github.status_writes),
            len(self.calls),
        )
        ready = {
            "action": "labeled",
            "label": {"name": "Ready"},
            "issue": {"number": 8},
            "repository": {"full_name": "Example/Engine"},
        }
        self.assertEqual(self.deliver("issues", ready), "start Example/Engine#8")
        self.assertEqual(
            self.command(["start", "--repo", "Example/Engine", "--issue", "8"])[:2],
            (0, "already started example/engine#8\n"),
        )
        self.github.answer(self.question, "Keep it.", login="someone-else")
        self.assertEqual(
            self.deliver(
                "issue_comment",
                comment(self.github.rulings[-1].body, login="someone-else"),
            ),
            "ignored",
        )
        self.github.ruling("Keep it.")
        self.assertEqual(self.deliver("issue_comment", comment("Keep it.")), "ignored")
        self.github.answer(self.question, "Keep it.")
        self.assertEqual(
            self.deliver(
                "issue_comment", comment(self.github.rulings[-1].body, action="edited")
            ),
            "ignored",
        )
        self.assertEqual(
            (self.github.variable_reads, self.github.status_writes, len(self.calls)),
            (reads, writes, calls),
        )

    def test_a_resumed_run_keeps_its_branch(self):
        """A run paused at implement's gate keeps its branch when its answer resumes it, and through the review's repair round,
        which prepares a new attempt on it."""
        paused = self.walk(
            [
                {"triage": "plan"},
                {"implementation": "built", "human_question": "Keep the sort order?"},
            ]
        )
        self.assertEqual(
            (paused["stop"], paused["work"].branch), ("needs_human", BRANCH)
        )
        self.github.answer(self.question, "Keep it.")
        self.assertEqual(
            self.deliver("issue_comment", comment(self.github.rulings[-1].body)),
            "wake Example/Engine#8",
        )
        with patch(
            "foreman.delivery.uuid4", return_value=SimpleNamespace(hex="e" * 32)
        ):
            _, _, woken = self.command(
                ["wake", "--repo", "Example/Engine", "--issue", "8"],
                [
                    {"implementation": "built"},
                    {**APPROVE, "findings": [FINDING]},
                    {"implementation": "built"},
                    APPROVE,
                ],
            )
        self.assertEqual(woken["steps"].count("implement.prepare"), 2)
        self.assertEqual(
            (woken["stop"], woken["work"].branch, list(self.github.opened)),
            ("merged", BRANCH, [BRANCH]),
        )
        self.assertEqual(self.github.merge_calls[-1][2], BRANCH)

    def test_an_answer_to_an_older_schema_checkpoint_is_refused_with_the_schema_error(
        self,
    ):
        """A run paused by an older release has no saved login to match, so accept reports the checkpoint's schema and wakes nothing."""
        self.assertEqual(
            self.walk(
                [
                    {"triage": "plan"},
                    {
                        "implementation": "built",
                        "human_question": "Keep the sort order?",
                    },
                ]
            )["stop"],
            "needs_human",
        )
        with SqliteSaver.from_conn_string(str(self.checkpoint)) as saver:
            saver.serde = checkpoint_serializer()
            saved = saver.get_tuple({"configurable": {"thread_id": "example/engine#8"}})
            channels = saved.checkpoint["channel_values"]
            channels["schema_version"] = SCHEMA_VERSION - 1
            del channels["start"]
            saver.put(saved.config, saved.checkpoint, saved.metadata, {})
        self.github.answer(self.question, "Keep it.")
        path = self.cwd / "delivery.json"
        path.write_text(json.dumps(comment(self.github.rulings[-1].body)))
        with (
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            code = main(
                ["accept", "--event", "issue_comment", str(path)],
                checkpoint=self.checkpoint,
            )
        self.assertEqual((code, out.getvalue()), (1, ""))
        self.assertEqual(
            err.getvalue().strip(), refusal("example/engine#8", SCHEMA_VERSION - 1)
        )

    def test_a_stop_wakes_a_run_waiting_on_the_merge_queue_which_leaves_the_queue_and_ends_cancelled(
        self,
    ):
        """TR15, run 2: a stop under the saved login wakes a run waiting on the merge queue with its PR open. The wake removes
        the PR from the queue, then closes it with the cancellation, ends the run cancelled and calls no worker. Another
        login's stop, and a comment that is not a stop, wake nothing."""
        self.github.queue_merges = False
        self.assertEqual(
            self.walk([{"triage": "plan"}, {"implementation": "built"}, APPROVE])[
                "stop"
            ],
            "merge_pending",
        )
        reads, calls, log = (
            list(self.github.variable_reads),
            len(self.calls),
            self.github_log(),
        )
        self.assertEqual(
            self.deliver(
                "issue_comment", comment("foreman stop", login="someone-else")
            ),
            "ignored",
        )
        self.assertEqual(
            self.deliver("issue_comment", comment("Please stop soon.")), "ignored"
        )
        self.github.ruling("foreman stop")
        self.assertEqual(
            self.deliver("issue_comment", comment("foreman stop")),
            "wake Example/Engine#8",
        )
        code, _, stopped = self.wake()
        self.assertEqual(
            (stopped["stop"], self.github.pr_closes, len(self.calls)),
            ("cancelled", [("Example/Engine", 12, CANCELLATION)], calls),
        )
        self.assertEqual(
            log, ["read PR", "read issue", "dequeue", "comment", "close", "read PR"]
        )
        self.assertEqual(self.github.variable_reads, reads)
        self.assertEqual(
            self.deliver("issue_comment", comment("foreman stop")), "ignored"
        )

    def test_a_wake_never_starts_a_run(self):
        """A wake for an issue with no checkpoint starts nothing. Only Ready starts a run."""
        reads, writes = (
            list(self.github.variable_reads),
            list(self.github.status_writes),
        )
        self.assertEqual(
            self.command(["wake", "--repo", "Example/Engine", "--issue", "8"])[:2],
            (0, "not waiting example/engine#8\n"),
        )
        self.assertEqual(
            (self.github.variable_reads, self.github.status_writes, self.calls),
            (reads, writes, []),
        )
        self.assertFalse(self.checkpoint.exists())

    def test_a_wake_never_resumes_a_halted_run(self):
        """A wake that finds the run halted, as when an earlier wake continued it, reads the issue for a stop and resumes
        nothing when it finds none. Only Ready resumes it."""
        self.github.hold = "Holding merges."
        self.assertEqual(
            self.walk([{"triage": "plan"}, {"implementation": "built"}, APPROVE])[
                "stop"
            ],
            "merge_held",
        )
        reads, writes, calls, arms = (
            list(self.github.variable_reads),
            list(self.github.status_writes),
            len(self.calls),
            len(self.github.merge_calls),
        )
        code, _, held = self.wake()
        self.assertEqual((code, held["stop"]), (75, "merge_held"))
        self.assertEqual(
            (
                self.github.variable_reads,
                self.github.status_writes,
                len(self.calls),
                len(self.github.merge_calls),
            ),
            (reads, writes, calls, arms),
        )

    def test_a_stop_wakes_a_gate_paused_or_halted_run_and_ends_it_cancelled(self):
        """TR15: a run paused at implement's gate with its PR open, and one halted at its verify cap with its PR open. Each stop
        comment wakes its run, which ends cancelled and closes its PR with no worker call. The halted run resumes no step, and
        Ready added after it admits a new run at triage, which builds on a branch of its own and publishes a new PR, and the
        cancelled run's closed PR and branch are unchanged. The run waiting on the merge queue has its own test above, and the
        run halted worker_unavailable is the next test."""
        built = {"implementation": "built"}
        asked = self.walk(
            [
                {"triage": "plan"},
                built,
                {**APPROVE, "findings": [FINDING]},
                {**built, "human_question": "Keep the sort order?"},
            ]
        )
        self.assertEqual(
            (asked["stop"], self.github.opened[BRANCH].state), ("needs_human", "OPEN")
        )
        self.checkpoint, gate = self.cwd.parent / "halted.sqlite3", self.github
        self.github = FakeGitHub()
        halted = self.capped()
        calls = len(self.calls)
        for checkpoint, github, stage in (
            (self.cwd.parent / "runs.sqlite3", gate, "implement"),
            (self.checkpoint, self.github, "verify"),
        ):
            with self.subTest(stage):
                self.checkpoint, self.github = checkpoint, github
                self.github.ruling("foreman stop")
                self.assertEqual(
                    self.deliver("issue_comment", comment("foreman stop")),
                    "wake Example/Engine#8",
                )
                _, _, stopped = self.wake()
                self.assertEqual(
                    (stopped["stop"], stopped.get("halt"), self.github.pr_closes),
                    ("cancelled", None, [("Example/Engine", 12, CANCELLATION)]),
                )
                self.assertEqual(
                    stopped["steps"][-1],
                    halted["steps"][-1] if stage == "verify" else "implement.edit",
                )
                self.assertTrue(shows(self.github, "Example/Engine", 8, "Done"))
        self.assertEqual(len(self.calls), calls)
        cancelled = (self.github.opened[BRANCH], self.github.branches[BRANCH])
        self.github.ready_again(8)
        ready = {
            "action": "labeled",
            "label": {"name": "Ready"},
            "issue": {"number": 8},
            "repository": {"full_name": "Example/Engine"},
        }
        self.assertEqual(self.deliver("issues", ready), "start Example/Engine#8")
        with patch(
            "foreman.delivery.uuid4", return_value=SimpleNamespace(hex="f" * 32)
        ):
            _, _, again = self.command(
                ["start", "--repo", "Example/Engine", "--issue", "8"],
                [{"triage": "plan"}, built, APPROVE],
            )
        # The earlier stops are older than the new Ready, so the new run is admitted and goes on past its stage entries.
        self.assertEqual(
            (
                again["steps"][0],
                bool(again["run"].base_sha),
                "implement.publish" in again["steps"],
            ),
            ("triage.admit", True, True),
        )
        self.assertNotIn(again["stop"], ("cancelled", "publish_failed", "git_failed"))
        branch = again["work"].branch
        self.assertEqual(branch, "8-list-items-once-ffffffff")
        self.assertEqual(
            (self.github.opened[branch].state, self.github.branches[branch]),
            ("OPEN", again["work"].head_sha),
        )
        self.assertEqual(
            (self.github.opened[BRANCH], self.github.branches[BRANCH]), cancelled
        )
        self.assertEqual(cancelled[0].state, "CLOSED")

    def test_a_stop_ends_a_worker_unavailable_run_cancelled(self):
        """TR15: a run halted worker_unavailable with its PR open, because every builder is out of quota for the review's
        repair. The stop's wake ends it cancelled and closes its PR, with no worker call, and the run resumes no step."""
        built, reply, builds = {"implementation": "built"}, FakeWorkspace.reply, []

        def out_on_repair(workspace, args, output):
            if "implementation" in output:
                builds.append(True)
                if len(builds) > 1:
                    return priced_quota(args)
            return reply(workspace, args, output)

        with patch.object(FakeWorkspace, "reply", out_on_repair):
            halted = self.walk(
                [
                    {"triage": "plan"},
                    built,
                    {**APPROVE, "findings": [FINDING]},
                    *[built] * 4,
                ]
            )
        self.assertEqual(
            (halted["halt"], self.github.opened[BRANCH].state),
            ("worker_unavailable", "OPEN"),
        )
        calls = len(self.calls)
        self.github.ruling("foreman stop")
        self.assertEqual(
            self.deliver("issue_comment", comment("foreman stop")),
            "wake Example/Engine#8",
        )
        _, _, stopped = self.wake()
        self.assertEqual(
            (stopped["stop"], stopped.get("halt"), self.github.pr_closes),
            ("cancelled", None, [("Example/Engine", 12, CANCELLATION)]),
        )
        self.assertEqual(
            (stopped["steps"][-1], len(self.calls)), ("implement.edit", calls)
        )
        self.assertTrue(shows(self.github, "Example/Engine", 8, "Done"))

    def test_a_stop_that_ends_the_run_ends_the_wake(self):
        """A stop that ends a gate-paused run cancelled ends the wake there. The resumed run's identity is not checked again,
        so a checkout whose origin no longer matches cannot replace the cancelled result."""
        built = {"implementation": "built"}
        self.walk(
            [
                {"triage": "plan"},
                built,
                {**APPROVE, "findings": [FINDING]},
                {**built, "human_question": "Keep the sort order?"},
            ]
        )
        self.github.ruling("foreman stop")
        with patch.object(
            FakeWorkspace,
            "validate_origin",
            side_effect=WorkspaceError("The checkout's origin moved."),
        ):
            _, _, stopped = self.wake()
        self.assertEqual(
            (stopped["stop"], self.github.pr_closes),
            ("cancelled", [("Example/Engine", 12, CANCELLATION)]),
        )
        self.assertTrue(shows(self.github, "Example/Engine", 8, "Done"))
        self.assertEqual(self.wake()[:2], (0, "not waiting example/engine#8\n"))

    def test_a_wake_resumes_no_run_whose_process_died_and_a_stop_ends_it(self):
        """A run whose process died during the builder's call is not waiting, paused or halted. A wake that finds no stop
        resumes nothing and writes nothing, and the stop's wake ends the run cancelled with no worker call."""
        reply = FakeWorkspace.reply

        def killed(workspace, args, output):
            if "implementation" in output:
                raise RuntimeError("Foreman's process was killed.")
            return reply(workspace, args, output)

        with (
            patch.object(FakeWorkspace, "reply", killed),
            self.assertRaisesRegex(RuntimeError, "killed"),
        ):
            self.walk([{"triage": "plan"}, {"implementation": "built"}])
        calls, writes = len(self.calls), list(self.github.status_writes)
        _, _, unchanged = self.wake()
        self.assertEqual(
            (unchanged["stop"], len(self.calls), self.github.status_writes),
            ("", calls, writes),
        )
        self.github.ruling("foreman stop")
        self.assertEqual(
            self.deliver("issue_comment", comment("foreman stop")),
            "wake Example/Engine#8",
        )
        _, _, stopped = self.wake()
        self.assertEqual((stopped["stop"], len(self.calls)), ("cancelled", calls))
        self.assertTrue(shows(self.github, "Example/Engine", 8, "Done"))

    def test_ready_after_a_run_ended_otherwise_than_cancelled_starts_nothing(self):
        """Only a run that ended cancelled is replaced when Ready is added again (intake.policy). Ready added to an answered
        question prints already started and calls no worker."""
        self.github = FakeGitHub(["Ready"])
        self.assertEqual(
            self.walk([{"triage": "question"}, {"research": "Yes, it sorts."}])["stop"],
            "answered",
        )
        calls = len(self.calls)
        self.github.ready_again(8)
        self.assertEqual(
            self.command(["start", "--repo", "Example/Engine", "--issue", "8"])[:2],
            (0, "already started example/engine#8\n"),
        )
        self.assertEqual(len(self.calls), calls)


SECRET = b"synthetic webhook secret"


class ReceiverNotificationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(
            patch.dict(os.environ, {"FOREMAN_NOTIFY_CMD": 'notify "issue status"'})
        )

    def test_unexpected_start_and_wake_exits_notify(self):
        for action in ("start", "wake"):
            for code in (1, 2, -9):
                with (
                    self.subTest(action=action, code=code),
                    patch("foreman.status.subprocess.run") as notify,
                ):
                    run_answer(
                        Accepted(action, "Example/Engine", 7),
                        Mock(return_value=code),
                        lambda _: [],
                        Mock(),
                    )
                    notify.assert_called_once()
                    kwargs = notify.call_args.kwargs
                    self.assertEqual(
                        notify.call_args.args, (["notify", "issue status"],)
                    )
                    self.assertEqual(kwargs["encoding"], "utf-8")
                    self.assertEqual(
                        json.loads(kwargs["input"]),
                        {
                            "repo": "Example/Engine",
                            "issue": 7,
                            "url": "https://github.com/Example/Engine/issues/7",
                            "label": "Stopped",
                            "text": (
                                f"Foreman {action} exited unexpectedly with code {code}. "
                                "Check the receiver log on the Foreman host; the GitHub issue label was not updated by this notice."
                            ),
                            "facts": [f"Action: {action}", f"Exit code: {code}"],
                            "ready_event_id": None,
                            "halt": None,
                        },
                    )

    def test_expected_exits_escape_and_recheck_skip_notification(self):
        cases = [(action, code) for action in ("start", "wake") for code in (0, 3, 75)]
        for action, code in [*cases, ("escape", 1), ("recheck", 1)]:
            with (
                self.subTest(action=action, code=code),
                patch("foreman.status.subprocess.run") as notify,
            ):
                command = Mock(return_value=code)
                run_answer(
                    Accepted(action, "Example/Engine", 7), command, lambda _: [], Mock()
                )
                notify.assert_not_called()
                if action == "recheck":
                    command.assert_not_called()

    def test_notification_failure_or_timeout_still_starts_released_dependents(self):
        answer = Accepted("wake", "Example/Engine", 7)
        for error in (None, subprocess.TimeoutExpired("notify", 15)):
            with (
                self.subTest(error=error),
                patch(
                    "foreman.status.subprocess.run",
                    side_effect=error,
                    return_value=subprocess.CompletedProcess(["notify"], 7),
                ) as notify,
            ):
                dependent_command = Mock(return_value=0)
                run_answer(
                    answer,
                    lambda _: 1,
                    lambda released: ["Example/Engine#8"] if released == answer else [],
                    dependent_command,
                )
                notify.assert_called_once()
                self.assertIs(notify.call_args.kwargs["check"], False)
                dependent_command.assert_called_once_with(
                    ["start", "--repo", "Example/Engine", "--issue", "8"]
                )

    def test_unset_and_blank_commands_disable_receiver_notification(self):
        answer = Accepted("start", "Example/Engine", 7)
        for command in (None, " \t"):
            with (
                self.subTest(command=command),
                patch.dict(os.environ),
                patch("foreman.status.subprocess.run") as notify,
            ):
                if command is None:
                    os.environ.pop("FOREMAN_NOTIFY_CMD", None)
                else:
                    os.environ["FOREMAN_NOTIFY_CMD"] = command
                run_answer(answer, lambda _: 1, lambda _: [], Mock())
                notify.assert_not_called()


class ReceiverTest(unittest.TestCase):
    """The receiver verifies each delivery's signature, hands its body unchanged to accept and runs the one answer accept gives."""

    prompt = HumanPrompt(
        stage="implement", question="Keep the sort order?", revision="ab" * 32
    )

    def setUp(self):
        self.commands, self.exits, self.released = [], {}, {}
        # Entered first so it is restored last, after closing the server has joined every handler.
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.saved = Saved(
            {("Example/Engine", 8): OpenRun("fixture-owner", self.prompt)}
        )
        server = listener(
            ("127.0.0.1", 0),
            SECRET,
            self.saved,
            lambda args: self.command(args),
            lambda answer: self.released.get(
                (answer.action, answer.repo, answer.issue), []
            ),
            FakeGitHub(),
        )
        self.enterContext(server)
        serving = threading.Thread(target=server.serve_forever)
        serving.start()
        self.addCleanup(serving.join)
        self.addCleanup(server.shutdown)
        self.port = server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/"

    def command(self, args):
        self.commands.append(args)
        # A run's output carries the target repository's check output, which may print anything.
        print("check: start Attacker/Repo#99")
        return self.exits.get(tuple(args), 0)

    def post(self, event, payload, secret=SECRET, *, wait=True):
        body = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        request = Request(
            self.url,
            body,
            {
                "X-GitHub-Event": event,
                "X-GitHub-Delivery": "d-1",
                "X-Hub-Signature-256": signature,
            },
        )
        try:
            with urlopen(request, timeout=3) as response:
                reply = response.status, response.read().decode().strip()
        except HTTPError as exc:
            reply = exc.code, exc.read().decode().strip()
        while wait and (
            runs := [
                thread
                for thread in threading.enumerate()
                if thread.name.startswith("foreman ")
            ]
        ):
            for run in runs:
                run.join()
        return reply

    def test_identical_signed_wakes_coalesce_while_each_run_is_in_flight(self):
        repo = "Example/Engine"
        self.saved.merging[repo] = [MergeRun(8, 12), MergeRun(9, 13)]
        entered = {8: threading.Event(), 9: threading.Event()}
        release = threading.Event()
        self.addCleanup(release.set)
        command = self.command

        def waiting(args):
            code = command(args)
            if "--merged-pr" not in args:
                entered[int(args[4])].set()
                release.wait(5)
            return code

        self.command = waiting
        check = {
            "action": "completed",
            "check_suite": {"head_sha": "a" * 40},
            "repository": {"full_name": repo},
        }
        closed = {
            "action": "closed",
            "pull_request": {"number": 12, "merged": True},
            "repository": {"full_name": repo},
        }
        try:
            self.assertEqual(self.post("check_suite", check, wait=False)[0], 202)
            self.assertTrue(all(event.wait(3) for event in entered.values()))
            self.assertEqual(self.post("check_suite", check, wait=False)[0], 202)
            self.assertEqual(self.post("pull_request", closed, wait=False)[0], 202)
        finally:
            release.set()
        for thread in threading.enumerate():
            if thread.name.startswith("foreman wake "):
                thread.join(3)
        self.assertCountEqual(
            self.commands,
            [
                ["wake", "--repo", repo, "--issue", "8"],
                ["wake", "--repo", repo, "--issue", "9"],
                ["wake", "--repo", repo, "--issue", "8", "--merged-pr", "12"],
            ],
        )
        self.assertEqual(self.post("check_suite", check)[0], 202)
        self.assertEqual(len(self.commands), 5)

    def started(self):
        return sorted(f"{args[0]} {args[2]}#{args[4]}" for args in self.commands)

    def test_only_a_signed_delivery_reaches_accept_and_only_its_answer_runs(self):
        """TR19: four deliveries with a valid signature: a comment on a pull request, a comment under another login on an issue
        whose run is paused, a check_suite completed in a repository where no run is in merge, and a Ready label event. A fifth delivery has a
        bad signature. The receiver hands the first four to accept unchanged. The first three are ignored: no model is called,
        no session starts and nothing is written to GitHub. The fourth starts a run. The fifth is refused before accept."""
        answer = f"{self.prompt.answer_marker}\nKeep it."
        deliveries = [
            (
                "issue_comment",
                comment(
                    "Looks good.", pull_request={"url": "https://example.test/pull/12"}
                ),
            ),
            ("issue_comment", comment(answer, login="someone-else")),
            (
                "check_suite",
                {
                    "action": "completed",
                    "check_suite": {"head_sha": "cd" * 20, "pull_requests": []},
                    "repository": {"full_name": "Example/Engine"},
                },
            ),
            ("issues", delivery()),
        ]
        with patch("foreman.receiver.accept_event", wraps=accept_event) as accept:
            replies = [self.post(event, payload) for event, payload in deliveries]
            self.assertEqual(
                replies, [(202, "ignored")] * 3 + [(202, "start Example/Engine#7")]
            )
            self.assertEqual(
                [(call.args[0], call.args[1]) for call in accept.call_args_list],
                deliveries,
            )
            self.assertEqual(
                self.commands, [["start", "--repo", "Example/Engine", "--issue", "7"]]
            )
            self.assertEqual(
                self.post("issues", delivery(), secret=b"another secret"),
                (401, "refused bad signature"),
            )
            self.assertEqual(accept.call_count, 4)
        self.assertEqual(len(self.commands), 1)

    def test_a_delivery_without_a_signature_or_with_a_malformed_body_is_refused(self):
        request = Request(self.url, b"{}", {"X-GitHub-Event": "issues"})
        with self.assertRaises(HTTPError) as unsigned:
            urlopen(request)
        self.assertEqual(unsigned.exception.code, 401)
        self.assertEqual(
            self.post("issues", {"action": "labeled", "label": {"name": "Ready"}})[0],
            400,
        )
        self.assertEqual(self.commands, [])

    def test_a_stalled_connection_delays_no_signed_delivery(self):
        with socket.create_connection(("127.0.0.1", self.port)) as stalled:
            stalled.sendall(
                b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\n"
            )
            self.assertEqual(
                self.post("issues", delivery()), (202, "start Example/Engine#7")
            )

    def test_a_body_over_githubs_cap_is_refused_before_it_is_read(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sender:
            sender.sendall(
                f"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: {MAX_BODY + 1}\r\n\r\n".encode()
            )
            self.assertTrue(sender.recv(64).startswith(b"HTTP/1.0 413"))
        self.assertEqual(self.commands, [])

    def test_each_released_issue_starts_on_its_own_from_the_checkpoint_and_never_from_run_output(
        self,
    ):
        """A replayed wake prints not waiting, and the receiver still starts what the run's checkpoint saved as released."""
        self.released = {
            ("wake", "Example/Engine", 8): ["Example/Engine#9", "Example/Other#3"],
            ("start", "Example/Engine", 9): ["Example/Engine#10"],
        }
        self.assertEqual(
            self.post(
                "issue_comment", comment(f"{self.prompt.answer_marker}\nKeep it.")
            ),
            (202, "wake Example/Engine#8"),
        )
        self.assertEqual(
            self.started(),
            [
                "start Example/Engine#10",
                "start Example/Engine#9",
                "start Example/Other#3",
                "wake Example/Engine#8",
            ],
        )
        self.assertNotIn("start Attacker/Repo#99", self.started())

    def test_a_recheck_runs_no_command_and_starts_each_open_dependent_of_the_closed_issue(
        self,
    ):
        """S26: a closed prerequisite that no run owns starts each dependent through its own start, which admission decides."""
        self.released = {
            ("recheck", "Example/Engine", 7): ["Example/Engine#9", "Example/Engine#10"]
        }
        self.assertEqual(
            self.post("issues", delivery(action="closed")),
            (202, "recheck Example/Engine#7"),
        )
        self.assertEqual(
            self.started(), ["start Example/Engine#10", "start Example/Engine#9"]
        )

    def test_a_run_that_exits_non_zero_is_reported(self):
        self.exits = {("start", "--repo", "Example/Engine", "--issue", "7"): 1}
        self.post("issues", delivery())
        self.assertIn("start Example/Engine#7 exited 1\n", self.stdout.getvalue())


class WebhookSecretTest(unittest.TestCase):
    def receive(self, path):
        with (
            patch.dict(os.environ, {"FOREMAN_WEBHOOK_SECRET_PATH": str(path)}),
            redirect_stderr(io.StringIO()) as err,
        ):
            code = main(["receive", "--port", "0"])
        return code, err.getvalue()

    def test_the_receiver_needs_an_owner_only_secret_and_never_shows_it(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "webhook-secret"
            self.assertEqual(self.receive(path)[0], 1)
            path.write_bytes(SECRET + b"\n")
            path.chmod(0o640)
            code, err = self.receive(path)
            self.assertEqual(code, 1)
            self.assertIn("owner-only", err)
            self.assertNotIn(SECRET.decode(), err)
            path.write_bytes(b"\n")
            path.chmod(0o600)
            self.assertIn("is empty", self.receive(path)[1])


if __name__ == "__main__":
    unittest.main()
