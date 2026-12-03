import json

from foreman.delivery import stage_text
from foreman.dry_run import DryRun
from foreman.github import PullRequest
from foreman.stage_output import (
    DispatchPlan,
    PlanState,
    ReviewState,
    SpecCandidate,
    SpecRound,
)
from foreman.stages import STAGES
from foreman.state import ChecksState, RunState
from foreman.worker import assignment
from foreman.workspace import WorkState
from test_runner import EMPTY_SLICE, FINDING
from tests import unittest


def evidence_state(workspace):
    base, head, previous = "a" * 40, workspace.head, "c" * 40
    policy = "Reject duplicate items on save and keep the original item. "
    spec = "\n".join(
        f"{step + 1}. {policy} Show the submitted item and the rejection in the audit log."
        for step in range(24)
    )
    candidate = SpecCandidate(
        slices=[EMPTY_SLICE],
        spec=spec,
        work_kind="feature",
        author={"stage": "spec", "model": "gpt-6.2-sol-high", "family": "gpt"},
        target={"repo": "example/items", "issue": 8, "base": base},
    )
    earlier = candidate.model_copy(
        update={"spec": f"{spec}\nThe earlier candidate had its own fallback path."}
    )
    rounds = [
        SpecRound(candidate=draft.record(), findings=[], notes=[])
        for draft in (earlier, candidate)
    ]
    rule = {
        "id": "issue:8:scope",
        "text": "Keep rejected items visible in the current session until the user dismisses them.",
    }
    plan = candidate.update(
        PlanState(spec_history={"rounds": rounds, "settled": [rule]}), single=True
    )
    finding = {
        **FINDING,
        "ruling_id": rule["id"],
        "evidence": "The committed fixture shows a rejected item disappears when the rejection notice closes.",
        "summary": "A rejected item disappears from the current session when the user closes the rejection notice.",
    }
    changed = {
        **finding,
        "evidence": "On the new head the rejected item stays visible but its audit entry is missing.",
    }
    review = ReviewState(
        review="changes",
        reviewed_head=head,
        settled_rulings=[rule],
        findings=[changed],
        review_findings=[
            {
                "reviewed_head": previous,
                "base": base,
                "findings": [finding],
                "passes": ["a", "b", "c"],
            },
            {
                "reviewed_head": "d" * 40,
                "base": base,
                "findings": [finding, changed],
                "passes": ["a", "b", "c"],
            },
            {
                "reviewed_head": head,
                "base": base,
                "findings": [finding, changed],
                "passes": ["a"],
            },
        ],
    )
    target = PullRequest(
        number=12,
        state="OPEN",
        headRefOid=head,
        baseRefOid=base,
        headRefName=workspace.branch,
        baseRefName="main",
        autoMergeRequest=None,
    )
    return {
        "run": RunState(repo="example/items", issue=8, base_sha=base),
        "checks": ChecksState(verified_head=head),
        "work": WorkState(branch=workspace.branch, published_head=head),
        "plan": plan,
        "review": review,
        "dispatch_plan": DispatchPlan(
            models=[], instruction="", methods=[], scope=None, target=target
        ).record(),
    }


def stage_prompt(stage, state, workspace, *, project=True):
    row = STAGES[stage]
    instruction = (
        stage_text(stage) + row.prepare(state, workspace, workspace).instruction
    )
    worker_state = row.project(state, workspace)[0] if project else state
    return assignment(stage, worker_state, instruction, None)


def has_reference(value):
    if isinstance(value, dict):
        return "$ref" in value or any(has_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(has_reference(item) for item in value)
    return False


class StageEvidenceTest(unittest.TestCase):
    def expand_references(self, root):
        def expand(value):
            if isinstance(value, dict):
                if set(value) == {"$ref"}:
                    pointer = value["$ref"]
                    target = root
                    for part in pointer.removeprefix("#/").split("/"):
                        key = part.replace("~1", "/").replace("~0", "~")
                        target = (
                            target[int(key)]
                            if isinstance(target, list)
                            else target[key]
                        )
                    self.assertFalse(
                        has_reference(target), f"{pointer} contains a nested $ref"
                    )
                    return target
                return {key: expand(item) for key, item in value.items()}
            if isinstance(value, list):
                return [expand(item) for item in value]
            return value

        return expand(root)

    def test_review_and_repair_prompts_keep_all_evidence_in_less_space(self):
        workspace = DryRun(branch="foreman-review")
        state = evidence_state(workspace)
        for stage in ("implement", "implement_tests", "review"):
            with self.subTest(stage=stage):
                original = stage_prompt(stage, state, workspace, project=False)
                compact = stage_prompt(stage, state, workspace)
                self.assertLess(len(compact.encode()), len(original.encode()))
                evidence = json.loads(compact.split("\n\nDelivery state:\n", 1)[1])
                expected = json.loads(original.split("\n\nDelivery state:\n", 1)[1])
                self.assertEqual(self.expand_references(evidence), expected)
                if stage in ("implement", "implement_tests"):
                    self.assertEqual(
                        evidence["plan"]["slice"], expected["plan"]["slice"]
                    )
                if stage == "implement":
                    self.assertEqual(
                        evidence["review"]["findings"], expected["review"]["findings"]
                    )
                if stage in ("implement", "review"):
                    self.assertEqual(
                        compact.count(
                            state["review"].review_findings[0]["findings"][0][
                                "evidence"
                            ]
                        ),
                        1,
                    )
                    self.assertIn(
                        state["review"].review_findings[0]["reviewed_head"], compact
                    )
                    self.assertIn(state["review"].reviewed_head, compact)
                    self.assertIn(state["review"].settled_rulings[0]["text"], compact)
                self.assertIn(state["checks"].verified_head, compact)
