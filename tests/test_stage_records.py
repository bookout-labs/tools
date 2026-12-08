"""Stage records and ownership contracts."""

from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import TypeAdapter, ValidationError

from foreman.config import load_config
from foreman.review_context import SCRIPTED_REVIEW_CONTEXT
from foreman.stage_output import (
    Attempt,
    AttemptRecord,
    AttemptUsage,
    AttemptUsageRecord,
    CandidateSlice,
    CandidateSliceRecord,
    DispatchPlan,
    DispatchPlanRecord,
    Finding,
    FindingRecord,
    Slice,
    SliceProvenance,
    SliceProvenanceRecord,
    SliceRecord,
    SpecAuthor,
    SpecAuthorRecord,
    SpecCandidate,
    SpecCandidateRecord,
    StoredSlice,
)
from foreman.stages import STAGES
from foreman.state import (
    SCHEMA_VERSION,
    ChecksState,
    PlanState,
    ReviewState,
    RunState,
    StartSettings,
    WorkState,
)
from skill_fixture import AUTHOR
from test_runner import FINDING
from tests import unittest


class StageRecordTests(unittest.TestCase):
    def test_validated_records_round_trip(self):
        author = {"stage": "spec", "model": "gpt-test", "family": "gpt"}
        slice = {
            "title": "Ship",
            "kind": "feature",
            "stateful": False,
            "criteria": [{"text": "Pass", "proof": {"kind": "test"}}],
            "non_goals": [],
            "removed_tests": [],
            "files": ["ship.py"],
            "depends_on": [],
            "blocker_numbers": [],
        }
        slice["settled_rulings"] = [
            {"id": "issue:17:scope", "text": "Keep closed items hidden."}
        ]
        candidate = SpecCandidate(
            slices=[CandidateSlice.model_validate(slice)],
            spec="Ship",
            work_kind="feature",
            author=SpecAuthor.model_validate(author),
        )
        usage = {
            "input": 3,
            "output": 4,
            "cache_read": 0,
            "cache_creation": 0,
            "cost_usd": None,
        }
        cases = (
            (SpecAuthor, SpecAuthorRecord, author),
            (
                SliceProvenance,
                SliceProvenanceRecord,
                {"author": author, "revision": candidate.revision},
            ),
            (CandidateSlice, CandidateSliceRecord, slice),
            (SpecCandidate, SpecCandidateRecord, candidate.record()),
            (
                DispatchPlan,
                DispatchPlanRecord,
                {
                    "budget_usd": None,
                    "models": [],
                    "instruction": "test",
                    "methods": [],
                    "read_roots": [],
                    "target": {
                        "state": "OPEN",
                        "number": 1,
                        "headRefOid": "h",
                        "headRefName": "branch",
                        "baseRefName": "main",
                        "baseRefOid": "b",
                        "isCrossRepository": False,
                        "autoMergeRequest": None,
                    },
                    "scope": {"command": "diff", "inline": [("a.py", 2)]},
                },
            ),
            (AttemptUsage, AttemptUsageRecord, usage),
            (
                Attempt,
                AttemptRecord,
                {
                    "stage": "triage",
                    "model": None,
                    "commit": "pin",
                    "methods": [],
                    "outcome": "ran",
                    "usage": usage,
                },
            ),
            (Finding, FindingRecord, FINDING),
            (
                Slice,
                SliceRecord,
                {
                    "title": "Ship",
                    "kind": "feature",
                    "stateful": False,
                    "criteria": [{"text": "Pass", "proof": {"kind": "test"}}],
                    "non_goals": [],
                    "removed_tests": [],
                    "files": ["ship.py"],
                    "depends_on": [],
                },
            ),
        )
        for model, record, raw in cases:
            with self.subTest(model=model.__name__):
                # Filing and admission own these stored fields. Draft quotes are converted to rulings before storage.
                stored_only = (
                    {
                        "blocker_numbers",
                        "provenance",
                        "merge_commit_sha",
                        "assumptions",
                        "settled_rulings",
                    }
                    if model is Slice
                    else set()
                )
                fields = {
                    name
                    for name, field in model.model_fields.items()
                    if not field.exclude
                }
                self.assertEqual(
                    fields | set(model.model_computed_fields),
                    set(record.__annotations__) - stored_only,
                )
                value = (
                    SpecCandidate.from_record(raw)
                    if model is SpecCandidate
                    else model.model_validate(raw, context=SCRIPTED_REVIEW_CONTEXT)
                ).record()
                self.assertEqual(value, raw)
                self.assertEqual(
                    (
                        SpecCandidate.from_record(value)
                        if model is SpecCandidate
                        else model.model_validate(
                            value, context=SCRIPTED_REVIEW_CONTEXT
                        )
                    ).record(),
                    raw,
                )
                self.assertEqual(
                    TypeAdapter(record).validate_python(value, strict=True), raw
                )
                for key in record.__required_keys__:
                    with self.assertRaises(ValidationError):
                        TypeAdapter(record).validate_python(
                            {k: v for k, v in value.items() if k != key}, strict=True
                        )
                with self.assertRaises(ValidationError):
                    model.model_validate({**raw, "extra": True})
                with self.assertRaises(ValidationError):
                    TypeAdapter(record).validate_python(
                        {**raw, "extra": True}, strict=True
                    )
        raw = {
            "models": [],
            "instruction": "review",
            "methods": [],
            "target": None,
            "scope": None,
        }
        for field, invalid in (
            ("target", {}),
            ("scope", "{}"),
            ("scope", {"command": "diff", "inline": ["bad"]}),
            ("scope", {"command": "diff", "inline": [("a.py", 2)], "eligible": []}),
        ):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                DispatchPlan.model_validate({**raw, field: invalid})
        for session in ("--last", "../x"):
            with self.subTest(session=session), self.assertRaises(ValidationError):
                DispatchPlan.model_validate(
                    {
                        **raw,
                        "resume": {
                            "id": session,
                            "totals": {
                                "family": "claude",
                                "aggregation": "cli_model_totals",
                                "entries": {},
                            },
                        },
                    }
                )

    def test_attempt_usage_rejects_negative_counts(self):
        usage = {
            "input": 3,
            "output": 4,
            "cache_read": 0,
            "cache_creation": 0,
            "cost_usd": None,
        }
        for key in ("input", "output", "cache_read", "cache_creation"):
            for shape in (AttemptUsage, TypeAdapter(AttemptUsageRecord)):
                with (
                    self.subTest(key=key, shape=shape),
                    self.assertRaises(ValidationError),
                ):
                    if shape is AttemptUsage:
                        shape.model_validate({**usage, key: -1})
                    else:
                        shape.validate_python({**usage, key: -1}, strict=True)

    def test_nested_boundaries_reject_coercion(self):
        for location in (
            {**FINDING["location"], "line": "1"},
            {**FINDING["location"], "path": 1},
        ):
            with self.subTest(location=location), self.assertRaises(ValidationError):
                Finding.model_validate({**FINDING, "location": location})

    def test_candidate_nested_boundaries_reject_coercion(self):
        from test_spec_candidate import SLICE, CandidateTests

        candidate = CandidateTests().candidate().record()
        for model, record, raw in (
            (
                SpecAuthor,
                SpecAuthorRecord,
                {"stage": "spec", "model": 1, "family": "gpt"},
            ),
            (
                SliceProvenance,
                SliceProvenanceRecord,
                {
                    "author": {"stage": "spec", "model": 1, "family": "gpt"},
                    "revision": "0" * 64,
                },
            ),
            (CandidateSlice, CandidateSliceRecord, {**SLICE, "stateful": "true"}),
            (
                SpecCandidate,
                SpecCandidateRecord,
                {**candidate, "slices": [{**SLICE, "stateful": "true"}]},
            ),
        ):
            with self.subTest(model=model.__name__):
                with self.assertRaises(ValidationError):
                    (
                        SpecCandidate.from_record(raw)
                        if model is SpecCandidate
                        else model.model_validate(raw)
                    )
                with self.assertRaises(ValidationError):
                    TypeAdapter(record).validate_python(raw, strict=True)

    def test_stored_slice_keeps_checkpoint_metadata(self):
        raw = {
            "title": "Ship",
            "kind": "feature",
            "criteria": [{"text": "Pass", "proof": {"kind": "test"}}],
            "non_goals": [],
            "removed_tests": [],
            "depends_on": ["Database"],
            "blocker_numbers": [17],
            "work_kind": "feature",
        }
        ruling = {"id": "spec:1", "text": "Keep closed items hidden."}
        record = StoredSlice.model_validate(
            {**raw, "settled_rulings": [ruling]}
        ).record()
        self.assertEqual(record["settled_rulings"], [ruling])
        self.assertEqual(record["depends_on"], ["Database"])
        self.assertEqual(record["blocker_numbers"], [17])
        self.assertNotIn("work_kind", record)

        worker_fields = {
            key: value for key, value in record.items() if key in Slice.model_fields
        }
        quoted = Slice.model_validate(
            {**worker_fields, "settled_rulings": [ruling["text"]]}
        )
        self.assertEqual(quoted.settled_rulings, [ruling["text"]])
        self.assertNotIn("settled_rulings", quoted.record())

    def test_current_checkpoint_restores_slice_defaults(self):
        from foreman.runner import checkpoint_state

        state = checkpoint_state(
            {
                "review": ReviewState(),
                "schema_version": SCHEMA_VERSION,
                "run": RunState(repo="example/repo"),
                "start": StartSettings(
                    human_login="fixture-owner",
                    max_tokens=20_000_000,
                    max_budget_usd="3",
                ),
                "checks": ChecksState(check="true"),
                "steps": [],
                "plan": PlanState(
                    slice={
                        "title": "Ship",
                        "kind": "feature",
                        "criteria": [{"text": "Pass", "proof": {"kind": "test"}}],
                        "non_goals": [],
                        "removed_tests": [],
                    }
                ),
            }
        )
        self.assertFalse(state["plan"].slice["stateful"])
        self.assertEqual(state["plan"].slice["files"], [])

    def test_attempt_record_keeps_usage_and_rejects_extra_fields(self):
        usage = AttemptUsage(
            input=3, output=4, cache_read=0, cache_creation=0, cost_usd=None
        )
        record = Attempt(
            stage="triage",
            model=None,
            commit="pin",
            methods=[],
            outcome="ran",
            usage=usage,
        ).record()
        self.assertEqual(
            record["usage"],
            {
                "input": 3,
                "output": 4,
                "cache_read": 0,
                "cache_creation": 0,
                "cost_usd": None,
            },
        )
        for shape, value in (
            (AttemptRecord, record),
            (AttemptUsageRecord, record["usage"]),
        ):
            with self.subTest(shape=shape), self.assertRaises(ValidationError):
                TypeAdapter(shape).validate_python(
                    {**value, "extra": True}, strict=True
                )
        with self.assertRaises(ValidationError):
            TypeAdapter(AttemptRecord).validate_python(
                {**record, "usage": {"input": 3}}, strict=True
            )


class StageOwnershipTests(unittest.TestCase):
    def test_new_stage_requires_update(self):
        from foreman.stage_output import StageOutput

        class NewStage(StageOutput):
            answer: str

        with self.assertRaises(TypeError):
            NewStage(answer="Done")

    def test_every_registered_stage_owns_its_update(self):
        from foreman.delivery import stage_update
        from foreman.dry_run import DryRun, ScriptHandler
        from foreman.review_context import SCRIPTED_REVIEW_CONTEXT
        from foreman.stage_output import parse_output

        state = {
            "review": ReviewState(),
            "run": RunState(repo="org/repo"),
            "checks": ChecksState(check=""),
            "steps": [],
            "plan": PlanState(issue_kind="slice"),
        }
        workspace = DryRun()
        target = workspace.review_target("org/repo", 1, "1-branch", "a" * 40)
        state["dispatch_plan"] = DispatchPlan(
            models=[],
            instruction="Review",
            methods=[],
            read_roots=[],
            target=target,
            scope=None,
        ).record()
        handler = ScriptHandler(
            reviews=["changes"],
            slices=[
                {
                    "title": "Ship",
                    "kind": "feature",
                    "criteria": [{"text": "Pass", "proof": {"kind": "test"}}],
                    "non_goals": [],
                    "removed_tests": [],
                    "stateful": False,
                    "files": [],
                    "depends_on": [],
                }
            ],
        )
        for stage, row in STAGES.items():
            if (contract := row.output) is None:
                continue
            with self.subTest(stage=stage):
                # Verify drives the published head, and implement's answer check reads the builder's edits.
                current = {
                    **state,
                    "work": WorkState(
                        published_head="a" * 40 if stage == "verify" else None
                    ),
                }
                if stage == "verify":
                    current["plan"] = PlanState(slice=handler.slice, issue_kind="slice")
                question = {"human_question": "Which outcome does the drawing intend?"}
                payload = (
                    {"final_result": None, "rows": [], **question}
                    if stage == "trace_write"
                    else {"checked_trace": None, "corrections": [], **question}
                    if stage == "trace_check"
                    else {"controls": [], "fixtures": []}
                    if stage == "implement_proof"
                    else handler(stage, None, current, "").output
                )
                output = parse_output(
                    contract, payload, context=SCRIPTED_REVIEW_CONTEXT
                )
                # The checker records its verdict on the candidate it checked.
                checked = {
                    **state,
                    "plan": SpecCandidate(
                        slices=[CandidateSlice.model_validate(handler.slices[0])],
                        spec="Ship",
                        work_kind="feature",
                        author=AUTHOR,
                    ).update(
                        PlanState(issue_kind="slice", spec_gate="ready"), single=True
                    ),
                }
                # The acceptance test writer's answer names the files it wrote in the checkout.
                written = Path(self.enterContext(TemporaryDirectory()))
                (written / "tests").mkdir()
                (written / "tests/test_acceptance.py").write_text("")
                update = stage_update(
                    stage,
                    output,
                    checked if stage == "spec_check" else current,
                    "model",
                    workspace=DryRun(clean=False)
                    if stage == "implement"
                    else DryRun(root=written)
                    if stage == "implement_tests"
                    else workspace,
                    config=load_config(),
                )
                key = {
                    "implement": "implementation",
                    "implement_tests": "checks",
                    "implement_proof": "models_used",
                    "review": "review",
                    "triage": "plan",
                    "spec": "plan",
                    "spec_check": "plan",
                    "trace_write": "human_question",
                    "trace_check": "human_question",
                }.get(stage, stage)
                self.assertIn(key, update)
                self.assertEqual(update["models_used"][stage], "model")

    def test_checkpoint_rejects_incomplete_nested_record(self):
        from foreman.delivery import read_delivery_state

        with self.assertRaises(ValidationError):
            read_delivery_state(
                {
                    "review": ReviewState(),
                    "run": RunState(repo="org/repo"),
                    "checks": ChecksState(check=""),
                    "steps": [],
                    "stop": "children_filed",
                    "plan": {"slice": {"title": "Incomplete"}},
                }
            )
