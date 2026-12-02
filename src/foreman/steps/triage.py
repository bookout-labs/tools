"""Triage: admit one issue against its pinned repository and route it to research or planning."""

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from foreman.contracts import InvalidOutput
from foreman.dispatch import DISPATCH
from foreman.doctor import NotReady, admitted
from foreman.github import (
    BOT_LOGIN,
    ForgeError,
    is_batch_child,
    reread_git,
    unmet_prerequisites,
)
from foreman.outcomes import Halt, stopped
from foreman.stage_output import load_stored_slice, merge_marker
from foreman.state import DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, human_stop
from foreman.workspace import WorkspaceError, LargePlan

HALTS = [
    Halt.missing_slice,
    Halt.skill_missing,
    Halt.invalid_output,
    Halt.git_failed,
    Halt.not_ready,
]
ROUTES = ("question", "plan", "supplied_slice", "cancelled", "halted")


def admit(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    target = state["run"]
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    if target.base_sha:
        return {}
    repo, number = target.repo, target.issue
    assert number is not None
    forge, workspace = run.forge, run.workspace
    review = state["review"]
    try:
        issue = forge.load_issue(repo, number)
        if (issue["repo"].lower(), issue["number"]) != (repo.lower(), number):
            return stopped(
                Halt.invalid_output,
                "foreign_repository: issue identity differs from the requested assignment.",
            )
        app_filed = issue["author"].casefold() == BOT_LOGIN.casefold()
        if is_batch_child(issue["author"], issue["body"]):
            return {
                "stop": "blocked",
                "halt_detail": f"#{number} is built by its parent run.",
            }
        plan = state["plan"].model_copy(
            update={"issue_kind": "slice" if "slice" in issue["labels"] else "parent"}
        )
        if LargePlan.from_body(issue["body"]):
            assert run.start is not None
            if (
                plan.issue_kind != "parent"
                or issue["author"].casefold() != run.start.human_login.casefold()
            ):
                raise InvalidOutput(
                    "Select a large plan on a parent issue authored by the configured human."
                )
            plan = plan.model_copy(update={"triage": "plan"})
        item = None
        if plan.issue_kind == "slice":
            try:
                item = load_stored_slice(issue["body"])
            except InvalidOutput as exc:
                return stopped(Halt.missing_slice, str(exc))
            if item.kind == "revert" and not (
                app_filed
                and (sha := run.reverts(repo, number))
                and sha == item.merge_commit_sha
                and merge_marker("revert", repo, sha) in issue["body"]
            ):
                return stopped(
                    Halt.invalid_output,
                    f"#{number} carries a revert slice that no Foreman run filed for its merge commit.",
                )
            plan = plan.model_copy(
                update={"slice": item.record(), "work_kind": item.work_kind}
            )
            if item.settled_rulings and app_filed:
                plan = plan.model_copy(
                    update={"spec_history": {"settled": item.settled_rulings}}
                )
                review = review.model_copy(
                    update={
                        "settled_rulings": [
                            ruling.record() for ruling in item.settled_rulings
                        ]
                    }
                )
        workspace.validate_origin(issue["repo"])
        blockers = forge.blockers(repo, number)
        if detail := unmet_prerequisites(
            forge, repo, blockers, item, run.production_confirmation
        ):
            return {"stop": "blocked", "halt_detail": detail}
        base = forge.default_branch(repo)
        pinned = workspace.pin_base(base, observe=reread_git)
        assert run.greens is not None
        pinned_contract, related = admitted(
            workspace, forge, repo, pinned, run.greens, run.check_log
        )
    except InvalidOutput as exc:
        return stopped(Halt.invalid_output, str(exc))
    except NotReady as exc:
        return stopped(Halt.not_ready, exc.halt_detail())
    except (ForgeError, WorkspaceError) as exc:
        return stopped(Halt.git_failed, str(exc))
    request = issue["title"] + ("\n\n" + issue["body"] if issue["body"] else "")
    if target.request:
        request += f"\n\nOperator context:\n{target.request}"
    return {
        "run": target.model_copy(
            update={
                "repo": issue["repo"],
                "request": request,
                "base_branch": base,
                "base_sha": pinned,
            }
        ),
        "checks": state["checks"].model_copy(
            update={
                "check": pinned_contract.check,
                "verify_skill": pinned_contract.verify_skill,
                "test_report": pinned_contract.reports,
                "mutation": pinned_contract.mutation.command,
                "sample_cap": pinned_contract.mutation.sample_cap,
            }
        ),
        "plan": plan,
        "related": related,
        "review": review,
    }


def route(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if state["plan"].triage in ROUTES:
        return {}
    target = state["run"]
    update, _ = run.consult(
        DISPATCH,
        "triage",
        state,
        lambda plan: [target.repo.lower(), target.issue, target.base_sha],
    )
    plan = update.get("plan", state["plan"])
    if not (update.get("halt") or update.get("stop")):
        if plan.spec_rejection:
            update["plan"] = plan.model_copy(update={"triage": "plan"})
        elif plan.slice is not None:
            update["plan"] = plan.model_copy(update={"triage": "supplied_slice"})
    return update


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def outcome(state: DeliveryState) -> str:
        if state.get("halt") == Halt.not_ready:
            return Halt.not_ready
        if state.get("halt") or state.get("stop") == "blocked":
            return "halted"
        return "cancelled" if state.get("stop") == "cancelled" else state["plan"].triage

    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("admit", run.bind(admit))
        .add_node("route", run.bind(route))
        .add_conditional_edges(
            "admit",
            lambda state: (
                ended
                if (ended := outcome(state)) in ("not_ready", "cancelled", "halted")
                else "admitted"
            ),
            {"admitted": "route", "not_ready": END, "cancelled": END, "halted": END},
        )
        .add_conditional_edges("route", outcome, dict.fromkeys(ROUTES, END))
    )
    return run.compile(
        "triage", graph, {"halts": [halt.value for halt in HALTS], "retries": {}}
    )
