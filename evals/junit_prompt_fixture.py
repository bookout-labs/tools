"""Print the synthetic 54-case fixture for foreman.token_audit prompts."""

import json

from foreman.delivery import stage_text
from foreman.state import ChecksState, PlanState, ReviewState, RunState, VerifyState
from foreman.workspace import WorkState


def main() -> None:
    head = "b" * 40
    tests = {
        json.dumps(
            [
                f"tests/test_{area}.py",
                ["pytest", f"tests.test_{area}"],
                f"tests.test_{area}",
                f"test_{behavior}[{mode}]",
            ]
        ): {"passed": 1, "failed": 0, "skipped": 0}
        for area in (
            "admission",
            "inventory",
            "retention",
            "recovery",
            "status",
            "verification",
        )
        for behavior in (
            "reads_pinned_inputs",
            "preserves_existing_rows",
            "reports_the_observed_result",
        )
        for mode in ("local", "staging", "production")
    }
    state = {
        "run": RunState(
            repo="example/delivery",
            issue=236,
            request="Reject expired items at intake.",
            base_sha="a" * 40,
            workspace="/replay/foreman/checkout",
        ).model_dump(),
        "plan": PlanState(
            slice={
                "title": "Reject expired items",
                "files": ["src/delivery/intake.py"],
                "stateful": False,
                "non_goals": [],
                "criteria": [
                    {
                        "text": "Intake rejects expired items with the existing error shape.",
                        "proof": {"kind": "test"},
                    }
                ],
                "removed_tests": [],
            }
        ).model_dump(),
        "work": WorkState(
            branch="236-reject-expired-items", published_head=head
        ).model_dump(),
        "checks": ChecksState(
            check="make check",
            test_report=["reports/junit.xml"],
            base_tests=tests,
            acceptance_tests=["tests/test_intake.py"],
            verified_head=head,
            check_exit_code=0,
            verify="pass",
        ).model_dump(),
        "verify": VerifyState(tested_head=head).model_dump(),
        "review": ReviewState().model_dump(),
    }
    samples = []
    for stage, pass_a in (
        ("implement_tests", False),
        ("implement", False),
        ("review", True),
        ("review", False),
        ("review", False),
    ):
        fields = {
            key: value for key, value in state.items() if key != "plan" or not pass_a
        }
        samples.append(
            {"stage": stage, "state": fields, "instruction": stage_text(stage)}
        )
    print(json.dumps(samples))


if __name__ == "__main__":
    main()
