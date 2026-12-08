"""Worker contracts for the expected trace derived from an approved drawing."""

import json
from dataclasses import replace
from typing import TYPE_CHECKING, Annotated, Self

from pydantic import (
    Field,
    Json,
    JsonValue,
    PositiveInt,
    WithJsonSchema,
    model_validator,
)
from typing_extensions import override

from foreman.contracts import Contract, InvalidOutput, Text
from foreman.lane_questions import trace_revisions
from foreman.stage_output import (
    DispatchPlanRecord,
    StageOutput,
    StageUpdate,
    UpdateContext,
    parse_output,
    spec_digest,
)
from foreman.workspace import LargePlan

if TYPE_CHECKING:
    from foreman.dispatch import DispatchRun
    from foreman.state import DeliveryState


class TraceAddress(Contract):
    stage: Text
    step: Text
    occurrence: PositiveInt

    @property
    def key(self) -> tuple[str, str, int]:
        return self.stage, self.step, self.occurrence


# Structured worker output has closed objects. JSON text carries scenario-defined keys and types.
TraceValues = Annotated[Json[dict[str, JsonValue]], WithJsonSchema({"type": "string"})]


class TraceOutcome(Contract):
    result: Text
    saved_fields: TraceValues
    effects: TraceValues


class TraceRow(TraceAddress, TraceOutcome):
    citation: Text
    inputs: TraceValues
    next_step: Text | None
    stand_in: TraceOutcome | None
    gap: Text | None

    @model_validator(mode="after")
    def replacement_or_gap(self) -> Self:
        if (self.stand_in is None) == (self.gap is None):
            raise ValueError("Supply a stand-in or identify its gap.")
        return self


class TraceAnswer(StageOutput):
    human_question: Text | None

    @override
    def update(self, context: UpdateContext) -> StageUpdate:
        return {"human_question": self.human_question or ""}


class TraceDraft(TraceAnswer):
    final_result: Text | None
    rows: list[TraceRow]

    @model_validator(mode="after")
    def complete(self) -> Self:
        if self.human_question is None and (not self.final_result or not self.rows):
            raise ValueError("Supply the terminal result and the ordered trace.")
        unique_rows(self.rows)
        return self


class CheckedTrace(Contract):
    final_result: Text
    rows: list[TraceRow] = Field(min_length=1)

    @model_validator(mode="after")
    def complete(self) -> Self:
        unique_rows(self.rows)
        return self


class TraceDisposition(TraceAddress):
    expectation: Text | None
    citation: Text


class TraceCheck(TraceAnswer):
    checked_trace: CheckedTrace | None
    corrections: list[TraceDisposition]

    @model_validator(mode="after")
    def complete(self) -> Self:
        if (self.checked_trace is None) == (self.human_question is None):
            raise ValueError(
                "Supply the complete checked trace or ask a drawing question."
            )
        return self

    def covers(self, draft: TraceDraft) -> None:
        if self.checked_trace is None:
            return
        dispositions = [row.key for row in self.corrections]
        if len(dispositions) != len(draft.rows) or set(dispositions) != {
            row.key for row in draft.rows
        }:
            raise InvalidOutput("Give a disposition for every draft row exactly once.")
        final = {
            row.key: spec_digest(row.model_dump(exclude={"citation"}))
            for row in self.checked_trace.rows
        }
        original = {
            row.key: spec_digest(row.model_dump(exclude={"citation"}))
            for row in draft.rows
        }
        for row in self.corrections:
            if row.expectation is None and final.get(row.key) != original[row.key]:
                raise InvalidOutput(f"Name the changed expectation for {row.key}.")


def unique_rows(rows: list[TraceRow]) -> None:
    if len({row.key for row in rows}) != len(rows):
        raise ValueError("Each stage, step and occurrence identifies one row.")


def trace_dispatch(
    dispatch: "DispatchRun", state: "DeliveryState", stage: str
) -> "DispatchRun":
    def draft() -> dict[str, object]:
        build = state.get("lane_build")
        assert build and build.trace and dispatch.journal is not None
        receipt = dispatch.journal.read(build.trace.writer_receipt)
        assert not isinstance(receipt, bool)
        return receipt.outcome.output

    def prepare() -> DispatchPlanRecord:
        selection = LargePlan.from_request(state["run"].request)
        assert selection is not None
        pinned: dict[str, object] = dict(
            selection.trace_inputs(dispatch.workspace, state["run"].base_sha)
        )
        if stage == "trace_check":
            pinned["trace_draft"] = draft()
        markers = {
            revision for name, revision in trace_revisions(state) if name == stage
        }
        rulings = [
            row for row in state["plan"].human_qa if row.get("revision") in markers
        ]
        plan = dispatch.plan
        instruction = (
            f"{plan['instruction']}\n\nApproved drawing commit: {selection.drawing}."
            "\nPinned plan files are path/content pairs.\n\nPinned inputs:\n"
            + json.dumps(pinned)
        )
        if rulings:
            instruction += "\n\nDrawing clarifications:\n" + json.dumps(rulings)
        return {**plan, "instruction": instruction, "read_roots": []}

    def validate(
        plan: DispatchPlanRecord, model: str, output: dict[str, object]
    ) -> None:
        parse_output(TraceCheck, output).covers(parse_output(TraceDraft, draft()))

    return replace(
        dispatch,
        prepare=prepare,
        validate=validate if stage == "trace_check" else dispatch.validate,
    )
