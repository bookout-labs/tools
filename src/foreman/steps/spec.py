"""Spec: clear one repository-bound candidate with an independent check, then build it or file its children."""

from collections.abc import Callable
from functools import partial
from typing import TypeVar

import yaml
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from pydantic import TypeAdapter, ValidationError

from foreman.config import family
from foreman.contracts import InvalidOutput
from foreman.dispatch import DISPATCH
from foreman.github import (
    BATCH_CHILD,
    READY_LABEL,
    RUN_LABELS,
    SLICE_LABEL,
    ForgeError,
    PublicationReadFailed,
    find_or_create_issue,
    marked,
    post_plan_comment,
    render_slice_body,
    run_label,
    split_slice_statechart,
)
from foreman.github_http import observe_write
from foreman.lanes import resolve_lanes
from foreman.outcomes import Halt, stopped
from foreman.replay_rig import read_replay_pins
from foreman.spec_check import SpecHistory
from foreman.stage_output import (
    Assumption,
    CandidateSlice,
    GateReply,
    HumanAnswer,
    HumanPrompt,
    InvalidSlicePlan,
    SettledRuling,
    SpecAuthor,
    SpecCandidate,
    StoredSlice,
    WorkKind,
    parse_output,
    spec_digest,
)
from foreman.stages import (
    check_assumptions,
    check_files,
    check_proofs,
    clean_slices,
    reject_candidate,
)
from foreman.state import ChecksState, DeliveryState, DeliveryUpdate
from foreman.steps import StageInput, StageRun, cancel, human_stop
from foreman.workspace import LargePlan, LargePlanIndex, WorkspaceError

HALTS = [
    Halt.invalid_output,
    Halt.spec_cap,
    Halt.git_failed,
    Halt.publication_unreconciled,
]
Observed = TypeVar("Observed")


def draft(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    plan = state["plan"]
    if (
        plan.spec_candidate is not None
        and plan.spec_candidate["revision"] not in plan.rejected_revisions
    ):
        # A resumed stage keeps the candidate it already drafted.
        return {}
    target = state["run"].target()
    if selection := LargePlan.from_request(state["run"].request):
        try:
            run.workspace.fetch_commit(selection.drawing)
            selection.read(run.workspace, target["base"])
        except InvalidOutput as exc:
            return stopped(Halt.invalid_output, str(exc))
        except WorkspaceError as exc:
            return stopped(Halt.git_failed, str(exc))

    def bound(current: DeliveryState) -> list[object]:
        plan = current["plan"]
        return [target, plan.spec, plan.work_kind, plan.slice, plan.slices]

    update, _ = run.consult(DISPATCH, "spec", state, bound)
    return update


def validate(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    if (stop := human_stop(state, run)).get("stop"):
        return stop
    plan = state["plan"]
    if plan.spec_candidate is not None or plan.spec_rejection:
        # Only a new draft replaces the validated candidate or repairs a rejected one.
        return {}
    target = state["run"].target()
    repo, base = target["repo"], target["base"]
    spec_rejections_at_start = run.start.spec_rejections_at_start if run.start else 0
    verify_skill = state.get("checks", ChecksState()).verify_skill
    supplied = plan.slice is not None and not plan.spec_gate
    pending = [plan.slice] if supplied and plan.slice is not None else plan.slices
    # A supplied slice carries its parent plan's assumptions, which are checked as a draft's are.
    assumptions = [
        Assumption.model_validate(item)
        for item in (
            pending[0].get("assumptions", []) if supplied else plan.assumptions
        )
    ]
    if any(
        (scope := item.get("repository")) and scope.lower() != repo for item in pending
    ):
        return stopped(
            Halt.invalid_output,
            "foreign_repository: slice scope differs from the admitted repository.",
        )

    index: LargePlanIndex | None = None
    try:
        items = [parse_output(StoredSlice, item) for item in pending]
        selection = LargePlan.from_request(state["run"].request)
        if selection and (
            len(items) < 2 or any(item.kind != "feature" for item in items)
        ):
            return stopped(
                Halt.invalid_output,
                "A large plan needs at least two feature slices. Complete protected prerequisites before admission.",
            )
        check_proofs(items, plan.work_kind)
        check_assumptions(items, assumptions, state.get("related", []))
        if selection:
            index = selection.read(run.workspace, base)
            if len(index.get("lanes", [])) > 1:
                read_replay_pins(
                    run.workspace,
                    base,
                    selection.drawing,
                    verify_skill,
                    index["fixture"],
                    index["starting_state"],
                )
        if supplied and plan.issue_kind == "slice":
            # A filed slice's files are checked in the pinned tree, and it keeps its stored record. Admit owns its blockers.
            check_files(items, run.workspace, base, verify_skill)
            slices = pending
        else:
            slices = clean_slices(items, run.workspace, base, verify_skill)
    except InvalidSlicePlan as exc:
        if (
            index is not None
            and len(index.get("lanes", [])) > 1
            and exc.reason["kind"] == "file_path"
        ):
            return stopped(Halt.invalid_output, str(exc))
        return reject_candidate(
            plan,
            spec_digest([target, plan.spec, plan.work_kind, pending, plan.assumptions]),
            str(exc),
            run.max_rounds,
            exc.reason,
            spec_rejections_at_start=spec_rejections_at_start,
        )
    except InvalidOutput as exc:
        return stopped(Halt.invalid_output, str(exc))
    except WorkspaceError as exc:
        return stopped(Halt.git_failed, str(exc))
    if selection and index is not None:
        assignments = index.get("lanes", [])
        try:
            indexed = run.workspace.tracked_file(selection.drawing, index["slices"])
            assert indexed is not None
            pinned = TypeAdapter(list[StoredSlice]).validate_python(
                yaml.safe_load(indexed)
            )
            if len(assignments) > 1 and (
                missing := [
                    item.title
                    for item in pinned
                    if "files" not in item.model_fields_set
                ]
            ):
                raise InvalidOutput(
                    "Declare exact files for " + ", ".join(missing) + "."
                )
            expected = clean_slices(pinned, run.workspace, base, verify_skill)
            resolve_lanes(index, expected, run.workspace, base, verify_skill)
        except (InvalidOutput, UnicodeError, yaml.YAMLError, ValidationError) as exc:
            return stopped(
                Halt.invalid_output,
                f"Correct the slices in the pinned plan index: {exc}",
            )
        except WorkspaceError as exc:
            return stopped(Halt.git_failed, str(exc))
        if expected != slices:
            return reject_candidate(
                plan,
                spec_digest([target, plan.spec, pending]),
                "Use the exact slices in the pinned plan index.",
                run.max_rounds,
                spec_rejections_at_start=spec_rejections_at_start,
            )
        if len(assignments) == 1:
            by_title = {item["title"]: item for item in slices}
            slices = [by_title[title] for title in assignments[0].slices]
    stage = "triage" if supplied else "spec"
    model = state.get("models_used", {}).get(stage)
    provenance = pending[0].get("provenance") if supplied else None
    author = (
        SpecAuthor.model_validate(provenance["author"])
        if provenance
        else SpecAuthor(
            stage=stage,
            model=model or "github",
            family=family(model) if model else "github",
        )
    )
    kind: WorkKind = plan.work_kind or "feature"
    spec = plan.spec + (selection.instructions() if selection else "")
    candidate = SpecCandidate(
        slices=[
            CandidateSlice.model_validate(
                {
                    k: v
                    for k, v in item.items()
                    if k not in ("provenance", "assumptions")
                }
            )
            for item in slices
        ],
        assumptions=assumptions,
        spec=spec,
        work_kind=kind,
        author=author,
        target=target,
    )
    if candidate.revision in plan.rejected_revisions:
        return reject_candidate(
            plan,
            candidate.revision,
            "The checker already rejected this scope.",
            run.max_rounds,
            spec_rejections_at_start=spec_rejections_at_start,
        )
    # One candidate slice is built by this run, whether the issue carried it or spec drafted it. More are filed as children.
    single = len(slices) == 1
    planning = candidate.update(
        plan if single else plan.model_copy(update={"slice": None}), single=single
    )
    # An answer to the draft's question is scoped to the candidate that draft produced.
    answers: list[HumanAnswer] = [
        {**qa, "candidate": candidate.revision}
        if qa["stage"] == "spec" and "candidate" not in qa
        else qa
        for qa in plan.human_qa
    ]
    return {
        "plan": planning.model_copy(
            update={
                "spec_gate": "ready",
                "assumptions": [item.record() for item in assumptions],
                "human_qa": answers,
            }
        )
    }


def check(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    plan = state["plan"]
    target = state["run"]
    candidate = plan.spec_candidate
    assert candidate is not None
    if candidate.get("target") != target.target():
        return stopped(
            Halt.invalid_output,
            "The checker verdict does not clear the current repository-bound plan.",
        )
    update: DeliveryUpdate = {}

    def settle(current: DeliveryState, answer: str) -> DeliveryUpdate:
        # The human's answer to a checker question settles that choice for every later check of the issue.
        asked = current["plan"]
        past = SpecHistory.model_validate(asked.spec_history)
        ruling = SettledRuling(
            id=f"spec:{len(past.settled) + 1}",
            text=f"{asked.human_qa[-1]['question']}\nAnswer: {answer}",
        )
        return {
            "plan": asked.model_copy(
                update={
                    "spec_history": {
                        "rounds": past.rounds,
                        "settled": [*past.settled, ruling],
                    }
                }
            )
        }

    if not SpecHistory.cleared(plan):
        update, _ = run.consult(
            DISPATCH,
            "spec_check",
            state,
            lambda current: [(current["plan"].spec_candidate or {}).get("revision")],
            answered=settle,
        )
        plan = update.get("plan", plan)
        if update.get("halt") or update.get("stop") or not SpecHistory.cleared(plan):
            return update
    if selection := LargePlan.from_request(target.request):
        digest = candidate["revision"]
        base = target.base_sha
        try:
            index = selection.read(run.workspace, base)
            table = run.workspace.tracked_file(selection.drawing, index["keep_or_drop"])
            assert table is not None
            dispositions = table.decode()
        except (InvalidOutput, UnicodeError) as exc:
            return {**update, **stopped(Halt.invalid_output, str(exc))}
        except WorkspaceError as exc:
            return {**update, **stopped(Halt.git_failed, str(exc))}
        expected = f"approve {selection.drawing} {base} {digest}"
        question = f"Approve this drawing and base comparison?\n\n{dispositions}\n\nReply with `{expected}` or `cancel`."
        review = update.get("review", state["review"])
        revision = spec_digest(
            [
                "large plan",
                review.review_run_id,
                target.target(),
                selection.index,
                expected,
            ]
        )
        reply: GateReply = interrupt(
            HumanPrompt(
                stage="spec_check",
                question=question,
                revision=revision,
                attempts=update.get("attempts", []),
                models_used=update.get("models_used", {}),
            ).model_dump()
        )
        while reply["answer"] not in (expected, "cancel"):
            reply = interrupt(
                HumanPrompt(
                    stage="spec_check", question=question, revision=revision
                ).model_dump()
            )
        if reply["answer"] == "cancel":
            return {**update, **cancel(state, run)}
        approved = HumanAnswer(
            stage="spec_check",
            question=question,
            answer=expected,
            revision=revision,
            candidate=digest,
        )
        plan = plan.model_copy(update={"human_qa": [*plan.human_qa, approved]})
    if plan.slice is not None and (
        rulings := SpecHistory.model_validate(plan.spec_history).rulings_for(
            *plan.slices
        )
    ):
        review = state["review"].model_copy(
            update={"settled_rulings": [ruling.record() for ruling in rulings]}
        )
        update["review"] = review
    if (
        plan.slice is not None
        and target.issue is not None
        and "spec.draft" in state.get("steps", [])
    ):
        _, chart = split_slice_statechart(parse_output(StoredSlice, plan.slice))
        post_plan_comment(
            run.forge,
            target.repo,
            target.issue,
            f"### Cleared plan\n\n{plan.spec}",
            chart,
        )
    return {**update, "plan": plan}


def file_children(state: DeliveryState, run: StageRun) -> DeliveryUpdate:
    plan, target = state["plan"], state["run"]
    repo, parent, forge = target.repo, target.issue, run.forge
    assert parent is not None and plan.spec_candidate is not None
    revision = plan.spec_candidate["revision"]
    batch = all(item["kind"] == "feature" for item in plan.slices)
    prose = BATCH_CHILD if batch else ""
    assumed = [
        Assumption.model_validate(fact) for fact in plan.spec_candidate["assumptions"]
    ]
    carried = {"assumptions": assumed} if assumed else {}
    history = SpecHistory.model_validate(plan.spec_history)
    answers = [
        SettledRuling(
            id=f"{'spec-draft' if qa['stage'] == 'spec' else 'triage'}:{index}",
            text=f"{qa['question']}\nAnswer: {qa['answer']}",
        )
        for index, qa in enumerate(plan.human_qa, 1)
        if qa["stage"] in ("triage", "spec")
        or (
            qa["stage"] == "spec_check"
            and qa.get("candidate") == revision
            and qa["answer"].startswith("approve ")
        )
    ]
    numbers: dict[str, int] = {}
    released: list[int] = []

    def unreconciled(detail: str) -> DeliveryUpdate:
        return stopped(Halt.publication_unreconciled, detail)

    def ensure(
        observe: Callable[[], Observed], write: Callable[[], object]
    ) -> Observed:
        """Write only when GitHub does not show the result. A failed write may have landed, so GitHub decides."""
        if seen := observe():
            return seen
        try:
            write()
        except ForgeError as exc:
            if isinstance(exc, PublicationReadFailed) or exc.rejected:
                raise
            return observe()
        return observe_write(observe, lagging=lambda found: not found)

    try:
        # The candidate lists slices in checked dependency order, so every blocker is filed before its dependents.
        for raw in plan.slices:
            item = parse_output(StoredSlice, {**raw, "work_kind": plan.work_kind})
            # Each child carries the plan's assumptions, so its own run checks them as this one did (item 7).
            child = item.model_copy(
                update={
                    "blocker_numbers": [numbers[title] for title in item.depends_on],
                    **carried,
                }
            )
            rulings = [*history.rulings_for(raw), *answers]
            if rulings:
                child = child.model_copy(update={"settled_rulings": rulings})
            marker = f"<!-- foreman slice {spec_digest([repo.lower(), parent, child.title])} -->"
            found = find_or_create_issue(
                forge,
                repo,
                child.title,
                prose,
                [SLICE_LABEL],
                marker=marker,
                child=child,
            )
            if len(found) != 1:
                return unreconciled(
                    f"{len(found)} issues carry the marker for {child.title}."
                    if found
                    else f"GitHub does not show the child issue for {child.title} yet."
                )
            number = found[0]
            issue = forge.load_issue(repo, number)
            body = render_slice_body(marked(prose, marker), child)
            if issue["repo"].lower() != repo.lower() or issue["body"] != body:
                return unreconciled(
                    f"Issue #{number} carries the marker for {child.title} with a different repository or body."
                )
            link = ensure(
                lambda number=number: forge.parent_issue(repo, number),
                lambda number=number: forge.add_sub_issue(repo, parent, number),
            )
            if link is None or link.number != parent or not link.in_repo(repo):
                return unreconciled(
                    f"GitHub does not show #{number} under parent #{parent}."
                )
            for blocker in child.blocker_numbers:
                if not ensure(
                    lambda blocker=blocker, number=number: (
                        blocker
                        in {
                            link.number
                            for link in forge.blockers(repo, number)
                            if link.in_repo(repo)
                        }
                    ),
                    partial(forge.add_blocker, repo, number, blocker),
                ):
                    return unreconciled(
                        f"GitHub does not show #{blocker} blocking #{number}."
                    )
            numbers[child.title] = number
            if not batch and not child.ci_workflow:
                released.append(number)
            _, chart = split_slice_statechart(child)
            if chart and not body.startswith(chart):
                post_plan_comment(forge, repo, number, "", chart)
        for number in released:

            def release(number: int = number) -> None:
                forge.ensure_label(repo, READY_LABEL, RUN_LABELS[READY_LABEL])
                forge.edit_labels(repo, number, [READY_LABEL], [])

            if not ensure(
                lambda number=number: any(
                    map(run_label, forge.load_issue(repo, number)["labels"])
                ),
                release,
            ):
                return unreconciled(f"GitHub does not show #{number} released.")
    except ForgeError as exc:
        return unreconciled(
            f"GitHub could not confirm the children of #{parent} for {revision} ({exc})."
        )
    if batch:
        rulings = [*history.rulings_for(*plan.slices), *answers]
        review = state["review"].model_copy(
            update={"settled_rulings": [ruling.record() for ruling in rulings]}
        )
        return {
            "plan": plan.model_copy(
                update={
                    "batch_issues": [numbers[item["title"]] for item in plan.slices]
                }
            ),
            "review": review,
        }
    return {
        "stop": "children_filed",
        "released": [f"{repo}#{number}" for number in released],
    }


def compile_stage(
    run: StageRun,
) -> CompiledStateGraph[DeliveryState, None, StageInput, DeliveryState]:
    def ended(state: DeliveryState) -> str | None:
        if halt := state.get("halt"):
            return "exhausted" if halt == Halt.spec_cap else "halted"
        return "cancelled" if state.get("stop") == "cancelled" else None

    def after_validate(state: DeliveryState) -> str:
        if state.get("halt"):
            return (
                "foreign_repository"
                if state.get("halt_detail", "").startswith("foreign_repository")
                else "exhausted"
            )
        if state.get("stop") == "cancelled":
            return "cancelled"
        plan = state["plan"]
        return (
            "valid"
            if plan.spec_candidate is not None and plan.spec_rejection is None
            else "repair"
        )

    def after_check(state: DeliveryState) -> str:
        if stop := ended(state):
            return stop
        plan = state["plan"]
        if not SpecHistory.cleared(plan):
            return "changes"
        return "validated_single" if plan.slice is not None else "validated_parent"

    declarations = {
        "halts": [halt.value for halt in HALTS],
        "retries": {"plan_revisions": "src/foreman/models.toml#max_review_rounds"},
    }
    graph = (
        StateGraph[DeliveryState, None, StageInput, DeliveryState](
            DeliveryState, input_schema=StageInput, output_schema=DeliveryState
        )
        .add_node("draft", run.bind(draft))
        .add_node("validate", run.bind(validate))
        .add_node("check", run.bind(check))
        .add_node("file_children", run.bind(file_children))
        .add_conditional_edges(
            "draft",
            lambda state: "halted" if state.get("halt") else ended(state) or "ready",
            {"ready": "validate", "cancelled": END, "halted": END},
        )
        .add_conditional_edges(
            "validate",
            after_validate,
            {
                "foreign_repository": END,
                "exhausted": END,
                "cancelled": END,
                "repair": "draft",
                "valid": "check",
            },
        )
        .add_conditional_edges(
            "check",
            after_check,
            {
                "exhausted": END,
                "changes": "draft",
                "cancelled": END,
                "validated_single": END,
                "validated_parent": "file_children",
                "halted": END,
            },
        )
        .add_conditional_edges(
            "file_children",
            lambda state: (
                "halted"
                if state.get("halt")
                else state.get("stop") or "validated_batch"
            ),
            {"validated_batch": END, "children_filed": END, "halted": END},
        )
    )
    return run.compile("spec", graph, declarations)
