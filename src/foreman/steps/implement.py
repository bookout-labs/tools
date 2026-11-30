"""Implement: publish exactly the tree that passed the target repository's checks."""

from collections.abc import Callable
import re
import textwrap

from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph

from foreman.check_output import CheckOutput, ReportUnreadable
from foreman.config import family
from foreman.dispatch import DISPATCH
from foreman.github import ForgeError, PublishedPullRequest, reread_git
from foreman.outcomes import Halt, stopped
from foreman.proof import digest, needs_tests, protected_drift, recorded_batch_tests, red_proof, survived, weakened, weakened_paths
from foreman.publication import publish_pr, push_branch
from foreman.redaction import redact
from foreman.slices import active, batch, only, through
from foreman.review_round import history
from foreman.stage_output import ReviewState, VerifyState
from foreman.state import FAILED, DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, follow, hand_fixes, human_stop
from foreman.workspace import (BaseMerge, ContainerUnavailable, ImplementationRejected, TimedOut, UnrecognizedCheckout, WorkState,
                               WorkspaceError, ended)

HALTS = [Halt.dirty_worktree, Halt.env_unavailable, Halt.git_failed, Halt.implementation_rejected, Halt.failed_check_cap,
         Halt.publish_failed, Halt.publication_model_missing, Halt.publication_unreconciled, Halt.base_check_failed, Halt.base_protected_changed]
COAUTHOR_EMAILS = {"gpt": "noreply@openai.com", "claude": "noreply@anthropic.com", "grok": "noreply@x.ai"}
VERDICTS = {"edit": ({"pass": "checked", "weakened": "checks_weakened"}, "check_failed"),
            "mutate": ({"survived": "mutation_survived"}, "mutations_caught")}
def prepare(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    work, checks, target = state.get("work", WorkState()), state["checks"], state["run"]
    if checks.verify_failures >= run.max_rounds:
        # A failed Verify criterion counted the round that reached the cap, and Implement owns it (:530, :541).
        failed = "; ".join(item["criterion"] for item in state.get("verify", VerifyState()).criteria if item["result"] == "failed")
        return stopped(Halt.failed_check_cap, f"The checks failed {checks.verify_failures} times. Verify last failed: {failed}")
    workspace = run.workspace
    large = bool(batch(state))
    try:
        if work.attempt_head and not (work.head_sha and work.published_head == work.head_sha):
            return run.reconcile_attempt(state)
        if work.base_merge is not None and not work.base_merge.head and not work.attempt_head:
            # A conflict repair whose merge is unsaved: a prepare that stopped inside its base merge left it, so the re-entry
            # abandons it and merges again from the fetch (D10). Merge confirms a conflict only at the last reviewed head,
            # which is the attempt's parent.
            reviewed = history({"rounds": state["review"].review_findings}).rounds[-1].reviewed_head
            workspace.abandon_merge(work.branch, reviewed, target.base_branch)
        before = workspace.inspect()
        if not before.clean:
            return stopped(Halt.dirty_worktree, "Unowned edits exist before this attempt.")
        title = redact(state["plan"].build_title(target.request))
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60].rstrip("-") or "change"
        run_id = state["review"].review_run_id
        assert run_id
        branch = work.branch or f"{target.issue or '<issue>'}-{slug}-{run_id[:8]}"
        published = work.published_head if large else None
        pinned = published or target.base_sha
        if large and work.branch and not work.repair_head and (before.branch, before.head) != (branch, pinned):
            return stopped(Halt.dirty_worktree, "The parent checkout is not at the confirmed head. It is preserved.")
        workspace.create_branch(branch, target.base_branch, pinned=pinned)
        if work.repair_head:
            workspace.refresh(branch, work.repair_head)
        workspace.prepare_container(base=target.base_sha, log=run.check_log)
        ready = workspace.inspect()
        if not ready.clean:
            return stopped(Halt.dirty_worktree, "The contract's setup commands changed tracked files. They are preserved.")
        if large:
            active(workspace, {**state, "work": work.model_copy(update={"attempt_head": ready.head})})
        if not work.branch and not work.repair_head and ready.head != pinned:
            return stopped(Halt.git_failed, "The new build branch must start at the pinned base.")
        if checks.base_tests is None:
            output = CheckOutput(run.check_log)
            checked = workspace.check(base=target.base_sha, log=output)
            if result := checked.exit:
                return stopped(Halt.base_check_failed, f"Check {checks.check!r} {ended(result)} at the pinned base "
                               f"{target.base_sha}.\n\n{output.text}")
            checks = checks.model_copy(update={"base_tests": checked.report()})
        attempt = WorkState(branch=branch, base=target.base_branch, attempt_head=ready.head, base_merge=work.base_merge,
                            published_head=published)
        if work.base_merge is None or work.base_merge.head:
            if work.repair_head and work.head_sha == work.repair_head:
                attempt = attempt.model_copy(update={"built": True, "head_sha": work.head_sha})
            update: DeliveryUpdate = {"work": attempt, "checks": checks.for_attempt()}
            if large:
                update["builder_session"] = None
            return update
        # Merge confirmed a conflict with the base, so Foreman merges the base head into the owned branch without committing.
        # A run keeps the contract it was admitted with, and the check runs at the base head before the merge starts, so
        # either stop leaves nothing half-merged.
        head = workspace.base_head(target.base_branch)
        if drift := protected_drift(workspace.changed_files(target.base_sha, head), checks, state["plan"]):
            return stopped(Halt.base_protected_changed, f"The base head {head} changed {', '.join(drift)} from the pinned base "
                           f"{target.base_sha}. Nothing was merged.")
        output = CheckOutput(run.check_log)
        checked = workspace.check(base=target.base_sha, log=output, commit=head)
        if result := checked.exit:
            return stopped(Halt.base_check_failed, f"Check {checks.check!r} {ended(result)} at the base head {head}. "
                           f"Nothing was merged.\n\n{output.text}")
        checks = checks.model_copy(update={"base_tests": checked.report()})
        unmerged = workspace.merge(head)
        # The fingerprint is taken after the merge starts, so a resume owns the merge instead of reading it as someone else's edits.
        attempt = attempt.model_copy(update={"base_merge": BaseMerge(head=head, unmerged=unmerged), "built": not unmerged,
                                             "owned": run.dispatch("implement", state, "").fingerprint()})
    except UnrecognizedCheckout as exc:
        return stopped(Halt.dirty_worktree, str(exc))
    except ContainerUnavailable as exc:
        return stopped(Halt.env_unavailable, str(exc))
    except ReportUnreadable as exc:
        return stopped(Halt.base_check_failed, str(exc))
    except (WorkspaceError, ForgeError) as exc:
        return stopped(Halt.git_failed, str(exc))
    if unmerged:
        # The builder resolves the named files, with GitHub's conflict as its repair evidence.
        return {"work": attempt, "checks": checks.for_attempt()}
    # Git merged every file, so no builder is called. Edit checks the merged tree, and a failing check is a failed check.
    cleared = checks.for_attempt().model_copy(update={"verify": "", "failure_output": "", "check_exit_code": None})
    return {"work": attempt, "checks": cleared}


def tests(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    """A verifier-role worker writes acceptance tests, and plain code proves the check collects them and they fail (IM5)."""
    assert "work" in state
    receipt = run.call(DISPATCH, "implement_tests", state)
    update = run.apply("implement_tests", state, receipt)
    if halt := update.get("halt"):
        return {**update, "stop": halt}
    assert "output" in receipt
    work, prior, workspace = state["work"], state["checks"], run.workspace
    checks = update.get("checks", prior)
    output = CheckOutput(run.check_log)
    checked = None
    try:
        work = work.model_copy(update={"owned": run.dispatch("implement", state, "").fingerprint()})
        base = work.base_merge.head if work.base_merge else state["run"].base_sha
        child = active(workspace, state)
        weakness = weakened_paths(workspace, prior if child else checks, workspace.changed_files(base, workspace.tree(None)))
        evidence = weakness
        if not weakness:
            try:
                checked = workspace.check(base=state["run"].base_sha, log=output)
                evidence = red_proof(workspace, state, checked, receipt["output"], run.dispatch("implement", state, "").journal,
                                     child=child, log=run.check_log)
            except ReportUnreadable as exc:
                evidence = str(exc)
    except (ContainerUnavailable, WorkspaceError) as exc:
        reason = Halt.env_unavailable if isinstance(exc, ContainerUnavailable) else Halt.git_failed
        return {**update, **stopped(reason, str(exc)), "work": work, "checks": prior}
    if not evidence:
        accepted = checks.model_copy(update={"accepted_digest": digest(workspace.root, checks.acceptance_tests), "verify": "", "failure_output": ""})
        return {**update, "work": work, "checks": accepted}
    if child:
        checks = prior
    ran = f"\n\nCheck {checks.check!r} {ended(checked.exit)} with the tests.\n\n{output.text}" if checked else ""
    checks = checks.model_copy(update={"verify": "weakened" if weakness else "", "verify_failures": checks.verify_failures + 1,
                                       "failure_output": evidence + ran})
    if checks.verify_failures >= run.max_rounds:
        detail = f"The acceptance tests were rejected {checks.verify_failures} times. {evidence}"
        return {**update, **stopped(Halt.failed_check_cap, detail), "work": work, "checks": checks}
    return {**update, "work": work, "checks": checks}


def edit(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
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
            workspace.prepare_container(base=state["run"].base_sha, log=run.check_log)
        except ContainerUnavailable as exc:
            return finish(stopped(Halt.env_unavailable, str(exc)))
        except WorkspaceError as exc:
            return finish(stopped(Halt.git_failed, str(exc)))
        scope: list[object] = [state["run"].issue, work.attempt_head]
        consulted, owned = run.consult(DISPATCH, "implement", state, lambda _: scope, owned=work.owned)
        update.update(consulted)
        checks = update.get("checks", checks)
        if update.get("stop") == "no_change":
            try:
                unchanged = active(workspace, state) is not None
            except WorkspaceError as exc:
                return finish(stopped(Halt.git_failed, str(exc)))
            if unchanged:
                update.update(stop="", halt_detail="")
        if update.get("stop"):
            return {**update, "work": work.model_copy(update={"owned": owned})}
        if run.dispatch("implement", state, "").fingerprint() != owned:
            return finish(stopped(Halt.dirty_worktree, "The worktree changed after the builder returned. It is preserved."))
        work = work.model_copy(update={"built": True, "candidate": None, "owned": owned,
                                       "head_sha": update.get("work", WorkState()).head_sha})
        checks = checks.model_copy(update={"verify": "", "failure_output": "", "check_exit_code": None, "checked_tree": ""})
    try:
        candidate = work.candidate
        if unchanged:
            candidate = {"tree": workspace.tree(work.attempt_head)}
            work = work.model_copy(update={"candidate": candidate})
        if candidate is None:
            candidate = workspace.reconcile(work.attempt_head, work.branch, work.base,
                                            base=work.base_merge.head if work.base_merge else None)
            candidate = {"tree": workspace.tree(work.head_sha)} if work.head_sha else candidate
            if candidate is None:
                # The builder returned edits that are gone, so a resumed edit asks the builder again.
                work = work.model_copy(update={"built": False})
                return finish(stopped(Halt.implementation_rejected, "The checkout has none of the edits the builder returned. "
                                      "Restore the edits if they are still available."))
            work = work.model_copy(update={"candidate": candidate, "owned": run.dispatch("implement", state, "").fingerprint()})
        tree = workspace.tree(None)
        if tree != candidate["tree"]:
            return finish(stopped(Halt.dirty_worktree, "The edits changed after reconciliation. They are preserved."))
        base = work.base_merge.head if work.base_merge else state["run"].base_sha
        changed = workspace.changed_files(base, tree)
        weakness = weakened_paths(workspace, checks, changed, state["plan"])
        if not weakness and checks.verify == "pass" and checks.checked_tree == tree:
            return finish({})
        output = CheckOutput(run.check_log)
        result, exit_code, stable = None, None, True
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
                exit_code = None if isinstance(result, TimedOut) else result
                stable = workspace.tree(None) == tree
                if exit_code == 0 and stable:
                    proof = through(state["plan"], active(workspace, state))
                    weakness = weakened(workspace, checks, proof, changed, evidence,
                                        recorded_batch_tests(state, dispatch.journal, proof))
            work = work.model_copy(update={"owned": before if stable else dispatch.fingerprint(checked)})
    except UnrecognizedCheckout as exc:
        return finish(stopped(Halt.dirty_worktree, str(exc)))
    except ImplementationRejected as exc:
        return finish(stopped(Halt.implementation_rejected, str(exc)))
    except ContainerUnavailable as exc:
        return finish(stopped(Halt.env_unavailable, str(exc)))
    except WorkspaceError as exc:
        return finish(stopped(Halt.git_failed, str(exc)))
    if exit_code == 0 and stable and not weakness:
        checks = checks.model_copy(update={"verify": "pass", "check_exit_code": 0, "checked_tree": tree})
        return finish({})
    # A check ended at its limit is a failed check, and Workspace removed the container it ran in.
    failure = weakness or (f"Check {checks.check!r} {ended(result)}, so Foreman ended it.\n\n{output.text}" if isinstance(result, TimedOut)
               else output.text if exit_code else "The check passed but changed the candidate tree. Make the check leave the tree unchanged.")
    checks = checks.model_copy(update={"verify": "weakened" if weakness else "fail", "check_exit_code": exit_code,
                                       "failure_output": failure, "verify_failures": checks.verify_failures + 1})
    if checks.verify_failures >= run.max_rounds:
        detail = (f"Verification failed after {checks.verify_failures} rounds. "
                  + (weakness or f"Check {checks.check or '(none)'} failed."))
        return finish(stopped(Halt.failed_check_cap, detail))
    return finish({})


def mutate(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    """Plain code flips a capped sample of the checked tree's changed lines, and a mutation no test notices returns to edit (IM6)."""
    try:
        checks = survived(run.workspace, state, output=CheckOutput(run.check_log))
    except (ContainerUnavailable, WorkspaceError) as exc:
        return stopped(Halt.env_unavailable if isinstance(exc, ContainerUnavailable) else Halt.git_failed, str(exc))
    if checks.verify == "survived" and checks.verify_failures >= run.max_rounds:
        detail = f"Mutations survived {checks.verify_failures} rounds. {checks.failure_output}"
        return {**stopped(Halt.failed_check_cap, detail), "checks": checks}
    return {"checks": checks}


def commit(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    assert "work" in state
    work, checks = state["work"], state["checks"]
    title = redact(state['plan'].build_title(state['run'].request))
    subject = f"{state['run'].issue or '<issue>'}: {' '.join(title.split())}"
    model = state.get("models_used", {}).get("implement")
    if not model:
        return stopped(Halt.publication_model_missing, "Publication needs the implement model.")
    message = f"{textwrap.shorten(subject, width=72, placeholder='')}\n\nCo-Authored-By: {redact(model)} <{COAUTHOR_EMAILS[family(model)]}>"
    workspace = run.workspace
    try:
        child = active(workspace, state)
        if child:
            message += f"\nForeman-Slice: #{child}"
        observed = workspace.inspect()
        if observed.branch != work.branch:
            return stopped(Halt.dirty_worktree, f"The checkout left the delivery branch {work.branch}. It is preserved.")
        dispatch = run.dispatch("implement", state, "")
        if observed.head == work.attempt_head and observed.head != work.head_sha:
            if (observed.clean and not child) or workspace.tree(None) != checks.checked_tree:
                return stopped(Halt.dirty_worktree, "The edits differ from the checked tree. They are preserved.")
            if observed.clean:
                workspace.commit(message, allow_empty=True)
            else:
                workspace.commit(message)
            observed = workspace.inspect()
        elif observed.head != work.head_sha:
            parents = (work.attempt_head,)
            if work.base_merge and not workspace.contains_commit(work.attempt_head, work.base_merge.head):
                parents += (work.base_merge.head,)
            if not observed.clean or dispatch.fingerprint(observed) == work.owned or not workspace.committed(parents, message):
                return stopped(Halt.dirty_worktree, "HEAD differs from the expected checked commit. It is preserved.")
        if not observed.clean or workspace.tree(observed.head) != checks.checked_tree:
            return stopped(Halt.dirty_worktree, "The commit differs from the checked tree. It is preserved.")
        committed = follow(state, work.owned, dispatch.fingerprint(observed))
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    return {**committed, "work": work.model_copy(update={"head_sha": observed.head}),
            "checks": checks.model_copy(update={"verified_head": observed.head})}


def publish(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    assert "work" in state
    work, checks, target = state["work"], state["checks"], state["run"]
    branch, base, head, repo = work.branch, work.base, work.head_sha, target.repo
    assert head
    workspace, forge = run.workspace, run.forge

    references = [f"Closes #{issue}" for issue in [target.issue or "<issue>", *state["plan"].batch_issues]]

    def owned(pr: PublishedPullRequest | None) -> bool:
        return (pr is not None and pr.state == "OPEN" and not pr.isCrossRepository and pr.headRefName == branch
                and pr.baseRefName == base and all(reference in pr.body.splitlines() for reference in references))

    def read_pr() -> PublishedPullRequest | None:
        return forge.pull_request_for(repo, branch)

    try:
        local = workspace.inspect()
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    if not local.clean or local.branch != branch or local.head != head:
        return stopped(Halt.dirty_worktree, f"The checkout differs from the checked commit {head} on {branch}. It is preserved.")
    if checks.verified_head != head:
        return stopped(Halt.publish_failed, "Restore the clean delivery branch at its checked commit before publishing.")
    try:
        # A write from an interrupted attempt may have landed, so an unreadable observation stays unresolved.
        child = active(workspace, state)
        remote = reread_git(lambda: workspace.remote_head(branch))
        if child and remote not in {head, work.published_head}:
            return stopped(Halt.publish_failed, f"The remote branch is at {remote}, outside the confirmed slice prefix. It is preserved.")
        # The attempt parent and its ancestors fast-forward. Any other remote head moved.
        moved = remote is not None and remote not in {work.attempt_head, head} and not workspace.contains_commit(head, remote)
        pr = read_pr() if moved else None
    except (WorkspaceError, ForgeError) as exc:
        return stopped(Halt.publication_unreconciled, f"The remote branch or pull request could not be read ({exc}).")
    if moved:
        if not owned(pr) or pr is None or pr.headRefOid != remote:
            return stopped(Halt.publish_failed, f"The remote branch moved to {remote}, which this run does not own. "
                           "It is preserved and never force-pushed.")
        # Someone advanced the owned PR. Start a new attempt on its head without prior check or review authority.
        try:
            merge = hand_fixes(state.get("merge"), forge, repo, head, pr.headRefOid)
            workspace.uncommit(work.attempt_head)
        except (WorkspaceError, ForgeError) as exc:
            return stopped(Halt.git_failed, str(exc))
        review = state["review"]
        return {"work": work.moved_to(remote), "checks": checks.for_attempt(), "merge": merge,
                "review": ReviewState(review_findings=review.review_findings, settled_rulings=review.settled_rulings,
                                      review_run_id=review.review_run_id)}
    if failure := push_branch(workspace, repo, branch, remote, head, confirm=child is not None):
        return failure
    if child and child != state["plan"].batch_issues[-1]:
        return {"work": WorkState(branch=branch, base=base, published_head=head)}
    result = publish_pr(state, run, references, owned, read_pr)
    if child or not result:
        result["work"] = work.model_copy(update={"published_head": head})
    return result


def compile_stage(run: StageRun) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def after(step: str) -> Callable[[DeliveryState], str]:
        def route(state: DeliveryState) -> str:
            if state.get("halt"):
                return "halted"
            if step == "edit" and (stop := state.get("stop")) in {"cancelled", "no_change"}:
                return stop
            if step in VERDICTS:
                return VERDICTS[step][0].get(state["checks"].verify, VERDICTS[step][1])
            if step == "publish":
                work = state.get("work", WorkState())
                if work.repair_head or not work.published_head:
                    return "owned_head_moved"
                return "published" if work.head_sha else "slice_published"
            if step == "prepare" and state.get("stop") == "cancelled":
                return "cancelled"
            checks = state["checks"]
            if step == "tests":
                return "tests_accepted" if not checks.failure_output and checks.accepted_digest else "tests_rejected"
            if step == "prepare":
                child = active(run.workspace, state)
                if (child or not checks.accepted_digest) and any(map(needs_tests, only(state["plan"], child).build_slices)):
                    return "needs_tests"
            return {"prepare": "prepared", "commit": "committed"}[step]
        return route

    declarations = {"halts": [halt.value for halt in HALTS], "retries": {"failed_checks": "src/foreman/models.toml#max_review_rounds"}}
    graph = (StateGraph[DeliveryState, None, StageInput, DeliveryState](DeliveryState, input_schema=StageInput, output_schema=DeliveryState)
            .add_node("prepare", run.bind(prepare))
            .add_node("tests", run.bind(tests, reconcile=run.reconcile_attempt))
            .add_node("edit", run.bind(edit, reconcile=run.reconcile_attempt))
            .add_node("mutate", run.bind(mutate))
            .add_node("commit", run.bind(commit))
            .add_node("publish", run.bind(publish))
            .add_conditional_edges("prepare", after("prepare"), {"needs_tests": "tests", "prepared": "edit", "cancelled": END, "halted": END})
            .add_conditional_edges("tests", after("tests"), {"tests_accepted": "edit", "tests_rejected": "tests", "halted": END})
            .add_conditional_edges("edit", after("edit"), {"checked": "mutate", "check_failed": "edit", "checks_weakened": "edit",
                                                           "no_change": END, "cancelled": END, "halted": END})
            .add_conditional_edges("mutate", after("mutate"), {"mutation_survived": "edit", "mutations_caught": "commit", "halted": END})
            .add_conditional_edges("commit", after("commit"), {"committed": "publish", "halted": END})
            .add_conditional_edges("publish", after("publish"), {"published": END, "owned_head_moved": "prepare", "slice_published": "prepare", "halted": END})
            )
    return run.compile("implement", graph, declarations)
