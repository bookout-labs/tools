"""The inputs to Foreman's finding policy and the policy shared by every pass."""

import json
from typing import Annotated, Literal, get_args

from pydantic import Field, TypeAdapter, ValidationError
from typing_extensions import TypedDict

from foreman.contracts import Contract, InvalidOutput, Text

Likelihood = Literal["every run", "some runs", "only after a named unusual event"]
Cost = Literal[
    "wrong merge", "lost work", "halted run", "wasted spend", "misleading text"
]
Disposition = Literal["blocking", "note"]
CHECK_EVIDENCE = "check_evidence"
PR_EXPLANATION = "pr-explanation"
GLOSSARY_NAMING = "glossary-naming"

TABLE: dict[Likelihood, dict[Cost, Disposition]] = {
    "every run": {
        "wrong merge": "blocking",
        "lost work": "blocking",
        "halted run": "blocking",
        "wasted spend": "blocking",
        "misleading text": "note",
    },
    "some runs": {
        "wrong merge": "blocking",
        "lost work": "blocking",
        "halted run": "blocking",
        "wasted spend": "note",
        "misleading text": "note",
    },
    "only after a named unusual event": {
        "wrong merge": "blocking",
        "lost work": "blocking",
        "halted run": "note",
        "wasted spend": "note",
        "misleading text": "note",
    },
}


class Weight(TypedDict):
    path: Annotated[
        Text | None,
        Field(
            description="Concrete inputs and state that reach the finding, or null if none. Name any unusual event here."
        ),
    ]
    likelihood: Likelihood
    cost: Cost


def blocks(weight: Weight) -> bool:
    return (
        weight["path"] is not None
        and TABLE[weight["likelihood"]][weight["cost"]] == "blocking"
    )


def describe_weight(weight: Weight) -> str:
    return f"{weight['path'] or 'No concrete path'} / {weight['likelihood']} / {weight['cost']}"


class WeighedFindings(Contract):
    weights: list[Weight]


def weighing_prompt(findings: list[dict[str, object]]) -> str:
    costs: tuple[Cost, ...] = get_args(Cost)
    table = ["Likelihood | " + " | ".join(costs)]
    table.extend(
        " | ".join((likelihood, *(row[cost] for cost in costs)))
        for likelihood, row in TABLE.items()
    )
    evidence_rules = (
        " For a pr-explanation finding, state what the published body lacks or gets wrong. "
        "Merging a PR whose required explanation is incomplete or inaccurate is a wrong merge."
        if any(finding.get("id") == PR_EXPLANATION for finding in findings)
        else ""
    )
    if any(finding.get("id") == GLOSSARY_NAMING for finding in findings):
        evidence_rules += (
            " For a glossary-naming finding, name the deliberate reference and the missing glossary entry "
            "or duplicated term. Merging a PR with a glossary violation evidenced by that reference is a wrong merge."
        )
    return (
        "Re-weigh the findings from your last answer. Return one weight per listed finding, in the same order. "
        "Use the concrete inputs and state that reach it through the code as it stands. Set path to null if you cannot name "
        "a concrete path. Name the event in the path for 'only after a named unusual event'. Choose likelihood by how often "
        "a real run reaches the path. Cost describes the consequence: an incorrect change merges, work is lost, the run stops, "
        "spend goes to waste, or readers are misled. Foreman applies the following table. "
        "A finding with a null path is always a note."
        + evidence_rules
        + "\n\n"
        + "\n".join(table)
        + "\n\nFindings to weigh:\n"
        + json.dumps(findings)
    )


_FINDINGS = TypeAdapter(list[dict[str, object]])


def findings_to_weigh(stage: str, output: dict[str, object]) -> list[dict[str, object]]:
    return (
        [
            finding
            for finding in _FINDINGS.validate_python(output["findings"], strict=True)
            if finding.get("kind") != CHECK_EVIDENCE
        ]
        if stage in ("review", "spec_check")
        else []
    )


def apply_weights(
    stage: str, original: dict[str, object], answer: dict[str, object]
) -> dict[str, object]:
    try:
        weighed = WeighedFindings.model_validate(answer)
    except ValidationError as exc:
        raise InvalidOutput(
            f"Invalid finding weights: {exc.errors(include_input=False)[0]['msg']}"
        ) from exc
    if len(weighed.weights) != len(findings_to_weigh(stage, original)):
        raise InvalidOutput("Return one weight per finding.")
    weights = iter(weighed.weights)
    return {
        **original,
        "findings": [
            finding
            if finding.get("kind") == CHECK_EVIDENCE
            else {**finding, "weight": next(weights)}
            for finding in _FINDINGS.validate_python(original["findings"], strict=True)
        ],
    }
