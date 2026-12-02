"""Promptfoo provider. It walks the delivery graph without calling a model."""

from collections.abc import Mapping
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from foreman.readiness import MergeState  # noqa: E402
from foreman.adapters import Outcome  # noqa: E402
from foreman.config import ModelSpec  # noqa: E402
from foreman.delivery import DeliveryState, run_delivery  # noqa: E402
from foreman.dispatch import Handler  # noqa: E402
from foreman.dry_run import ScriptHandler, SCRIPTED_USAGE  # noqa: E402
from tests.skill_fixture import skill_fixture  # noqa: E402


# A contract fixture for the engine, parsed as Foreman parses a target repository's own file.
ENGINE_CONTRACT = (
    b"check: npm run check\nverify_skill: .claude/skills/verify-engine/SKILL.md\n"
    b"test_report: test-results/junit.xml\n"
    b"image: node:22-bookworm-slim\nsetup: [npm ci]\nsecrets: []\n"
    b"start: {command: npm start, health: curl -sf localhost:3000, timeout_seconds: 120}\n"
    b"production_check: {command: scripts/production-check.sh, not_deployed_exit: 3, timeout_seconds: 900}\n"
    b"mutation: {command: npx stryker run, sample_cap: 20}\n"
)
FIELD_SLICE: dict[str, object] = {
    "title": "Add a field",
    "kind": "feature",
    # Proven by drive: a walk without a checkout has no file for an acceptance test writer to write.
    "criteria": [
        {
            "text": "The response includes the new field.",
            "proof": {"kind": "drive", "not_drivable": None},
        }
    ],
    "non_goals": [],
    "removed_tests": [],
    "files": [],
    "depends_on": [],
    "stateful": False,
}


def _walk(handler: Handler, *, slice: dict[str, object] | None = None) -> DeliveryState:
    with skill_fixture() as (config, scratch):
        return run_delivery(
            handler,
            repo="DoctorCRE/doctorcre-engine",
            request="Add a field",
            contract=ENGINE_CONTRACT,
            slice=slice,
            config=config,
            scratch=scratch,
        )


def _stop(handler: Handler, *, slice: dict[str, object] | None = None) -> str:
    return _walk(handler, slice=slice)["stop"]


def _with_quota_gap() -> str:
    handler = ScriptHandler()

    def exhaust_claude(
        node: str, model: ModelSpec | None, state: DeliveryState, instruction: str
    ) -> Outcome:
        if node == "triage" and model and model.name == "claude-opus-5-5-high":
            return Outcome("quota", usage=SCRIPTED_USAGE)
        return handler(node, model, state, instruction)

    result = _walk(exhaust_claude, slice=FIELD_SLICE)
    return result["stop"]


def _review_fallback() -> str:
    handler = ScriptHandler()
    offered: list[str] = []

    def review(
        node: str, model: ModelSpec | None, state: DeliveryState, instruction: str
    ) -> Outcome:
        if node == "review" and model:
            offered.append(model.name)
            if model.family == "claude":
                return Outcome("quota", usage=SCRIPTED_USAGE)
        return handler(node, model, state, instruction)

    result = _walk(review, slice=FIELD_SLICE)
    # Each of the round's three passes selects its reviewer afresh, so each is offered Claude first and falls back.
    selections = result["review"].review_findings[-1]["provenance"]
    fallbacks = sorted(
        {
            f"same_family={selection['same_family']} reason={selection['reason']}"
            for selection in selections.values()
        }
    )
    return f"{result['stop']} {','.join(offered)} rounds={len(result['review'].review_findings)} passes={''.join(selections)} {' '.join(fallbacks)}"


def _review_converges() -> str:
    handler = ScriptHandler(reviews=["changes", "approve"])
    note = {
        "id": "optional-record",
        "kind": "other",
        "weight": {
            "path": "A provider interruption exposes the optional record.",
            "likelihood": "only after a named unusual event",
            "cost": "misleading text",
        },
        "ruling_id": None,
        "location": {"side": "head", "path": "items.txt", "line": 1},
        "summary": "Consider adding a diagnostic record.",
        "impact": "Easier troubleshooting.",
        "evidence": "The edit has no optional trace.",
        "demonstration": None,
        "cites": None,
    }

    def review(node, model, state, instruction):
        reply = handler(node, model, state, instruction)
        if node == "review" and "findings" in reply.output:
            reply.output["findings"].append(note)
        return reply

    result = _walk(review, slice=FIELD_SLICE)
    edits = result["steps"].count("implement.edit")
    reports = len(result["review"].review_findings)
    return f"{result['stop']} {result.get('merge', MergeState()).status} edits={edits} reports={reports}"


def call_api(
    prompt: str, options: object, context: Mapping[str, Mapping[str, object]]
) -> dict[str, str]:
    case = (context.get("vars") or {}).get("case") or prompt
    if case == "clear":
        output = _stop(ScriptHandler(triage="plan"), slice=FIELD_SLICE)
    elif case == "review-converges":
        output = _review_converges()
    elif case == "spec-ready":
        output = _stop(
            ScriptHandler(triage="plan", spec_gate="ready"), slice=FIELD_SLICE
        )
    elif case == "spec-gate":
        output = _stop(ScriptHandler(triage="plan", spec_gate="needs_human"))
    elif case == "parent":
        output = _stop(ScriptHandler(triage="plan", slices=[FIELD_SLICE]))
    elif case == "parent-spec":
        output = _stop(
            ScriptHandler(
                triage="plan",
                spec_gate="ready",
                slices=[
                    {
                        "title": "Board lists the deals",
                        "kind": "feature",
                        "criteria": [
                            {
                                "text": "The board shows the deals.",
                                "proof": {"kind": "drive", "not_drivable": None},
                            }
                        ],
                        "non_goals": [],
                        "removed_tests": [],
                        "files": [],
                        "depends_on": [],
                        "stateful": False,
                    },
                    {
                        "title": "Board saves a move",
                        "kind": "feature",
                        "criteria": [
                            {
                                "text": "A move is stored.",
                                "proof": {"kind": "drive", "not_drivable": None},
                            }
                        ],
                        "non_goals": [],
                        "removed_tests": [],
                        "files": [],
                        "depends_on": ["Board lists the deals"],
                        "stateful": False,
                    },
                ],
            ),
        )
    elif case == "question":
        output = _stop(ScriptHandler(triage="question"))
    elif case == "review-fallback":
        output = _review_fallback()
    elif case == "failover":
        output = _with_quota_gap()
    else:
        return {"error": f"unknown case {case}"}
    return {"output": output}
