import json
from dataclasses import replace
from hashlib import sha256
from itertools import count
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import get_type_hints
from unittest.mock import patch

from foreman.delivery import MODEL_STAGES, run_delivery, stage_text
from foreman.dry_run import DryRun, ScriptHandler
from foreman.skill_rules import (
    SkillMethod,
    SkillMissing,
    SkillRule,
    export_skills,
    stage_methods,
)
from foreman.stage_output import ResearchOutput
from foreman.stages import STAGES
from foreman.state import DeliveryState, PlanState
from foreman.worker import CliWorker
from skill_fixture import skill_fixture, verify_checkout
from test_delivery import EMPTY_SLICE
from tests import unittest


def capture():
    captures = {}
    runs = [
        (kind, route, False)
        for kind in ("feature", "bug_fix", "refactoring", "perf_issue")
        for route in ("plan", "question")
    ]
    # Cover dispatch both with and without a pinned verify skill.
    for kind, route, skill in [*runs, ("feature", "plan", True)]:
        with verify_checkout() as checkout, TemporaryDirectory() as scratch_root:
            records = []
            # Keep audit hashes independent of the checkout and scratch paths.
            paths = {
                str(checkout): "/CHECKOUT",
                str(Path(scratch_root).resolve()): "/SCRATCH",
            }

            def stable(text, *, paths=paths):
                for path, name in paths.items():
                    text = text.replace(path, name)
                return text.encode()

            item = {**EMPTY_SLICE, "stateful": True}
            script = ScriptHandler(
                triage=route, work_kind=kind, reviews=["changes", "approve"]
            )

            def dispatch(
                node, model, state, instruction, *, records=records, script=script
            ):
                response = script(node, model, state, instruction)

                class Adapter:
                    env = {}

                    def command(self, call):
                        records.append(
                            {
                                "stage": node,
                                "model": model.name,
                                "instruction": sha256(stable(instruction)).hexdigest(),
                                "prompt": sha256(stable(call.prompt)).hexdigest(),
                                "prompt_bytes": len(stable(call.prompt)),
                                "schema": sha256(call.schema.encode()).hexdigest(),
                                "edit": call.edit,
                                "checks": list(call.checks),
                                "roots": [
                                    stable(str(root)).decode()
                                    for root in call.read_roots
                                ],
                                "methods": state["dispatch_plan"]["methods"],
                            }
                        )
                        return ["fixture"]

                    def read(self, process, call):
                        return response

                with patch.dict(
                    "foreman.worker.ADAPTERS", {model.family: lambda _: Adapter()}
                ):
                    return CliWorker(
                        Path.cwd(),
                        lambda *args: CompletedProcess([], 0),
                        scratch_root=Path(scratch_root),
                        containers=lambda base: ("container-1", 1800),
                    )(node, model, state, instruction)

            with (
                patch(
                    "foreman.delivery.uuid4", return_value=SimpleNamespace(hex="stable")
                ),
                patch(
                    "foreman.worker.uuid4",
                    side_effect=(SimpleNamespace(hex=f"attempt-{n}") for n in count()),
                ),
                patch("foreman.skill_rules.PACKAGE_SKILLS", Path("/LOCAL")),
                patch(
                    "foreman.delivery.PACKAGE",
                    Path(__file__).resolve().parents[1] / "src/foreman",
                ),
            ):
                with patch(
                    "foreman.delivery.DryRun",
                    side_effect=lambda **kwargs: DryRun(root=Path("/TARGET"), **kwargs),
                ):
                    result = run_delivery(
                        dispatch,
                        repo="Example/Engine",
                        request="Change items",
                        slice=None if route == "question" else item,
                        scratch=Path(scratch_root),
                        skills=lambda *_: Path("/METHODS"),
                        checkout=checkout if skill else None,
                    )
            captures[f"{kind}/{route}" + ("/verify_skill" if skill else "")] = {
                "calls": records,
                "stop": result["stop"],
                "attempts": [
                    (a["stage"], a["model"], a["methods"]) for a in result["attempts"]
                ],
            }
    return captures


class StageDeclarationsTest(unittest.TestCase):
    def test_adapter_payload_and_method_order_match_stage_declarations(self):
        cases = capture()
        self.assertEqual(
            set(cases),
            {
                *(
                    f"{kind}/{route}"
                    for kind in ("feature", "bug_fix", "refactoring", "perf_issue")
                    for route in ("plan", "question")
                ),
                "feature/plan/verify_skill",
            },
        )
        for key, value in cases.items():
            with self.subTest(case=key):
                calls = value["calls"]
                self.assertTrue(calls)
                for call in calls:
                    stage = STAGES[call["stage"]]
                    self.assertEqual(
                        call["edit"], call["stage"] in ("implement", "implement_tests")
                    )
                    self.assertGreater(call["prompt_bytes"], 0)
                    if stage.output is not None and not call["stage"] == "review":
                        self.assertTrue(call["schema"])
        self.assertEqual(cases["feature/question"]["stop"], "answered")
        self.assertEqual(cases["feature/plan"]["stop"], "merge_pending")
        self.assertTrue(
            any(
                call["stage"] == "verify"
                for call in cases["feature/plan/verify_skill"]["calls"]
            )
        )

    def test_row_callbacks_reach_the_worker_and_state(self):
        from test_delivery import walk

        for name in ("triage", "research", "spec", "implement", "review"):
            with self.subTest(stage=name):
                row = STAGES[name]
                seen = []
                script = ScriptHandler(
                    triage="question" if name == "research" else "plan",
                    slices=[
                        EMPTY_SLICE,
                        {
                            **EMPTY_SLICE,
                            "title": "Second slice",
                            "kind": "protected",
                            "files": [".foreman/contract.yaml"],
                        },
                    ],
                )

                def dispatch(
                    stage,
                    model,
                    state,
                    instruction,
                    *,
                    name=name,
                    script=script,
                    seen=seen,
                ):
                    if stage == name:
                        self.assertTrue(instruction.endswith("\nRow instruction"))
                        seen.append(stage)
                    return script(stage, model, state, instruction)

                def accept(output, context, *, row=row):
                    return {**row.accept(output, context), "research": "Row accepted"}

                def prepare(state, workspace, forge, *, row=row):
                    return replace(
                        row.prepare(state, workspace, forge),
                        instruction="\nRow instruction",
                    )

                with patch.dict(
                    STAGES, {name: replace(row, prepare=prepare, accept=accept)}
                ):
                    result = (
                        walk(dispatch, slice=None)
                        if name in {"research", "spec"}
                        else walk(dispatch)
                    )
                # Review makes one call per fixed question.
                self.assertEqual(seen, [name] * (3 if name == "review" else 1))
                self.assertEqual(result["research"], "Row accepted")
                self.assertEqual(
                    result["stop"],
                    {"research": "answered", "spec": "children_filed"}.get(
                        name, "merge_pending"
                    ),
                )
                self.assertEqual(
                    result["attempts"][-1]["stage"],
                    {"research": "research", "spec": "spec_check"}.get(name, "review"),
                )

    def test_review_projection_and_citation_context_come_from_row(self):
        from foreman.review_context import SCRIPTED_REVIEW_CONTEXT
        from test_delivery import walk

        row, script, seen = STAGES["review"], ScriptHandler(), []

        def project(state, workspace):
            projected, _ = row.project(state, workspace)
            projected["research"] = "Row projection"
            seen.append(True)
            head = SCRIPTED_REVIEW_CONTEXT.head
            return projected, replace(
                SCRIPTED_REVIEW_CONTEXT,
                head=replace(
                    head,
                    files=head.files | {"row.py"},
                    lines={**head.lines, "row.py": 7},
                    changed=head.changed | {"row.py"},
                ),
            )

        def dispatch(stage, model, state, instruction):
            outcome = script(stage, model, state, instruction)
            if stage == "review" and "findings" in outcome.output:
                self.assertEqual(state["research"], "Row projection")
                outcome.output["findings"] = [
                    {
                        "id": "row",
                        "kind": "correctness",
                        "weight": {
                            "path": "A provider interruption exposes the optional record.",
                            "likelihood": "only after a named unusual event",
                            "cost": "misleading text",
                        },
                        "location": {"side": "head", "path": "row.py", "line": 7},
                        "ruling_id": None,
                        "evidence": "Current row accepts a blank label.",
                        "impact": "The display has no label.",
                        "summary": "Row citation",
                        "demonstration": None,
                        "cites": None,
                    }
                ]
                return outcome
            return outcome

        with patch.dict(STAGES, review=replace(row, project=project)):
            result = walk(dispatch)
        # For each of the round's three passes, dispatch projects the worker's state, and its answer check and acceptance
        # each project the citation context.
        self.assertEqual(seen, [True] * 15)
        self.assertEqual(result["stop"], "merge_pending", result.get("halt_detail"))
        self.assertEqual(
            result["review"].review_findings[0]["findings"][0]["location"]["path"],
            "row.py",
        )

    def test_implement_acceptance_keeps_model_history(self):
        from foreman.delivery import stage_update
        from foreman.dry_run import DryRun
        from foreman.stage_output import ImplementOutput
        from foreman.state import ChecksState, ReviewState, RunState
        from foreman.workspace import WorkState

        state = {
            "plan": PlanState(),
            "review": ReviewState(),
            "run": RunState(repo="org/repo"),
            "checks": ChecksState(check="test", verify_failures=2),
            "work": WorkState(),
            "steps": [],
        }
        for used, prior, model, expected in (
            ({}, None, "first", ["first"]),
            ({"implement": "first"}, None, "second", ["first", "second"]),
            (
                {"implement": "second"},
                ["first", "second"],
                "third",
                ["first", "second", "third"],
            ),
            ({"implement": "second"}, [], "third", ["third"]),
            ({}, None, None, None),
        ):
            with self.subTest(model=model, prior=prior):
                current = {**state, "models_used": used}
                if prior is not None:
                    current["implement_models"] = prior
                update = stage_update(
                    "implement",
                    ImplementOutput(
                        implementation="Done",
                        no_change=None,
                        human_question=None,
                        equivalent_mutations=[],
                    ),
                    current,
                    model,
                    workspace=DryRun(clean=False),
                )
                self.assertEqual(update["implementation"], "Done")
                self.assertNotIn("checks", update)
                self.assertEqual(update.get("implement_models"), expected)

    def test_implement_acceptance_records_accepted_model_without_model_name(self):
        from foreman.config import ModelSpec
        from foreman.delivery import stage_update
        from foreman.dry_run import DryRun
        from foreman.stage_output import ImplementOutput
        from foreman.state import ChecksState, ReviewState, RunState
        from foreman.workspace import WorkState

        model = ModelSpec.parse("gpt-6.1-sol-high")
        output = ImplementOutput(
            implementation="Done",
            no_change=None,
            human_question=None,
            equivalent_mutations=[],
        )
        update = stage_update(
            "implement",
            output,
            {
                "checks": ChecksState(),
                "review": ReviewState(),
                "run": RunState(repo="org/repo"),
                "work": WorkState(),
                "implement_models": ["first"],
            },
            workspace=DryRun(clean=False),
            accepted_model=model,
        )
        self.assertEqual(update["implement_models"], ["first", model.name])

    def test_implement_output_reports_no_change_or_asks_not_both(self):
        from pydantic import ValidationError

        from foreman.stage_output import ImplementOutput

        with self.assertRaisesRegex(
            ValidationError, "at most one of human_question and no_change"
        ):
            ImplementOutput(
                implementation="Done",
                no_change="The acceptance already holds.",
                human_question="Which items?",
                equivalent_mutations=[],
            )

    def test_contract_change_reaches_the_adapter(self):
        with patch.dict(
            STAGES, triage=replace(STAGES["triage"], output=ResearchOutput)
        ):
            calls = capture()["feature/question"]["calls"]
        self.assertEqual(
            calls[0]["schema"],
            sha256(json.dumps(ResearchOutput.model_json_schema()).encode()).hexdigest(),
        )

    def test_export_checks_methods_from_the_canonical_row(self):
        with skill_fixture() as (config, scratch):
            missing = SkillRule(skill=SkillMethod(path="absent/SKILL.md", kind="skill"))
            with patch.dict(
                STAGES, spec_check=replace(STAGES["spec_check"], skills=(missing,))
            ):
                with self.assertRaises(SkillMissing):
                    export_skills(config.pstack, config.matt_skills, scratch)

    def test_declared_inputs_are_delivery_channels(self):
        fields = get_type_hints(DeliveryState)
        for name, row in STAGES.items():
            with self.subTest(stage=name):
                inputs = (
                    {
                        "drawing",
                        "projection",
                        "fixture",
                        "starting_state",
                        "trace_draft",
                    }
                    if name in {"trace_write", "trace_check"}
                    else fields.keys()
                )
                self.assertFalse(set(row.input_fields) - inputs)

    def test_spec_checker_uses_the_fixed_questions_without_loading_a_skill(self):
        with skill_fixture() as (config, scratch):
            root = export_skills(config.pstack, config.matt_skills, scratch)
            _, methods, _ = stage_methods(
                "spec_check", {"plan": PlanState()}, root, DryRun()
            )
        self.assertEqual(methods, [])
        prompt = stage_text("spec_check")
        for question in (
            "Does the plan cover what the issue asks?",
            "Does any slice dictate code in place of behavior?",
            "Can each criterion be proven the way the plan says?",
        ):
            self.assertIn(question, prompt)

    def test_active_and_non_model_resources_stay_distinct(self):
        self.assertEqual(
            MODEL_STAGES,
            ("triage", "research", "spec", "implement", "verify", "review"),
        )
        self.assertEqual(STAGES["spec_check"].kind, "model")
        self.assertEqual(STAGES["spec_check"].model_selector, "spec")
        self.assertEqual(STAGES["spec_check"].prompt, "spec_check.md")
        for name, row in STAGES.items():
            if row.prompt is not None:
                with self.subTest(stage=name):
                    self.assertTrue(stage_text(name))

    def test_condition_change_reaches_runtime_methods(self):
        row = STAGES["research"]
        skills = tuple(
            rule.model_copy(update={"when": None})
            if rule.skill.path == "why/SKILL.md"
            else rule
            for rule in row.skills
        )
        with patch.dict(STAGES, research=replace(row, skills=skills)):
            calls = capture()["feature/question"]["calls"]
        self.assertIn("why/SKILL.md", calls[-1]["methods"])
