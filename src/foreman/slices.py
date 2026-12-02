"""The checked slice prefix on a large plan's parent branch."""

from typing import TYPE_CHECKING

from foreman.workspace import LargePlan, WorkspaceError, WorkState

if TYPE_CHECKING:
    from foreman.stage_output import PlanState
    from foreman.state import DeliveryResult, DeliveryState
    from foreman.workspace import Workspace


def batch(state: "DeliveryState | DeliveryResult") -> list[int]:
    plan = state.get("plan")
    return (
        plan.batch_issues
        if plan and plan.batch_issues and LargePlan.from_request(state["run"].request)
        else []
    )


def prefix(
    workspace: "Workspace", state: "DeliveryState | DeliveryResult", head: str | None
) -> list[tuple[int, str]]:
    children = batch(state)
    if not children or head is None or head == state["run"].base_sha:
        return []
    commits = workspace.slice_history(state["run"].base_sha, head)
    if not commits or commits[0][1] != state["run"].base_sha:
        raise WorkspaceError(
            "The parent branch does not first-parent descend from the admitted base."
        )
    checked: list[tuple[int, str]] = []
    for sha, parents, trailer in commits:
        if len(checked) == len(children):
            if trailer:
                raise WorkspaceError(
                    f"Unexpected slice trailer on combined repair {sha}."
                )
        else:
            child = children[len(checked)]
            if trailer != f"#{child}" or " " in parents:
                raise WorkspaceError(
                    f"The checked slice prefix requires Foreman-Slice: #{child} on {sha}."
                )
            checked.append((child, sha))
    return checked


def active(workspace: "Workspace", state: "DeliveryState") -> int | None:
    children = batch(state)
    if not children:
        return None
    from foreman.lane_workspace import LaneWorkspace

    if isinstance(workspace, LaneWorkspace):
        assert len(children) == 1
        return children[0]
    if "lane_build" in state:
        return None
    work = state.get("work", WorkState())
    completed = len(prefix(workspace, state, work.attempt_head or work.published_head))
    return children[completed] if completed < len(children) else None


def through(plan: "PlanState", child: int | None) -> "PlanState":
    if child is None:
        return plan
    end = plan.batch_issues.index(child) + 1
    return plan.model_copy(
        update={"batch_issues": plan.batch_issues[:end], "slices": plan.slices[:end]}
    )


def only(plan: "PlanState", child: int | None) -> "PlanState":
    if child is None:
        return plan
    index = plan.batch_issues.index(child)
    return plan.model_copy(
        update={"batch_issues": [child], "slices": [plan.slices[index]]}
    )
