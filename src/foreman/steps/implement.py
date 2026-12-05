"""Implement: publish exactly the tree that passed the target repository's checks."""

import re
from collections.abc import Callable
from uuid import uuid4

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from foreman import lane_integration
from foreman import proof as check_proof
from foreman import workspace as worktrees
from foreman.check_output import CheckOutput, ReportUnreadable
from foreman.contract import check_red
from foreman.dispatch import DISPATCH, DispatchResult
from foreman.github import ForgeError
from foreman.lane_wave import prepare_wave, run_wave
from foreman.lane_workspace import LaneProof, LaneWorkspace, slice_edit_problem
from foreman.lanes import pinned_lanes
from foreman.outcomes import Halt, stopped
from foreman.proof import survived
from foreman.publication import commit_message, publish_delivery
from foreman.redaction import redact, register_public_run_ids, register_public_shas
from foreman.review_round import history
from foreman.slices import active, batch, only, through
from foreman.stage_output import VerifyState
from foreman.state import FAILED, DeliveryState, DeliveryUpdate, LaneBuild, TraceCursor
from foreman.steps import StageInput, StageRun, follow, human_stop
from foreman.verify_evidence import checked_trace, pinned_rig

HALTS = [
    Halt.dirty_worktree,
    Halt.env_unavailable,
    Halt.git_failed,
    Halt.implementation_rejected,
    Halt.failed_check_cap,
    Halt.publish_failed,
    Halt.publication_model_missing,
    Halt.publication_unreconciled,
    Halt.base_check_failed,
    Halt.base_protected_changed,
]
VERDICTS = {
    "edit": ({"pass": "checked", "weakened": "checks_weakened"}, "check_failed"),
    "mutate": ({"survived": "mutation_survived"}, "mutations_caught"),
}


def prepare(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        if (
            stop.get("stop") == "cancelled"
            and (build := state.get("lane_build")) is not None
            and build.wave
        ):
            stop["lane_build"] = build.model_copy(update={"wave": []})
        return stop
    work = state.get("work", worktrees.WorkState())
    checks, target = state["checks"], state["run"]
    if (failures := run.failed_checks(checks)) >= run.max_rounds:
        # A failed Verify criterion counted the round that reached the cap, and Implement owns it (:530, :541).
        failed = "; ".join(
            item["criterion"]
            for item in state.get("verify", VerifyState()).criteria
            if item["result"] == "failed"
        )
        return stopped(
            Halt.failed_check_cap,
            f"The checks failed {failures} times. Verify last failed: {failed}",
        )
    workspace = run.workspace
    large = bool(batch(state))
    review_update: DeliveryUpdate = {}
    if not (run_id := state["review"].review_run_id):
        run_id = uuid4().hex
        register_public_run_ids((run_id,))
        review_update["review"] = state["review"].model_copy(
            update={"review_run_id": run_id}
        )
        state = {**state, **review_update}
    try:
        if work.attempt_head and not (
            work.head_sha and work.published_head == work.head_sha
        ):
            return {**run.reconcile_attempt(state), **review_update}
        if (
            work.base_merge is not None
            and not work.base_merge.head
            and not work.attempt_head
        ):
            # A conflict repair whose merge is unsaved: a prepare that stopped inside its base merge left it, so the re-entry
            # abandons it and merges again from the fetch (D10). Merge confirms a conflict only at the last reviewed head,
            # which is the attempt's parent.
            reviewed = (
                history({"rounds": state["review"].review_findings})
                .rounds[-1]
                .reviewed_head
            )
            workspace.abandon_merge(work.branch, reviewed, target.base_branch)
        before = workspace.inspect()
        if not before.clean:
            return stopped(
                Halt.dirty_worktree, "Unowned edits exist before this attempt."
            )
        title = redact(state["plan"].build_title(target.request))
        slug = (
            re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].rstrip("-")
            or "change"
        )
        branch = work.branch or f"{target.issue or '<issue>'}-{slug}-{run_id[:8]}"
        published = work.published_head if large else None
        pinned = published or target.base_sha
        if (
            large
            and work.branch
            and not work.repair_head
            and (before.branch, before.head) != (branch, pinned)
        ):
            return stopped(
                Halt.dirty_worktree,
                "The parent checkout is not at the confirmed head. It is preserved.",
            )
        workspace.create_branch(branch, target.base_branch, pinned=pinned)
        if (
            large
            and not published
            and (plan := pinned_lanes(workspace, state)) is not None
        ):
            from foreman.lane_steps import lane_steps

            parent = worktrees.WorkState(branch=branch, base=target.base_branch)
            state = {**state, "work": parent}
            build = state.get("lane_build", LaneBuild())
            trace = build.trace or TraceCursor()
            state = {**state, "lane_build": build.model_copy(update={"trace": trace})}
            if trace.digest and all(
                build.cursors[lane.id].next.slice == len(lane.slices)
                for lane in plan.lanes
            ):
                journal = run.dispatch("trace_check", state, "").journal
                try:
                    pinned_rig(state, workspace).preflight(
                        checked_trace(journal, trace.checker_receipt, trace.digest)
                    )
                except ValueError as exc:
                    return stopped(
                        Halt.env_unavailable,
                        f"Could not validate the pinned replay inputs: {exc}",
                    )
                integration = lane_integration.prepare_integration(state, run, plan)
                return {**integration, **review_update}
            wave = prepare_wave(state, run, plan, lane_steps(run, plan, branch))
            return {"work": parent, **wave, **review_update}
        if work.repair_head:
            workspace.refresh(branch, work.repair_head)
        workspace.prepare_container(base=target.base_sha, log=run.check_log)
        ready = workspace.inspect()
        if not ready.clean:
            return stopped(
                Halt.dirty_worktree,
                "The contract's setup commands changed tracked files. They are preserved.",
            )
        if large:
            active(
                workspace,
                {**state, "work": work.model_copy(update={"attempt_head": ready.head})},
            )
        if not work.branch and not work.repair_head and ready.head != pinned:
            return stopped(
                Halt.git_failed, "The new build branch must start at the pinned base."
            )
        if checks.base_tests is None:
            output = CheckOutput(run.check_log)
            checked = workspace.check(base=target.base_sha, log=output)
            if result := checked.exit:
                return stopped(
                    Halt.base_check_failed,
                    f"Check {checks.check!r} {worktrees.ended(result)} at the pinned base "
                    f"{target.base_sha}.\n\n{output.failure(checked)}",
                )
            checks = checks.model_copy(update={"base_tests": checked.report()})
        attempt = worktrees.WorkState(
            branch=branch,
            base=target.base_branch,
            attempt_head=ready.head,
            base_merge=work.base_merge,
            published_head=published,
        )
        if work.base_merge is None or work.base_merge.head:
            if work.repair_head and work.head_sha == work.repair_head:
                attempt = attempt.model_copy(
                    update={"built": True, "head_sha": work.head_sha}
                )
            update: DeliveryUpdate = {"work": attempt, "checks": checks.for_attempt()}
            if large:
                update["builder_session"] = None
            return {**update, **review_update}
        # Merge confirmed a conflict with the base, so Foreman merges the base head into the owned branch without committing.
        # A run keeps the contract it was admitted with, and the check runs at the base head before the merge starts, so
        # either stop leaves nothing half-merged.
        head = workspace.base_head(target.base_branch)
        register_public_shas((head,))
        if detail := check_proof.protected_base_drift(
            workspace, target.base_sha, head, checks, state["plan"]
        ):
            return stopped(Halt.base_protected_changed, detail)
        output = CheckOutput(run.check_log)
        checked = workspace.check(base=target.base_sha, log=output, commit=head)
        if result := checked.exit:
            return stopped(
                Halt.base_check_failed,
                f"Check {checks.check!r} {worktrees.ended(result)} at the base head {head}. "
                f"Nothing was merged.\n\n{output.failure(checked)}",
            )
        checks = checks.model_copy(
            update={"merged_base": head, "base_tests": checked.report()}
        )
        unmerged = workspace.merge(head)
        # The fingerprint is taken after the merge starts, so a resume owns the merge instead of reading it as someone else's edits.
        attempt = attempt.model_copy(
            update={
                "base_merge": worktrees.BaseMerge(head=head, unmerged=unmerged),
                "built": not unmerged,
                "owned": run.dispatch("implement", state, "").fingerprint(),
            }
        )
    except worktrees.UnrecognizedCheckout as exc:
        return stopped(Halt.dirty_worktree, str(exc))
    except worktrees.ContainerUnavailable as exc:
        return stopped(Halt.env_unavailable, str(exc))
    except ReportUnreadable as exc:
        return stopped(Halt.base_check_failed, str(exc))
    except (worktrees.WorkspaceError, ForgeError) as exc:
        return stopped(Halt.git_failed, str(exc))
    if unmerged:
        # The builder resolves the named files, with GitHub's conflict as its repair evidence.
        return {"work": attempt, "checks": checks.for_attempt(), **review_update}
    # Git merged every file, so no builder is called. Edit checks the merged tree, and a failing check is a failed check.
    cleared = checks.for_attempt().model_copy(
        update={"verify": "", "failure_output": "", "check_exit_code": None}
    )
    return {"work": attempt, "checks": cleared, **review_update}


def tests(
    state: DeliveryState,
    run: StageRun,
    *,
    receipt: DispatchResult | None = None,
    lane: LaneProof | None = None,
) -> DeliveryUpdate:
    """A verifier-role worker writes acceptance tests, and plain code proves the check collects them and they fail (IM5)."""
    assert "work" in state
    receipt = (
        receipt if receipt is not None else run.call(DISPATCH, "implement_tests", state)
    )
    update = run.apply("implement_tests", state, receipt)
    if halt := update.get("halt"):
        return {**update, "stop": halt}
    assert "output" in receipt
    work, prior, workspace = state["work"], state["checks"], run.workspace
    checks = update.get("checks", prior)
    output = CheckOutput(run.check_log)
    checked = None
    command = checks.check
    try:
        work = work.model_copy(
            update={"owned": run.dispatch("implement", state, "").fingerprint()}
        )
        base = checks.candidate_base(state["run"].base_sha)
        child = active(workspace, state)
        weakness = check_proof.weakened_paths(
            workspace,
            prior if child else checks,
            workspace.changed_files(base, workspace.tree(None)),
        )
        if lane:
            weakness = slice_edit_problem(
                workspace,
                lane.item,
                work.attempt_head,
                workspace.tree(None),
                prior,
                lane.prior.paths,
            )
        evidence = weakness
        if not weakness:
            try:
                red_check, checked = check_red(
                    workspace, base=state["run"].base_sha, log=output
                )
                command = red_check or command
                visible = lane.prior.declarations if lane else None
                if red_check is not None and visible is not None:
                    report = checked.report()
                    visible = {
                        test: label for test, label in visible.items() if test in report
                    }
                evidence = check_proof.red_proof(
                    workspace,
                    state,
                    checked,
                    receipt["output"],
                    run.dispatch("implement", state, "").journal,
                    child=child,
                    log=run.check_log,
                    visible=visible,
                )
            except ReportUnreadable as exc:
                evidence = str(exc)
    except (worktrees.ContainerUnavailable, worktrees.WorkspaceError) as exc:
        reason = (
            Halt.env_unavailable
            if isinstance(exc, worktrees.ContainerUnavailable)
            else Halt.git_failed
        )
        return {**update, **stopped(reason, str(exc)), "work": work, "checks": prior}
    if not evidence:
        accepted = checks.model_copy(
            update={
                "accepted_digest": check_proof.digest(
                    workspace.root, checks.acceptance_tests
                ),
                "verify": "",
                "failure_output": "",
            }
        )
        return {**update, "work": work, "checks": accepted}
    if child:
        checks = prior
    ran = (
        f"\n\nCheck {command!r} {worktrees.ended(checked.exit)} with the tests.\n\n"
        f"{output.failure(checked)}"
        if checked
        else ""
    )
    checks = checks.model_copy(
        update={
            "verify": "weakened" if weakness else "",
            "verify_failures": checks.verify_failures + 1,
            "failure_output": evidence + ran,
        }
    )
    if lane is None and (failures := run.failed_checks(checks)) >= run.max_rounds:
        detail = f"The acceptance tests were rejected {failures} times. {evidence}"
        return {
            **update,
            **stopped(Halt.failed_check_cap, detail),
            "work": work,
            "checks": checks,
        }
    return {**update, "work": work, "checks": checks}


def edit(
    state: DeliveryState,
    run: StageRun,
    *,
    receipt: DispatchResult | None = None,
    lane: LaneProof | None = None,
) -> DeliveryUpdate:
    assert "work" in state
    work, checks = state["work"], state["checks"]
    workspace = run.workspace
    update: DeliveryUpdate = {}

    def finish(result: DeliveryUpdate) -> DeliveryUpdate:
        return {**update, "work": work, "checks": checks, **result}

    unchanged = False
    if not work.built or checks.verify in FAILED:
        try:
            # The builder's call finds the run's container, built again if a check ended at its limit removed it.
            if receipt is None:
                workspace.prepare_container(
                    base=state["run"].base_sha, log=run.check_log
                )
        except worktrees.ContainerUnavailable as exc:
            return finish(stopped(Halt.env_unavailable, str(exc)))
        except worktrees.WorkspaceError as exc:
            return finish(stopped(Halt.git_failed, str(exc)))
        if receipt is not None:
            consulted, owned = (
                run.apply("implement", state, receipt),
                receipt.get("fingerprint", work.owned),
            )
            if consulted.get("human_question"):
                return {**consulted, "work": work.model_copy(update={"owned": owned})}
        else:
            scope: list[object] = [state["run"].issue, work.attempt_head]
            consulted, owned = run.consult(
                DISPATCH, "implement", state, lambda _: scope, owned=work.owned
            )
        update.update(consulted)
        checks = update.get("checks", checks)
        if update.get("stop") == "no_change":
            try:
                unchanged = active(workspace, state) is not None
            except worktrees.WorkspaceError as exc:
                return finish(stopped(Halt.git_failed, str(exc)))
            if unchanged:
                update.update(stop="", halt_detail="")
        if update.get("stop"):
            return {**update, "work": work.model_copy(update={"owned": owned})}
        if run.dispatch("implement", state, "").fingerprint() != owned:
            return finish(
                stopped(
                    Halt.dirty_worktree,
                    "The worktree changed after the builder returned. It is preserved.",
                )
            )
        work = work.model_copy(
            update={
                "built": True,
                "candidate": None,
                "owned": owned,
                "head_sha": update.get("work", worktrees.WorkState()).head_sha,
            }
        )
        checks = checks.model_copy(
            update={
                "verify": "",
                "failure_output": "",
                "check_exit_code": None,
                "checked_tree": "",
            }
        )
    try:
        candidate = work.candidate
        base = (
            work.attempt_head if lane else checks.candidate_base(state["run"].base_sha)
        )
        if unchanged:
            candidate = {"tree": workspace.tree(work.attempt_head)}
            work = work.model_copy(update={"candidate": candidate})
        if candidate is None:
            candidate = workspace.reconcile(
                work.attempt_head,
                work.branch,
                base,
                allow_moved_head=lane is not None or work.base_merge is not None,
            )
            candidate = (
                {"tree": workspace.tree(work.head_sha)} if work.head_sha else candidate
            )
            if candidate is None:
                # The builder returned edits that are gone, so a resumed edit asks the builder again.
                work = work.model_copy(update={"built": False})
                return finish(
                    stopped(
                        Halt.implementation_rejected,
                        "The checkout has none of the edits the builder returned. "
                        "Restore the edits if they are still available.",
                    )
                )
            work = work.model_copy(
                update={
                    "candidate": candidate,
                    "owned": run.dispatch("implement", state, "").fingerprint(),
                }
            )
        tree = workspace.tree(None)
        if tree != candidate["tree"]:
            return finish(
                stopped(
                    Halt.dirty_worktree,
                    "The edits changed after reconciliation. They are preserved.",
                )
            )
        changed = workspace.changed_files(base, tree)
        weakness = (
            slice_edit_problem(
                workspace, lane.item, work.attempt_head, tree, checks, lane.prior.paths
            )
            if lane
            else check_proof.weakened_paths(workspace, checks, changed, state["plan"])
        )
        if not weakness and checks.verify == "pass" and checks.checked_tree == tree:
            return finish({})
        output = CheckOutput(run.check_log)
        evidence, result, exit_code, stable = None, None, None, True
        if not weakness:
            # A check command owns nothing in the checkout, so the attempt keeps the branch and head the check ran on.
            checked = workspace.inspect()
            dispatch = run.dispatch("implement", state, "")
            before = dispatch.fingerprint(checked)
            try:
                evidence = workspace.check(base=state["run"].base_sha, log=output)
            except ReportUnreadable as exc:
                weakness = str(exc)
            else:
                result = evidence.exit
                exit_code = None if isinstance(result, worktrees.TimedOut) else result
                stable = workspace.tree(None) == tree
                if exit_code == 0 and stable:
                    proof = through(state["plan"], active(workspace, state))
                    declarations = (
                        lane.current
                        if lane
                        else check_proof.recorded_batch_tests(
                            state, dispatch.journal, proof
                        )
                    )
                    weakness = check_proof.weakened(
                        workspace,
                        checks,
                        proof,
                        changed,
                        evidence,
                        declarations,
                        lane.prior.declarations if lane else None,
                    )
                    if not weakness and isinstance(workspace, LaneWorkspace):
                        workspace.record_checked_tree(
                            work.attempt_head, tree, evidence.report()
                        )
                    if (
                        not weakness
                        and not lane
                        and "lane_build" in state
                        and (plan := pinned_lanes(workspace, state))
                    ):
                        weakness = lane_integration.projection_failure(
                            workspace, plan, state["run"].base_sha, tree, output
                        )
                        stable = workspace.tree(None) == tree
            work = work.model_copy(
                update={"owned": before if stable else dispatch.fingerprint(checked)}
            )
    except worktrees.UnrecognizedCheckout as exc:
        return finish(stopped(Halt.dirty_worktree, str(exc)))
    except worktrees.ImplementationRejected as exc:
        return finish(stopped(Halt.implementation_rejected, str(exc)))
    except worktrees.ContainerUnavailable as exc:
        return finish(stopped(Halt.env_unavailable, str(exc)))
    except worktrees.WorkspaceError as exc:
        return finish(stopped(Halt.git_failed, str(exc)))
    if exit_code == 0 and stable and not weakness:
        checks = checks.model_copy(
            update={"verify": "pass", "check_exit_code": 0, "checked_tree": tree}
        )
        return finish({})
    # A check ended at its limit is a failed check, and Workspace removed the container it ran in.
    diagnostics = output.failure(evidence) if evidence else output.text
    failure = weakness or (
        f"Check {checks.check!r} {worktrees.ended(result)}, so Foreman ended it.\n\n{diagnostics}"
        if isinstance(result, worktrees.TimedOut)
        else diagnostics
        if exit_code
        else "The check passed but changed the candidate tree. Make the check leave the tree unchanged."
    )
    checks = checks.model_copy(
        update={
            "verify": "weakened" if weakness else "fail",
            "check_exit_code": exit_code,
            "failure_output": failure,
            "verify_failures": checks.verify_failures + 1,
        }
    )
    if lane is None and (failures := run.failed_checks(checks)) >= run.max_rounds:
        detail = f"Verification failed after {failures} rounds. " + (
            weakness or f"Check {checks.check or '(none)'} failed."
        )
        return finish(stopped(Halt.failed_check_cap, detail))
    return finish({})


def mutate(
    state: DeliveryState, run: StageRun, *, attempt_parent: str | None = None
) -> DeliveryUpdate:
    """Plain code flips a capped sample of the checked tree's changed lines, and a mutation no test notices returns to edit (IM6)."""
    try:
        checks = survived(
            run.workspace,
            state,
            output=CheckOutput(run.check_log),
            attempt_parent=attempt_parent,
        )
    except (worktrees.ContainerUnavailable, worktrees.WorkspaceError) as exc:
        return stopped(
            Halt.env_unavailable
            if isinstance(exc, worktrees.ContainerUnavailable)
            else Halt.git_failed,
            str(exc),
        )
    if (
        attempt_parent is None
        and checks.verify == "survived"
        and (failures := run.failed_checks(checks)) >= run.max_rounds
    ):
        detail = f"Mutations survived {failures} rounds. {checks.failure_output}"
        return {**stopped(Halt.failed_check_cap, detail), "checks": checks}
    return {"checks": checks}


def commit(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    assert "work" in state
    work, checks = state["work"], state["checks"]
    if "lane_build" in state and not work.published_head:
        try:
            return lane_integration.commit_integration(state, run)
        except worktrees.WorkspaceError as exc:
            return stopped(Halt.git_failed, str(exc))
    model = state.get("models_used", {}).get("implement")
    if not model:
        return stopped(
            Halt.publication_model_missing, "Publication needs the implement model."
        )
    message = commit_message(state, model)
    workspace = run.workspace
    try:
        child = active(workspace, state)
        if child:
            message += f"\nForeman-Slice: #{child}"
        observed = workspace.inspect()
        if observed.branch != work.branch:
            return stopped(
                Halt.dirty_worktree,
                f"The checkout left the delivery branch {work.branch}. It is preserved.",
            )
        dispatch = run.dispatch("implement", state, "")
        if observed.head == work.attempt_head and observed.head != work.head_sha:
            if (observed.clean and not child) or workspace.tree(
                None
            ) != checks.checked_tree:
                return stopped(
                    Halt.dirty_worktree,
                    "The edits differ from the checked tree. They are preserved.",
                )
            if observed.clean:
                workspace.commit(message, allow_empty=True)
            else:
                workspace.commit(message)
            observed = workspace.inspect()
        elif observed.head != work.head_sha:
            parents = (work.attempt_head,)
            if work.base_merge and not workspace.contains_commit(
                work.attempt_head, work.base_merge.head
            ):
                parents += (work.base_merge.head,)
            if (
                not observed.clean
                or dispatch.fingerprint(observed) == work.owned
                or not workspace.committed(parents, message)
            ):
                return stopped(
                    Halt.dirty_worktree,
                    "HEAD differs from the expected checked commit. It is preserved.",
                )
        if not observed.clean or workspace.tree(observed.head) != checks.checked_tree:
            return stopped(
                Halt.dirty_worktree,
                "The commit differs from the checked tree. It is preserved.",
            )
        committed = follow(state, work.owned, dispatch.fingerprint(observed))
    except worktrees.WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    return {
        **committed,
        "work": work.model_copy(update={"head_sha": observed.head}),
        "checks": checks.model_copy(update={"verified_head": observed.head}),
    }


def lane_wave(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    from foreman.lane_steps import lane_steps

    plan = pinned_lanes(run.workspace, state)
    assert plan is not None and "work" in state
    return run_wave(state, run, plan, lane_steps(run, plan, state["work"].branch))


def publish(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    return publish_delivery(state, run)


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def after(step: str) -> Callable[[DeliveryState], str]:
        def route(state: DeliveryState) -> str:
            if state.get("halt"):
                return "halted"
            if step == "edit" and (stop := state.get("stop")) in {
                "cancelled",
                "no_change",
            }:
                return stop
            if step in VERDICTS:
                return VERDICTS[step][0].get(state["checks"].verify, VERDICTS[step][1])
            if step == "publish":
                work = state.get("work", worktrees.WorkState())
                if work.repair_head or not work.published_head:
                    return "owned_head_moved"
                return "published" if work.head_sha else "slice_published"
            if step in {"prepare", "lane_wave"} and state.get("stop") == "cancelled":
                return "cancelled"
            if step == "lane_wave":
                return "lanes_advanced"
            work = state.get("work", worktrees.WorkState())
            if step == "prepare" and "lane_build" in state and not work.published_head:
                return "integration_checked" if work.attempt_head else "lanes_ready"
            checks = state["checks"]
            if step == "tests":
                return (
                    "tests_accepted"
                    if not checks.failure_output and checks.accepted_digest
                    else "tests_rejected"
                )
            if step == "prepare":
                child = active(run.workspace, state)
                if (child or not checks.accepted_digest) and any(
                    map(
                        check_proof.needs_tests, only(state["plan"], child).build_slices
                    )
                ):
                    return "needs_tests"
            return {"prepare": "prepared", "commit": "committed"}[step]

        return route

    declarations = {
        "halts": [halt.value for halt in HALTS],
        "retries": {"failed_checks": "src/foreman/models.toml#max_review_rounds"},
    }
    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("prepare", run.bind(prepare))
        .add_node("lane_wave", run.bind(lane_wave))
        .add_node("tests", run.bind(tests, reconcile=run.reconcile_attempt))
        .add_node("edit", run.bind(edit, reconcile=run.reconcile_attempt))
        .add_node("mutate", run.bind(mutate))
        .add_node("commit", run.bind(commit))
        .add_node("publish", run.bind(publish))
        .add_conditional_edges(
            "prepare",
            after("prepare"),
            {
                "needs_tests": "tests",
                "prepared": "edit",
                "cancelled": END,
                "halted": END,
                "lanes_ready": "lane_wave",
                "integration_checked": "commit",
            },
        )
        .add_conditional_edges(
            "lane_wave",
            after("lane_wave"),
            {"lanes_advanced": "prepare", "halted": END, "cancelled": END},
        )
        .add_conditional_edges(
            "tests",
            after("tests"),
            {"tests_accepted": "edit", "tests_rejected": "tests", "halted": END},
        )
        .add_conditional_edges(
            "edit",
            after("edit"),
            {
                "checked": "mutate",
                "check_failed": "edit",
                "checks_weakened": "edit",
                "no_change": END,
                "cancelled": END,
                "halted": END,
            },
        )
        .add_conditional_edges(
            "mutate",
            after("mutate"),
            {"mutation_survived": "edit", "mutations_caught": "commit", "halted": END},
        )
        .add_conditional_edges(
            "commit", after("commit"), {"committed": "publish", "halted": END}
        )
        .add_conditional_edges(
            "publish",
            after("publish"),
            {
                "published": END,
                "owned_head_moved": "prepare",
                "slice_published": "prepare",
                "halted": END,
            },
        )
    )
    return run.compile("implement", graph, declarations)
