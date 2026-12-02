from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from foreman.container import ContainerUnavailable
from foreman.replay_rig import ReplayRig
from foreman.stage_output import spec_digest
from foreman.synthetic_replay import Observation, Outcome, ReplayIdentity, compare
from foreman.workspace import LiveWorkspace


ROOT = Path(__file__).resolve().parents[1]
SKILL = ".claude/skills/verify-foreman-tools/SKILL.md"
ADAPTER = ".claude/skills/verify-foreman-tools/replay.py"
FIXTURE = ".foreman/replay-fixture.json"
START = ".foreman/replay-starting-state.json"


@dataclass
class Row:
    step: str
    occurrence: int = 1
    stage: str = "implement"
    inputs: dict | None = None
    result: str = "ok"
    saved_fields: dict | None = None
    effects: dict | None = None
    next_step: str | None = None
    stand_in: Outcome | None = None

    def __post_init__(self):
        self.inputs = self.inputs or {}
        self.saved_fields = self.saved_fields or {}
        self.effects = self.effects or {}


@dataclass
class Trace:
    rows: list
    final_result: str = "ok"


def actual(row, **changes):
    return (
        Observation(
            row=(row.stage, row.step, row.occurrence),
            inputs=row.inputs,
            result=row.result,
            saved_fields=row.saved_fields,
            effects=row.effects,
            next_step=row.next_step,
            causes={},
        )
        .model_copy(update=changes)
        .model_dump(mode="json")
    )


class ReplayTests(TestCase):
    identity = ReplayIdentity(
        admission="issue:7",
        head="head",
        trace="trace",
        fixture="fixture",
        starting_state="state",
        mode="diagnostic",
    )

    def drive(self, rows, replies, *, unaided=False):
        sequence = iter(replies)
        replacements = []

        def exchange(operation, payload):
            reply = next(sequence)
            if operation == "replace":
                replacements.append(payload)
                self.assertIn("residual_effects", reply)
            return json.dumps(reply).encode()

        identity = (
            self.identity.model_copy(update={"mode": "unaided"})
            if unaided
            else self.identity
        )
        return compare(identity, Trace(rows), exchange), replacements

    def test_tw6_typed_values_and_independent_failures(self):
        first = Row(
            "prepare",
            saved_fields={"prose": {"$type": "string"}, "empty": []},
            stand_in=Outcome(
                result="ok", saved_fields={"prose": "drawn", "empty": []}, effects={}
            ),
        )
        independent = Row("check", inputs={"count": 0})
        prose = Row(
            "commit",
            saved_fields={"note": {"state": "saved", "body": {"$type": "string"}}},
        )
        literal = Row("publish", saved_fields={"exact": "approved", "counter": 1})
        report, replacements = self.drive(
            [first, independent, prose, literal],
            [
                actual(
                    first,
                    saved_fields={"prose": "observed", "empty": [], "absent": None},
                ),
                {"next_step": None, "residual_effects": {}},
                actual(independent, result="wrong"),
                actual(
                    prose,
                    saved_fields={"note": {"state": "saved", "body": "variable copy"}},
                ),
                actual(literal, saved_fields={"exact": "changed", "counter": True}),
                {"final_result": "ok"},
            ],
        )
        self.assertEqual(
            [
                (failure.row[1], failure.kind, failure.differences)
                for failure in report.failures
            ],
            [
                ("prepare", "first", ["saved_fields.absent"]),
                ("check", "first", ["result"]),
                ("publish", "first", ["saved_fields.counter", "saved_fields.exact"]),
            ],
        )
        self.assertEqual(replacements[0].outcome, first.stand_in)
        self.assertFalse(report.passed)

    def test_tw7_residual_effect_missing_successor_and_independent_row(self):
        first = Row(
            "prepare",
            effects={"cache": "expected"},
            next_step="implement.check",
            stand_in=Outcome(result="ok", saved_fields={}, effects={}),
        )
        dependent = Row(
            "check", inputs={"cache": "expected"}, next_step="implement.commit"
        )
        blocked = Row("commit")
        independent = Row("publish")
        report, _ = self.drive(
            [first, dependent, blocked, independent],
            [
                actual(first, result="wrong", effects={"cache": "residual"}),
                {
                    "next_step": "implement.check",
                    "residual_effects": {"cache": "residual"},
                },
                actual(
                    dependent,
                    inputs={"cache": "residual"},
                    result="wrong",
                    next_step=None,
                    causes={"cache": ("implement", "prepare", 1)},
                ),
                actual(independent),
                {"final_result": "ok"},
            ],
        )
        self.assertEqual(report.failures[1].kind, "after a stand-in")
        self.assertEqual(
            report.failures[1].affected_inputs, {"cache": ("implement", "prepare", 1)}
        )
        self.assertEqual(
            report.stand_ins[0].applied.residual_effects, {"cache": "residual"}
        )
        self.assertEqual(report.unexercised, [("implement", "commit", 1)])
        self.assertEqual(report.observations[-1].row, ("implement", "publish", 1))

    def test_unaided_replay_reports_actual_route_and_final_result(self):
        first = Row(
            "prepare", stand_in=Outcome(result="ok", saved_fields={}, effects={})
        )
        report, replacements = self.drive(
            [first],
            [
                actual(Row("unexpected")),
                actual(first, result="wrong"),
                {"final_result": "halted"},
            ],
            unaided=True,
        )
        self.assertEqual(
            [failure.differences for failure in report.failures],
            [["unexpected row"], ["result"]],
        )
        self.assertEqual(report.final_result, "halted")
        self.assertEqual(replacements, [])
        self.assertFalse(report.passed)

    def repository(self, *, candidate=False):
        root = Path(
            self.enterContext(TemporaryDirectory(prefix=".scratch.replay.", dir=ROOT))
        )
        checkout = root / "delivery"
        checkout.mkdir()
        evidence = root / "reports"
        for name in (SKILL, ADAPTER, FIXTURE, START):
            path = checkout / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
        if candidate:
            shutil.copytree(
                ROOT / "src",
                checkout / "src",
                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
            )

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(checkout), *args], text=True
            ).strip()

        git("init", "-q")
        git("add", ".")
        git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.test",
            "commit",
            "-qm",
            "Replay fixture",
        )
        head = git("rev-parse", "HEAD")
        return (
            ReplayRig(
                LiveWorkspace(checkout), head, head, SKILL, FIXTURE, START, evidence
            ),
            head,
            git,
        )

    def test_tw10_restart_and_exact_report_adoption(self):
        rig, head, _ = self.repository()
        row = Row("issue_comment", stage="intake")
        trace = Trace([row])
        launches = []

        @contextmanager
        def open_rig(_, inputs, tested_head):
            launches.append((inputs[2], tested_head))
            calls = iter([actual(row), {"final_result": "ok"}])

            def exchange(operation, payload):
                if operation == "preflight":
                    return b""
                reply = next(calls)
                if len(launches) == 1 and "final_result" in reply:
                    raise InterruptedError("interrupted before seal")
                return json.dumps(reply).encode()

            yield exchange

        with patch.object(ReplayRig, "_open", open_rig):
            with self.assertRaises(ContainerUnavailable):
                rig.replay("admission", head, "checked", trace, "diagnostic")
            self.assertFalse(list(rig.evidence.glob("*.json")))
            sealed = rig.replay("admission", head, "checked", trace, "diagnostic")
            self.assertTrue(sealed.report.passed)
            self.assertEqual(launches, [(ROOT.joinpath(START).read_bytes(), head)] * 2)
            self.assertEqual(
                rig.replay("admission", head, "checked", trace, "diagnostic"), sealed
            )
            self.assertEqual(len(launches), 2)
            rig.replay("admission", head, "checked", trace, "unaided")
            self.assertEqual(len(launches), 3)
            path = next(
                path
                for path in rig.evidence.glob("*.json")
                if json.loads(path.read_text())["digest"] == sealed.digest
            )
            path.write_text(
                path.read_text().replace(
                    '"final_result":"ok"', '"final_result":"altered"'
                )
            )
            with self.assertRaisesRegex(ValueError, "seal"):
                rig.replay("admission", head, "checked", trace, "diagnostic")

    @skipUnless(
        os.environ.get("FOREMAN_DOCKER_TESTS"),
        "provision the verify skill replay image for the live rig",
    )
    def test_pinned_tools_fixture_replays_real_receiver_and_lane_reply(self):
        rig, head, git = self.repository(candidate=True)
        events = json.loads((ROOT / FIXTURE).read_text())["events"]
        starting = json.loads((ROOT / START).read_text())
        wakes = [["wake", "bookout-labs/tools", 7, None]]
        ruling = {
            "stage": "implement",
            "question": starting["cursors"]["alpha"]["question"],
            "answer": "Keep the approved behavior.",
            "revision": starting["revision"],
        }
        trace = Trace(
            [
                Row(
                    "issue_comment",
                    stage="intake",
                    inputs={
                        "event": events[0],
                        "open_revisions": [starting["revision"]],
                    },
                    result="wake bookout-labs/tools#7",
                    effects={"wake": wakes},
                    next_step="implement.lane_wave",
                    stand_in=Outcome(
                        result="wake bookout-labs/tools#7", saved_fields={}, effects={}
                    ),
                ),
                Row(
                    "lane_wave",
                    inputs={
                        "comment": events[0]["payload"]["comment"]["body"],
                        "wake": wakes,
                    },
                    result="lanes_advanced",
                    saved_fields={
                        "human_qa": [ruling],
                        "cursors": {
                            "alpha": {"question": ""},
                            "beta": {"question": ""},
                        },
                    },
                    next_step="implement.prepare",
                ),
                Row(
                    "issue_comment",
                    occurrence=2,
                    stage="intake",
                    inputs={"event": events[1], "open_revisions": []},
                    result="ignored",
                    effects={"wake": []},
                ),
            ],
            final_result="ignored",
        )
        with patch.dict(
            os.environ, {"FOREMAN_APP_TEST_CANARY": "must stay on the host"}
        ):
            rig.preflight(trace)
            result = rig.replay(
                "tools#7", head, spec_digest("matched"), trace, "diagnostic"
            )
        self.assertTrue(result.report.passed, result.report.model_dump_json())
        code = rig.workspace.root / "src/foreman/receiver.py"
        original = code.read_text()
        code.write_text(
            original
            + f"""
assert not Path({str(rig.workspace.root / ".git/HEAD")!r}).exists()
original_receive = receive
def receive(*args):
    wakes = original_receive(*args)
    return wakes + wakes

def answered(answers):
    return "candidate mutation"
"""
        )
        self.assertTrue(
            rig.replay(
                "tools#7", head, spec_digest("matched"), trace, "unaided"
            ).report.passed
        )
        git("add", ".")
        git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.test",
            "commit",
            "-qm",
            "Mutated candidate",
        )
        mutated = git("rev-parse", "HEAD")
        report = rig.replay(
            "tools#7", mutated, spec_digest("matched"), trace, "diagnostic"
        ).report
        self.assertEqual(
            [(f.row, f.kind, f.differences) for f in report.failures],
            [
                (("intake", "issue_comment", 1), "first", ["result", "effects.wake"]),
                (("implement", "lane_wave", 1), "after a stand-in", ["inputs.wake"]),
                (("intake", "issue_comment", 2), "first", ["result"]),
            ],
        )
        self.assertEqual(
            report.stand_ins[0].applied.residual_effects, {"wake": wakes + wakes}
        )
        self.assertEqual(
            report.failures[1].affected_inputs, {"wake": ("intake", "issue_comment", 1)}
        )
        self.assertEqual(git("status", "--porcelain"), "")
        self.assertEqual(git("rev-parse", "HEAD"), mutated)
        self.assertEqual(git("for-each-ref", "--format=%(objectname)"), mutated)

        code.write_text(
            original
            + "\ndef receive(*args):\n    raise ValueError('Candidate could not handle the event')\n"
        )
        git("add", ".")
        git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.test",
            "commit",
            "-qm",
            "Drop wake",
        )
        missing = git("rev-parse", "HEAD")
        report = rig.replay(
            "tools#7", missing, spec_digest("matched"), trace, "diagnostic"
        ).report
        self.assertEqual(report.observations[0].result, "raised ValueError")
        self.assertEqual(report.unexercised, [("implement", "lane_wave", 1)])
        self.assertIsNone(report.stand_ins[0].applied.next_step)
        self.assertEqual(report.observations[-1].row, ("intake", "issue_comment", 2))

        code.write_text(original)
        wave = rig.workspace.root / "src/foreman/steps/implement.py"
        with wave.open("a") as candidate:
            candidate.write("\n\ndef lane_wave(state, run):\n    return {}\n")
        git("add", ".")
        git(
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.test",
            "commit",
            "-qm",
            "Drop compiled wave update",
        )
        broken_wave = git("rev-parse", "HEAD")
        report = rig.replay(
            "tools#7", broken_wave, spec_digest("matched"), trace, "unaided"
        ).report
        self.assertFalse(report.passed)
        self.assertEqual(report.failures[0].row, ("implement", "lane_wave", 1))
        self.assertIn("saved_fields.human_qa", report.failures[0].differences)
