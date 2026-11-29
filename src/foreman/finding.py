"""The inputs to Foreman's finding policy and the policy shared by every pass."""

import json
from typing import Annotated, Literal, cast, get_args

from pydantic import Field, ValidationError
from typing_extensions import TypedDict

from foreman.contracts import Contract, InvalidOutput, Text

Likelihood = Literal["every run", "some runs", "only after a named unusual event"]
Cost = Literal["wrong merge", "lost work", "halted run", "wasted spend", "misleading text"]
Disposition = Literal["blocking", "note"]

TABLE: dict[Likelihood, dict[Cost, Disposition]] = {
    "every run": {
        "wrong merge": "blocking", "lost work": "blocking", "halted run": "blocking",
        "wasted spend": "blocking", "misleading text": "note",
    },
    "some runs": {
        "wrong merge": "blocking", "lost work": "blocking", "halted run": "blocking",
        "wasted spend": "note", "misleading text": "note",
    },
    "only after a named unusual event": {
        "wrong merge": "blocking", "lost work": "blocking", "halted run": "note",
        "wasted spend": "note", "misleading text": "note",
    },
}


class Weight(TypedDict):
    path: Annotated[Text | None, Field(description="Concrete inputs and state that reach the finding, or null if none. Name any unusual event here.")]
    likelihood: Likelihood
    cost: Cost


def blocks(weight: Weight) -> bool:
    return weight["path"] is not None and TABLE[weight["likelihood"]][weight["cost"]] == "blocking"


def describe_weight(weight: Weight) -> str:
    return f"{weight['path'] or 'No concrete path'} / {weight['likelihood']} / {weight['cost']}"


class WeighedFindings(Contract):
    weights: list[Weight]


def weighing_prompt(findings: list[dict[str, object]]) -> str:
    costs: tuple[Cost, ...] = get_args(Cost)
    table = ["Likelihood | " + " | ".join(costs)]
    table.extend(" | ".join((likelihood, *(row[cost] for cost in costs))) for likelihood, row in TABLE.items())
    return (
        "Re-weigh the findings from your last answer. Return one weight per listed finding, in the same order. "
        "Use the concrete inputs and state that reach it through the code as it stands. Set path to null if you cannot name "
        "a concrete path. Name the event in the path for 'only after a named unusual event'. Choose likelihood by how often "
        "a real run reaches the path. Cost describes the consequence: an incorrect change merges, work is lost, the run stops, "
        "spend goes to waste, or readers are misled. Foreman applies the following table. "
        "A finding with a null path is always a note.\n\n"
        + "\n".join(table) + "\n\nFindings to weigh:\n" + json.dumps(findings)
    )


def finding_entries(stage: str, output: dict[str, object]) -> tuple[str, list[dict[str, object]]]:
    field = "criteria" if stage == "verify" else "findings"
    return field, cast(list[dict[str, object]], output[field])


def reported_findings(stage: str, output: dict[str, object]) -> list[dict[str, object]]:
    if stage not in ("review", "spec_check", "verify"):
        return []
    _, entries = finding_entries(stage, output)
    return [entry for entry in entries if entry["weight"] is not None]


def apply_weights(stage: str, original: dict[str, object], answer: dict[str, object]) -> dict[str, object]:
    try:
        weighed = WeighedFindings.model_validate(answer)
    except ValidationError as exc:
        raise InvalidOutput(f"Invalid finding weights: {exc.errors(include_input=False)[0]['msg']}") from exc
    if len(weighed.weights) != len(reported_findings(stage, original)):
        raise InvalidOutput("Return one weight per finding.")
    field, entries = finding_entries(stage, original)
    weights = iter(weighed.weights)
    return {**original, field: [{**entry, "weight": next(weights)} if entry["weight"] is not None else entry for entry in entries]}
