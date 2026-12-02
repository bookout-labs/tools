"""Receipt-bound drawing questions and answers for parallel Implement."""

from typing import NamedTuple

from foreman.lanes import BuildLane, LanePlan
from foreman.stage_output import HumanAnswer, HumanPrompt, spec_digest
from foreman.state import DeliveryResult, DeliveryState, DeliveryUpdate
from foreman.workspace import LargePlan


class LaneQuestion(NamedTuple):
    lane: str
    child: int | None
    prompt: HumanPrompt
    answer: str | None


def lane_drawing(state: DeliveryState | DeliveryResult) -> str:
    selection = LargePlan.from_request(state["run"].request)
    assert selection is not None
    return selection.drawing


def revisions(
    state: DeliveryState | DeliveryResult, lane: BuildLane, child: int
) -> list[str]:
    # The receipt ID binds the reservation's worktree fingerprint, including branch and attempt parent.
    return [
        spec_digest(
            [
                "implement",
                state["review"].review_run_id,
                state["run"].target(),
                lane_drawing(state),
                lane.id,
                child,
                receipt,
            ]
        )
        for row in state.get("attempts", [])
        if row.get("slice_issue") == child
        and row["stage"] == "implement"
        and row["outcome"] == "ran"
        and (receipt := row.get("attempt_id"))
    ]


def trace_revisions(state: DeliveryState | DeliveryResult) -> list[tuple[str, str]]:
    return [
        (
            row["stage"],
            spec_digest(
                [
                    "implement",
                    state["review"].review_run_id,
                    state["run"].target(),
                    lane_drawing(state),
                    row["stage"],
                    receipt,
                ]
            ),
        )
        for row in state.get("attempts", [])
        if row["stage"] in {"trace_write", "trace_check"}
        and row["outcome"] == "ran"
        and (receipt := row.get("attempt_id"))
    ]


def lane_questions(
    state: DeliveryState | DeliveryResult, plan: LanePlan
) -> list[LaneQuestion]:
    build = state.get("lane_build")
    if build is None:
        return []
    answers = {
        row.get("revision"): row
        for row in state["plan"].human_qa
        if row["stage"] == "implement"
    }
    questions: list[LaneQuestion] = []
    for lane in plan.lanes:
        cursor = build.cursors[lane.id]
        for index, item in enumerate(lane.slices):
            assert item.issue is not None
            open_text = cursor.question if index == cursor.next.slice else ""
            if not answers and not open_text:
                continue
            markers = revisions(state, lane, item.issue)
            for revision in markers:
                if (saved := answers.get(revision)) is not None:
                    prompt = HumanPrompt(
                        stage="implement", question=saved["question"], revision=revision
                    )
                    questions.append(
                        LaneQuestion(lane.id, item.issue, prompt, saved["answer"])
                    )
            if open_text:
                prompt = HumanPrompt(
                    stage="implement", question=open_text, revision=markers[-1]
                )
                questions.append(LaneQuestion(lane.id, item.issue, prompt, None))
    if (trace := build.trace) is not None and (trace.question or answers):
        markers = trace_revisions(state)
        for _, revision in markers:
            if (saved := answers.get(revision)) is not None:
                prompt = HumanPrompt(
                    stage="implement", question=saved["question"], revision=revision
                )
                questions.append(LaneQuestion("trace", None, prompt, saved["answer"]))
        if trace.question:
            prompt = HumanPrompt(
                stage="implement", question=trace.question, revision=markers[-1][1]
            )
            questions.append(LaneQuestion("trace", None, prompt, None))
    return questions


def latest_replies(prompts: list[HumanPrompt], comments: list[str]) -> dict[str, str]:
    return {
        prompt.revision: reply
        for prompt in prompts
        if prompt.revision is not None
        if (
            reply := next(
                (
                    answer
                    for comment in reversed(comments)
                    if (answer := prompt.answer_in(comment)) is not None
                ),
                None,
            )
        )
        is not None
    }


def save_replies(
    state: DeliveryState, questions: list[LaneQuestion], replies: dict[str, str]
) -> DeliveryUpdate:
    if not replies:
        return {}
    build, plan = state.get("lane_build"), state["plan"]
    assert build is not None
    cursors, answers = dict(build.cursors), list(plan.human_qa)
    trace = build.trace
    for lane, child, prompt, saved in questions:
        if (
            saved is None
            and prompt.revision is not None
            and (reply := replies.get(prompt.revision)) is not None
        ):
            answers.append(
                HumanAnswer(
                    stage="implement",
                    question=prompt.question,
                    answer=reply,
                    revision=prompt.revision,
                )
            )
            if child is None:
                assert trace is not None
                trace = trace.model_copy(update={"question": ""})
            else:
                cursors[lane] = cursors[lane].model_copy(update={"question": ""})
    return {
        "plan": plan.model_copy(update={"human_qa": answers}),
        "lane_build": build.model_copy(update={"cursors": cursors, "trace": trace}),
    }
