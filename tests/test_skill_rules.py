import tests

import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from contextlib import closing
from unittest.mock import patch

from pydantic import ValidationError

from foreman.stages import STAGES
from foreman.adapters import Outcome
from foreman.config import MATT_SKILLS_PIN, PSTACK_PIN, ModelSpec
from foreman.dispatch import DispatchRun
from foreman.dry_run import DryRun, SCRIPTED_SESSION_ID, SCRIPTED_TOTALS, SCRIPTED_USAGE
from foreman.skill_rules import (
    PACKAGE_SKILLS,
    SkillRule,
    export_skills,
    loaded_builder_methods,
    stage_methods,
)
from foreman.state import ChecksState, PlanState, ReviewState, RunState, StartSettings
from foreman.worker import AttemptJournal, WorkerResult
from skill_fixture import skill_fixture


class SkillRulesTest(unittest.TestCase):
    def test_stateful_is_rejected_as_a_skill_eligibility_condition(self):
        with self.assertRaises(ValidationError) as rejected:
            SkillRule.model_validate(
                {
                    "skill": {"path": "statechart/SKILL.md", "kind": "skill"},
                    "when": "stateful",
                }
            )
        self.assertEqual(
            {error["loc"][0] for error in rejected.exception.errors()}, {"when"}
        )

    def test_methods_load_whole_skill_files(self):
        """RE4: a pinned method is its whole file, with no line range."""
        with skill_fixture() as (config, scratch):
            root = export_skills(config.pstack, config.matt_skills, scratch)
            for stage, expected in (
                (
                    "research",
                    {
                        "how/SKILL.md": root / "how/SKILL.md",
                        "why/SKILL.md": root / "why/SKILL.md",
                        "engineering/diagnosing-bugs/SKILL.md": root
                        / "matt_skills/engineering/diagnosing-bugs/SKILL.md",
                    },
                ),
                (
                    "review",
                    {
                        "src/foreman/skills/review-quality.md": PACKAGE_SKILLS
                        / "review-quality.md",
                        "blast-radius/SKILL.md": root / "blast-radius/SKILL.md",
                    },
                ),
            ):
                with self.subTest(stage=stage):
                    instructions, methods, _ = stage_methods(
                        stage, {"plan": PlanState(work_kind="bug_fix")}, root, DryRun()
                    )
                    self.assertEqual(methods, list(expected))
                    self.assertEqual(
                        instructions,
                        "\n\n".join(
                            f"Read {path} in full and follow it."
                            for path in expected.values()
                        ),
                    )

    def test_builder_only_reuses_pinned_methods_from_its_confirmed_session(self):
        database = self.enterContext(closing(sqlite3.connect(":memory:")))
        journal = AttemptJournal(database)
        model = ModelSpec.parse("gpt-6.2-sol-high")
        outcome = Outcome(
            "ran",
            session_id=SCRIPTED_SESSION_ID,
            totals=SCRIPTED_TOTALS,
            usage=SCRIPTED_USAGE,
        )
        workspace = DryRun()
        root = Path("/pinned/skills")
        formal = Path("/checkout/.claude/skills/formal-items/SKILL.md")
        caller = {
            "checks": ChecksState(),
            "plan": PlanState(work_kind="feature"),
            "review": ReviewState(),
            "run": RunState(workspace="/checkout"),
        }
        prepared = {
            "models": [model.name],
            "methods": [],
            "instruction": "",
            "target": None,
            "scope": None,
        }
        sent = []

        def with_skills(plan, builder):
            loaded_methods = (
                loaded_builder_methods(
                    builder, caller.get("attempts", []), PSTACK_PIN, journal
                )
                if builder
                else ()
            )
            text, methods, roots = stage_methods(
                "implement", caller, root, workspace, loaded_methods=loaded_methods
            )
            return {
                **plan,
                "methods": methods,
                "read_roots": roots,
                "instruction": text,
            }

        def handle(node, selected, state, instruction):
            sent.append((state["dispatch_plan"], instruction))
            return outcome

        dispatch = DispatchRun(
            handle,
            workspace,
            journal,
            PSTACK_PIN.commit,
            True,
            lambda: prepared,
            lambda *_: None,
            StartSettings(human_login="ghost", max_tokens=1000, max_budget_usd="5"),
            with_skills=with_skills,
        )
        fingerprint = dispatch.fingerprint()
        reserve = {
            "id": "next",
            "model": model.name,
            "work_allowance": 500,
            "dollar_allowance": "1",
            "fingerprint": fingerprint,
        }
        session = {
            "model": model.name,
            "session": outcome.session,
            "fingerprint": fingerprint,
        }
        journal.reserve("previous")
        journal.send("previous")
        journal.finish("previous", WorkerResult(outcome, fingerprint))

        with patch("foreman.skill_rules.target_skills", return_value=[formal]):
            full = dispatch.worker_plan
            prior = {
                "stage": "implement",
                "model": model.name,
                "commit": PSTACK_PIN.commit,
                "methods": full["methods"],
                "outcome": "ran",
                "attempt_id": "previous",
            }
            for label, saved, attempt, reuse in (
                ("fresh", None, prior, False),
                ("same conversation", session, prior, True),
                (
                    "changed methods",
                    session,
                    {**prior, "methods": full["methods"][:-1]},
                    False,
                ),
                ("changed pin", session, {**prior, "commit": "f" * 40}, False),
                ("missing receipt", session, {**prior, "attempt_id": "missing"}, False),
                (
                    "different conversation",
                    {**session, "session": {**outcome.session, "id": "different"}},
                    prior,
                    False,
                ),
            ):
                with self.subTest(label=label):
                    caller["attempts"] = [attempt]
                    worker = dispatch.prepare_launch(
                        {
                            "stage": "implement",
                            "plan": full,
                            "caller": {**caller, "builder_session": saved},
                        },
                        reserve,
                        model,
                    )
                    self.assertTrue(callable(worker), worker)
                    worker()
                    received, text = sent.pop()
                    self.assertEqual(received.get("resume"), saved and saved["session"])
                    self.assertEqual(received["methods"], full["methods"])
                    self.assertEqual(received["read_roots"], full["read_roots"])
                    self.assertIn(f"Read {formal} in full", text)
                    if reuse:
                        self.assertIn("Continue applying the pinned skills", text)
                        self.assertNotIn(str(root), text)
                        self.assertLess(
                            len(text.encode()), len(full["instruction"].encode())
                        )
                    else:
                        self.assertEqual(text, full["instruction"])

    @unittest.skipUnless(
        os.environ.get("FOREMAN_PINNED_SKILL_REPO")
        and os.environ.get("FOREMAN_PINNED_MATT_SKILLS"),
        "requires local checkouts with the pstack and mattpocock/skills pins",
    )
    def test_pinned_methods_exist_and_are_not_empty(self):
        pins = [
            pin.model_copy(
                update={"repository": Path(os.environ[variable]).resolve().as_uri()}
            )
            for pin, variable in (
                (PSTACK_PIN, "FOREMAN_PINNED_SKILL_REPO"),
                (MATT_SKILLS_PIN, "FOREMAN_PINNED_MATT_SKILLS"),
            )
        ]
        with TemporaryDirectory() as scratch:
            root = export_skills(*pins, Path(scratch))
            for stage, row in STAGES.items():
                for rule in row.skills:
                    method = rule.skill
                    if method.kind == "target_skill":
                        continue  # The target repository supplies its own skill, not the pin.
                    path = method.source(root)
                    with self.subTest(stage=stage, path=path.name):
                        self.assertTrue(path.read_text(encoding="utf-8").strip())
