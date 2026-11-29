"""Research: answer the issue's question from the pinned base and confirm one answer comment."""

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from foreman.dispatch import DISPATCH
from foreman.github import ForgeError, owned_comments, reread
from foreman.outcomes import Halt, stopped
from foreman.stage_output import spec_digest
from foreman.state import DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, human_stop

HALTS = [Halt.git_failed, Halt.publication_unreconciled]


def answer(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run, "research")).get("stop"):
        return stop
    if state.get("research"):
        return {}
    target = state["run"]
    update, _ = run.consult(DISPATCH, "research", state, lambda plan: [target.repo.lower(), target.issue, target.base_sha])
    return update


def post(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    target, text = state["run"], state.get("research", "")
    repo, issue = target.repo, target.issue
    assert issue is not None
    marker = f"<!-- foreman answer {spec_digest([repo.lower(), issue, target.base_sha, text])} -->"

    def observe():
        return owned_comments(run.forge, repo, issue, marker)

    try:
        found = reread(observe)
    except ForgeError as exc:
        return stopped(Halt.git_failed, f"The issue comments could not be read ({exc}).", "post")
    detail = ""
    if not found:
        error = None
        try:
            run.forge.comment_issue(repo, issue, text, marker=marker)
        except ForgeError as exc:
            if exc.rejected:
                return stopped(Halt.publication_unreconciled, f"GitHub shows 0 comments with the App's answer marker. The write failed ({exc}).", "post")
            error = exc
            detail = f" The write failed ({exc})."
        try:
            found = reread(observe, lagging=(lambda comments: not comments) if error is None or error.unanswered else None)
        except ForgeError as exc:
            return stopped(Halt.publication_unreconciled, f"The answer could not be confirmed ({exc}).", "post")
    if len(found) == 1:
        return {"stop": "answered"}
    return stopped(Halt.publication_unreconciled, f"GitHub shows {len(found)} comments with the App's answer marker.{detail}", "post")


def compile_stage(run: StageRun) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def after_answer(state: DeliveryState) -> str:
        return "halted" if state.get("halt") else "cancelled" if state.get("stop") == "cancelled" else "answer"

    declarations: dict[str, object] = {"halts": [halt.value for halt in HALTS], "retries": {}}
    graph = (StateGraph[DeliveryState, None, StageInput, DeliveryState](DeliveryState, input_schema=StageInput, output_schema=DeliveryState)
            .add_node("answer", run.bind(answer))
            .add_node("post", run.bind(post))
            .add_conditional_edges("answer", after_answer, {"answer": "post", "cancelled": END, "halted": END})
            .add_conditional_edges("post", lambda state: "halted" if state.get("halt") else "answered",
                                   {"answered": END, "halted": END})
            )
    return run.compile("research", graph, declarations)
