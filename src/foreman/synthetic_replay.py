"""Compare a checked trace with observations from a disposable replay rig."""

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, Protocol

from pydantic import BaseModel, JsonValue, TypeAdapter

from foreman.stage_output import spec_digest

Row = tuple[str, str, int]
Values = dict[str, JsonValue]
Mode = Literal["diagnostic", "unaided"]
Operation = Literal["preflight", "next", "replace"]
Exchange = Callable[[Operation, BaseModel | None], bytes]


class ExpectedOutcome(Protocol):
    @property
    def result(self) -> str: ...
    @property
    def saved_fields(self) -> Values: ...
    @property
    def effects(self) -> Values: ...


class ExpectedRow(ExpectedOutcome, Protocol):
    @property
    def stage(self) -> str: ...
    @property
    def step(self) -> str: ...
    @property
    def occurrence(self) -> int: ...
    @property
    def inputs(self) -> Values: ...
    @property
    def next_step(self) -> str | None: ...
    @property
    def stand_in(self) -> ExpectedOutcome | None: ...


class ExpectedTrace(Protocol):
    @property
    def rows(self) -> Sequence[ExpectedRow]: ...
    @property
    def final_result(self) -> str: ...


class ReplayModel(BaseModel, extra="forbid", strict=True):
    pass


class ReplayIdentity(ReplayModel):
    admission: str
    head: str
    trace: str
    fixture: str
    starting_state: str
    mode: Mode

    @property
    def filename(self) -> str:
        return f"{spec_digest(self.model_dump(mode='json'))}.json"


class Outcome(ReplayModel):
    result: str
    saved_fields: Values
    effects: Values


class Observation(Outcome):
    row: Row
    inputs: Values
    next_step: str | None
    causes: dict[str, Row]


class Terminal(ReplayModel):
    final_result: str


NEXT = TypeAdapter(Observation | Terminal)


class Replacement(ReplayModel):
    row: Row
    next_step: str | None
    outcome: Outcome


class Applied(ReplayModel):
    next_step: str | None
    residual_effects: Values


class Failure(ReplayModel):
    row: Row
    kind: Literal["first", "after a stand-in"]
    differences: list[str]
    affected_inputs: dict[str, Row]


class Substitution(ReplayModel):
    replacement: Replacement
    applied: Applied


class ReplayReport(ReplayModel):
    identity: ReplayIdentity
    observations: list[Observation]
    failures: list[Failure]
    stand_ins: list[Substitution]
    unexercised: list[Row]
    final_result: str
    expected_final_result: str

    @property
    def passed(self) -> bool:
        return (
            not self.failures
            and not self.stand_ins
            and not self.unexercised
            and self.final_result == self.expected_final_result
        )


class SealedReplay(ReplayModel):
    report: ReplayReport
    digest: str


def row_id(row: ExpectedRow) -> Row:
    return row.stage, row.step, row.occurrence


def drawn_replacement(row: ExpectedRow) -> Replacement | None:
    stand_in = row.stand_in
    if stand_in is None:
        return None
    return Replacement(
        row=row_id(row),
        next_step=row.next_step,
        outcome=Outcome(
            result=stand_in.result,
            saved_fields=stand_in.saved_fields,
            effects=stand_in.effects,
        ),
    )


def matches(expected: JsonValue, actual: JsonValue) -> bool:
    if isinstance(expected, dict) and expected.keys() == {"$type"}:
        return (
            expected["$type"]
            == {
                str: "string",
                list: "array",
                dict: "object",
                bool: "boolean",
                int: "integer",
                float: "number",
                type(None): "null",
            }[type(actual)]
        )
    if isinstance(expected, dict) and isinstance(actual, dict):
        return expected.keys() == actual.keys() and all(
            matches(value, actual[key]) for key, value in expected.items()
        )
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(
            matches(left, right) for left, right in zip(expected, actual, strict=True)
        )
    return type(expected) is type(actual) and expected == actual


def differences(expected: Values, actual: Values) -> list[str]:
    return sorted(
        key
        for key in expected.keys() | actual.keys()
        if key not in expected
        or key not in actual
        or not matches(expected[key], actual[key])
    )


def compare(
    identity: ReplayIdentity, trace: ExpectedTrace, exchange: Exchange
) -> ReplayReport:
    remaining = {row_id(row): row for row in trace.rows}
    observations: list[Observation] = []
    failures: list[Failure] = []
    stand_ins: dict[Row, Substitution] = {}
    position = {key: index for index, key in enumerate(remaining)}
    last = -1
    while isinstance(
        observed := NEXT.validate_json(exchange("next", None)), Observation
    ):
        observations.append(observed)
        key = observed.row
        expected = remaining.pop(key, None)
        if expected is None:
            failures.append(
                Failure(
                    row=key,
                    kind="first",
                    differences=["unexpected row"],
                    affected_inputs={},
                )
            )
            continue
        inputs = differences(expected.inputs, observed.inputs)
        changes = [f"inputs.{name}" for name in inputs]
        if expected.result != observed.result:
            changes.append("result")
        if expected.next_step != observed.next_step:
            changes.append("next_step")
        changes += [
            f"saved_fields.{name}"
            for name in differences(expected.saved_fields, observed.saved_fields)
        ]
        changes += [
            f"effects.{name}"
            for name in differences(expected.effects, observed.effects)
        ]
        if position[key] < last:
            changes.append("route order")
        last = max(last, position[key])
        if not changes:
            continue
        affected = {
            name: source
            for name in inputs
            if (source := observed.causes.get(name)) in stand_ins
        }
        failures.append(
            Failure(
                row=key,
                kind="after a stand-in" if affected else "first",
                differences=changes,
                affected_inputs=affected,
            )
        )
        if (
            identity.mode == "diagnostic"
            and (replacement := drawn_replacement(expected)) is not None
        ):
            applied = Applied.model_validate_json(exchange("replace", replacement))
            stand_ins[key] = Substitution(replacement=replacement, applied=applied)
    return ReplayReport(
        identity=identity,
        observations=observations,
        failures=failures,
        stand_ins=list(stand_ins.values()),
        unexercised=list(remaining),
        final_result=observed.final_result,
        expected_final_result=trace.final_result,
    )


def recover(path: Path, identity: ReplayIdentity) -> SealedReplay | None:
    try:
        sealed = SealedReplay.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return None
    if sealed.report.identity != identity or sealed.digest != spec_digest(
        sealed.report.model_dump(mode="json")
    ):
        raise ValueError(
            "The saved replay report does not match its identity and seal."
        )
    return sealed


def seal(path: Path, report: ReplayReport) -> SealedReplay:
    sealed = SealedReplay(
        report=report, digest=spec_digest(report.model_dump(mode="json"))
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(sealed.model_dump_json().encode())
            pending.flush()
            os.fsync(pending.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return sealed
