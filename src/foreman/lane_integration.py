"""Check the combined tree and reconcile its publication on the parent branch."""

import os
import shlex
from typing import TYPE_CHECKING

from foreman.check_output import CheckOutput, ReportUnreadable
from foreman.lane_tree import assemble_tree, integration_sources
from foreman.lane_workspace import visible_tests
from foreman.lanes import LanePlan, pinned_lanes
from foreman.outcomes import Halt, stopped
from foreman.pr_explanation import combine_implementations
from foreman.proof import digest, weakened
from foreman.publication import commit_message
from foreman.redaction import register_public_run_ids
from foreman.stage_output import ImplementOutput
from foreman.state import ChecksState, DeliveryState, DeliveryUpdate
from foreman.workspace import ImplementationRejected, LiveWorkspace, Workspace, ended

if TYPE_CHECKING:
    from foreman.steps import StageRun


def projection_failure(
    workspace: Workspace, plan: LanePlan, base: str, tree: str, output: CheckOutput
) -> str:
    if command := plan.integration.projection_check:
        result = workspace.run(shlex.join(command), base=base, log=output)
        if result or workspace.tree(None) != tree:
            return f"Projection {ended(result)} or changed the candidate tree.\n\n{output.text}"
    return ""


def integration_checks(
    state: DeliveryState, run: "StageRun", plan: LanePlan
) -> ChecksState:
    assert "lane_build" in state
    workspace, base, build = run.workspace, state["run"].base_sha, state["lane_build"]
    assert isinstance(workspace, LiveWorkspace)
    sources, confirmed = integration_sources(workspace, base, plan, build)
    tree = assemble_tree(workspace, base, sources)
    combined = workspace.commit_tree(
        tree, (base,), "Foreman combined checkout", stable=True
    )
    receipts = {
        child: receipt
        for cursor in build.cursors.values()
        for child, receipt in cursor.accepted_receipts.items()
    }
    journal = run.dispatch("implement", state, "").journal
    paths: set[str] = set()
    declarations: dict[str, str] = {}
    if receipts:
        assert journal is not None
        assembled = workspace.tree_entries(tree)
        for child, head in confirmed.items():
            proof = visible_tests(workspace, head, {child: head}, receipts, journal)
            source = workspace.tree_entries(head)
            for path in proof.paths:
                key = os.fsencode(path)
                if key not in source or assembled.get(key) != source[key]:
                    raise ImplementationRejected(
                        f"Accepted test {path} from slice #{child} at {head} differs in the combined tree."
                    )
            paths.update(proof.paths)
            for test, label in proof.declarations.items():
                if (prior := declarations.setdefault(test, label)) != label:
                    raise ImplementationRejected(
                        f"Test {test} is declared for both {prior} and {label}."
                    )
    output = CheckOutput(run.check_log)
    with workspace.detached_checkout(combined) as root:
        candidate = LiveWorkspace(
            root,
            workspace.repo,
            clone=workspace.clone,
            clones=workspace.clones,
            related=workspace.related,
            scratch=workspace.scratch,
            containers=workspace.containers,
        )
        try:
            candidate.prepare_container(base=base, log=output)
            if candidate.tree(None) != tree:
                raise ImplementationRejected(
                    "Repository setup changed the combined candidate tree."
                )
            if command := plan.integration.regenerate:
                result = candidate.run(shlex.join(command), base=base, log=output)
                regenerated = candidate.tree(None)
                changed = candidate.changed_files(tree, regenerated)
                if outside := sorted(
                    changed.difference(plan.integration.generated_files).union(
                        changed.intersection(paths)
                    )
                ):
                    raise ImplementationRejected(
                        f"Regeneration changed paths outside its ownership: {', '.join(outside)}."
                    )
                if result:
                    raise ReportUnreadable(
                        f"Regeneration {ended(result)}.\n\n{output.text}"
                    )
                tree = regenerated
            evidence = candidate.check(base=base, log=output)
            if evidence.exit or candidate.tree(None) != tree:
                raise ReportUnreadable(
                    f"Repository check {ended(evidence.exit)} or changed the combined tree.\n\n"
                    f"{output.failure(evidence)}"
                )
            checks = state["checks"].model_copy(
                update={
                    "base_tests": state["checks"].base_tests or {},
                    "acceptance_tests": sorted(paths),
                    "accepted_digest": digest(root, sorted(paths)),
                    "equivalent_mutations": {
                        mutation: reason
                        for cursor in build.cursors.values()
                        for mutation, reason in cursor.checks.equivalent_mutations.items()
                    },
                }
            )
            if problem := weakened(
                candidate,
                checks,
                state["plan"],
                candidate.changed_files(base, tree),
                evidence,
                declarations,
            ):
                raise ReportUnreadable(problem)
            if problem := projection_failure(candidate, plan, base, tree, output):
                raise ReportUnreadable(problem)
        finally:
            candidate.remove_container()
    return checks.model_copy(
        update={
            "checked_tree": tree,
            "verify": "pass",
            "check_exit_code": 0,
            "failure_output": "",
        }
    )


def prepare_integration(
    state: DeliveryState, run: "StageRun", plan: LanePlan
) -> DeliveryUpdate:
    assert "work" in state
    work, checks = state["work"], state["checks"]
    try:
        checked = integration_checks(state, run, plan)
    except (ImplementationRejected, ReportUnreadable) as exc:
        failures = checks.verify_failures + int(isinstance(exc, ReportUnreadable))
        checks = checks.model_copy(
            update={"verify_failures": failures, "failure_output": str(exc)}
        )
        code = (
            Halt.failed_check_cap
            if run.failed_checks(checks) >= run.max_rounds
            else Halt.implementation_rejected
        )
        return {**stopped(code, str(exc)), "checks": checks}
    return {
        "checks": checked,
        "work": work.model_copy(update={"attempt_head": state["run"].base_sha}),
    }


def commit_integration(state: DeliveryState, run: "StageRun") -> DeliveryUpdate:
    assert "work" in state and "lane_build" in state
    review = state["review"]
    register_public_run_ids((review.review_run_id,))
    work, checks, workspace = state["work"], state["checks"], run.workspace
    assert isinstance(workspace, LiveWorkspace)
    plan = pinned_lanes(workspace, state)
    assert plan is not None
    build = state["lane_build"]
    parents = [work.attempt_head]
    for lane in plan.lanes:
        cursor = build.cursors[lane.id]
        head = cursor.work.published_head
        if head is None or workspace.remote_head(cursor.work.branch) != head:
            return stopped(
                Halt.implementation_rejected,
                f"Lane {lane.id} no longer confirms tip {head}.",
            )
        parents.append(head)
    model = next(
        (
            build.cursors[lane.id].model
            for lane in reversed(plan.lanes)
            if build.cursors[lane.id].model
        ),
        None,
    )
    if model is None:
        return stopped(
            Halt.publication_model_missing,
            "Publication needs an accepted lane builder model.",
        )
    message = (
        commit_message(state, model) + f"\nForeman-Integration: {review.review_run_id}"
    )
    observed = workspace.inspect()
    if not observed.clean or observed.branch != work.branch:
        return stopped(
            Halt.dirty_worktree,
            f"Restore the clean parent checkout on {work.branch}. It is preserved.",
        )
    if observed.head == parents[0]:
        head = workspace.commit_tree(checks.checked_tree, parents, message)
        workspace.fast_forward(head)
        observed = workspace.inspect()
    if (
        not observed.clean
        or workspace.tree(observed.head) != checks.checked_tree
        or not workspace.committed(parents, message)
    ):
        return stopped(
            Halt.dirty_worktree,
            "HEAD differs from the expected checked integration commit. It is preserved.",
        )
    builders = [
        row
        for row in state.get("attempts", [])
        if row["stage"] == "implement"
        and row.get("slice_issue") is not None
        and row["outcome"] == "ran"
    ]
    contributors = list(
        dict.fromkeys(row["model"] for row in builders if row["model"] is not None)
    )
    attempts = {row.get("slice_issue"): row.get("attempt_id") for row in builders}
    journal = run.dispatch("implement", state, "").journal
    implementations: list[str] = []
    if journal is not None:
        for lane in plan.lanes:
            for item in lane.slices:
                if attempt := attempts.get(item.issue):
                    receipt = journal.read(attempt)
                    if not isinstance(receipt, bool):
                        implementations.append(
                            ImplementOutput.model_validate(
                                receipt.outcome.output
                            ).implementation
                        )
    return {
        "work": work.model_copy(update={"head_sha": observed.head}),
        "models_used": {**state.get("models_used", {}), "implement": model},
        "implement_models": contributors,
        "implementation": combine_implementations(implementations),
        "checks": checks.model_copy(update={"verified_head": observed.head}),
    }
