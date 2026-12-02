"""Plain code for the acceptance test proof and the mutation sample, so implement.py stays a router (target.yaml implement invariants)."""

from collections.abc import Collection, Mapping, Sequence
from hashlib import sha256
import json
from pathlib import Path
import shlex
from typing import TYPE_CHECKING, cast

from typing_extensions import TypedDict

from foreman.check_output import (
    CheckEvidence,
    CheckOutput,
    ReportUnreadable,
    TestCases,
    TestReport,
    TestResult,
    canonical_test_id,
)
from foreman.container import ContainerUnavailable, TimedOut, ended
from foreman.contract import (
    FOREMAN_DIRECTORY,
    WORKFLOWS_PATH,
    protected,
    under_directory,
)
from foreman.slices import batch, through
from foreman.stage_output import (
    AcceptanceTestsOutput,
    FindingRecord,
    SliceRecord,
    names_mutation,
)
from foreman.workspace import InvalidVerifySkill

if TYPE_CHECKING:
    from foreman.stage_output import PlanState
    from foreman.state import ChecksState, DeliveryState
    from foreman.worker import AttemptJournal
    from foreman.workspace import CheckLog, Workspace


class MutationRecord(TypedDict):
    """One mutation the contract's command made in a sample: its file:line, the tool's id for it, and killed or survived."""

    line: str
    id: str
    result: str


def needs_tests(item: SliceRecord) -> bool:
    """Whether a criterion of the slice is proven by test or contract, so acceptance tests come before the build."""
    return any(
        criterion["proof"]["kind"] in ("test", "contract")
        for criterion in item["criteria"]
    )


def _result(cases: TestCases | None) -> str:
    if cases is None:
        return "missing"
    if cases["skipped"]:
        return "skipped"
    if cases["failed"]:
        return "failed" if not cases["passed"] else "mixed"
    return "passed"


def _batch_test_failures(
    tests: Mapping[str, str], report: TestReport, expected: TestResult
) -> list[str]:
    return [
        f"{criterion} requires {test} ({observed}) to be {expected}"
        for test, criterion in sorted(tests.items())
        if (observed := _result(report.get(test))) != expected
    ]


def batch_tests(output: object) -> dict[str, str]:
    return {
        canonical_test_id(test.test_id): test.criterion
        for test in AcceptanceTestsOutput.model_validate(output).tests
        if test.test_id is not None
    }


def recorded_batch_tests(
    state: "DeliveryState",
    journal: "AttemptJournal | None",
    plan: "PlanState | None" = None,
    *,
    exclude: int | None = None,
) -> dict[str, str]:
    """Read the latest validated writer receipt for each child whose tests have reached the check."""
    plan = plan or state["plan"]
    if not plan.batch_issues or journal is None:
        return {}
    if not batch(state):
        if not state["checks"].accepted_digest:
            return {}
        attempt_id = next(
            (
                entry.get("attempt_id")
                for entry in reversed(state.get("attempts", []))
                if entry["stage"] == "implement_tests" and entry["outcome"] == "ran"
            ),
            None,
        )
        receipt = journal.read(attempt_id) if attempt_id is not None else False
        return {} if isinstance(receipt, bool) else batch_tests(receipt.outcome.output)

    labels = {
        label
        for label, criterion in plan.build_criteria()
        if criterion["proof"]["kind"] in {"test", "contract"}
        and not label.startswith(f"#{exclude} ")
    }
    declarations: dict[str, str] = {}
    build = state.get("lane_build")
    accepted = (
        {
            receipt
            for cursor in build.cursors.values()
            for receipt in cursor.accepted_receipts.values()
        }
        if build
        else None
    )
    for entry in reversed(state.get("attempts", [])):
        if not labels:
            break
        if (
            entry["stage"] != "implement_tests"
            or entry["outcome"] != "ran"
            or (attempt_id := entry.get("attempt_id")) is None
        ):
            continue
        if accepted is not None and attempt_id not in accepted:
            continue
        receipt = journal.read(attempt_id)
        if isinstance(receipt, bool):
            continue
        found = {
            test: label
            for test, label in batch_tests(receipt.outcome.output).items()
            if label in labels
        }
        declarations.update(found)
        labels.difference_update(found.values())
    return declarations


def rejected(
    base: TestReport,
    current: TestReport,
    reports: Sequence[str],
    batch_tests: Mapping[str, str] | None = None,
    prior: Mapping[str, str] | None = None,
) -> str:
    """The evidence against the acceptance tests, or an empty string when the report lists new tests and each fails (IM5).

    The base passed its check without them, so a new test is an ID the base's report does not list."""
    if prior and (regressed := _batch_test_failures(prior, current, "passed")):
        return "The earlier slice tests must still pass. " + "\n".join(regressed)
    new = {test: cases for test, cases in current.items() if test not in base}
    if batch_tests and (unproven := _batch_test_failures(batch_tests, new, "failed")):
        return "The new batch tests must fail at the base. " + "\n".join(unproven)
    if not new:
        return (
            f"The check's test report ({', '.join(reports)}) lists none of the new tests, so the check does not collect "
            "them. Write them where the check collects them."
        )
    if passing := sorted(
        test for test, cases in new.items() if _result(cases) != "failed"
    ):
        return (
            "These new tests do not fail at the base, so they prove nothing the base lacks: "
            + ", ".join(f"{test} ({_result(new[test])})" for test in passing)
        )
    return ""


def red_proof(
    workspace: "Workspace",
    state: "DeliveryState",
    checked: CheckEvidence,
    output: object,
    journal: "AttemptJournal | None",
    *,
    child: int | None,
    log: "CheckLog | None",
    visible: Mapping[str, str] | None = None,
) -> str:
    assert "work" in state
    checks, plan, work, admitted = (
        state["checks"],
        state["plan"],
        state["work"],
        state["run"].base_sha,
    )
    baseline = checks.base_tests
    assert baseline is not None
    prior = None
    if child is not None:
        declared = AcceptanceTestsOutput.model_validate(output)
        paths = workspace.changed_files(work.attempt_head, workspace.tree(None))
        if outside := sorted(paths.difference(test.path for test in declared.tests)):
            return (
                "The test writer changed files outside its acceptance proof: "
                + ", ".join(outside)
            )
        if visible is None and work.attempt_head != admitted:
            parent = workspace.check(base=admitted, commit=work.attempt_head, log=log)
            if parent.exit:
                return f"The repository check did not pass at slice attempt parent {work.attempt_head}."
            baseline = parent.report()
        prior = (
            recorded_batch_tests(state, journal, through(plan, child), exclude=child)
            if visible is None
            else visible
        )
    return rejected(
        baseline,
        checked.report(),
        checks.test_report,
        batch_tests(output) if plan.batch_issues else None,
        prior,
    )


def digest(root: Path, paths: Sequence[str]) -> str:
    """The content digest of the accepted tests, so a later change to one, or its deletion, is seen."""
    hashed = sha256()
    for path in sorted(paths):
        file = root / path
        hashed.update(
            path.encode()
            + (b"\0" + file.read_bytes() + b"\0" if file.is_file() else b"\1")
        )
    return hashed.hexdigest()


def protected_base_drift(
    workspace: "Workspace",
    pinned: str,
    head: str,
    checks: "ChecksState",
    plan: "PlanState",
) -> str:
    item = plan.slice
    named = (
        set(item["files"])
        if item is not None and item["kind"] == "protected"
        else set[str]()
    )
    drift = sorted(
        path
        for path in workspace.changed_files(pinned, head)
        if under_directory(path, FOREMAN_DIRECTORY)
        or (
            path in named
            and (
                protected(path, checks.verify_skill) or path in checks.acceptance_tests
            )
        )
    )
    if drift:
        return (
            f"The base head {head} changed {', '.join(drift)} from the pinned base {pinned}. Nothing was merged.\n\n"
            "Adding Ready runs implement.prepare, which checks the base again without calling a worker, and halts again while the base still differs. "
            "To start over, post a foreman stop comment, which ends this run cancelled and closes its pull request. "
            "Once the issue shows the Done label, add Ready to admit a new run with the base's current contract and "
            "its own budget. If the Done label does not come, post the stop again."
        )
    try:
        workspace.verify_skill_tree(head, checks.verify_skill)
    except InvalidVerifySkill as exc:
        return (
            f"The base head {head} has an invalid verify skill at {checks.verify_skill}. Nothing was merged. Foreman found that {exc}.\n\n"
            "Restore the verify skill on the base branch and then add Ready. "
            "implement.prepare checks the base again without calling a worker. Starting over would not help."
        )
    return ""


def weakened_paths(
    workspace: "Workspace",
    checks: "ChecksState",
    changed: Collection[str],
    plan: "PlanState | None" = None,
) -> str:
    item = plan.slice if plan is not None else None
    allowed = item["files"] if item is not None and item["kind"] == "protected" else []
    lines = [
        f"{path} is a protected file"
        for path in sorted(changed)
        if protected(path, checks.verify_skill)
        and (path not in allowed or under_directory(path, WORKFLOWS_PATH))
    ]
    if (
        checks.accepted_digest
        and digest(workspace.root, checks.acceptance_tests) != checks.accepted_digest
    ):
        lines.append(
            f"The accepted tests changed: {', '.join(sorted(checks.acceptance_tests))}"
        )
    return (
        (
            "The candidate weakens the checks. Restore these before the build can publish:\n"
            + "\n".join(f"- {line}" for line in lines)
        )
        if lines
        else ""
    )


def weakened(
    workspace: "Workspace",
    checks: "ChecksState",
    plan: "PlanState",
    changed: Collection[str],
    evidence: CheckEvidence,
    batch_tests: Mapping[str, str] | None = None,
    prior: Mapping[str, str] | None = None,
) -> str:
    """The evidence that the candidate weakened the checks with its exact files, or an empty string (item 10, IM7).

    A test ID the candidate's report omits or newly marks skipped weakens the checks. A base test the slice lists as
    removed or renamed may be missing (F1). A revert that changes only files its merge commit changed may delete the tests
    that commit added (IM11)."""
    assert checks.base_tests is not None  # Prepare kept the base's report.
    try:
        current = evidence.report()
    except ReportUnreadable as exc:
        return f"The candidate weakens the checks: {exc}"
    removed = {
        canonical_test_id(entry["test"])
        for item in plan.build_slices
        for entry in item["removed_tests"]
    }
    item = plan.slice
    reverting, sha = (
        item is not None and item["kind"] == "revert",
        item.get("merge_commit_sha", "") if item else "",
    )
    outside = (
        sorted(set(changed) - workspace.changed_files(f"{sha}^", sha))
        if reverting
        else []
    )
    reverted = set(checks.base_tests) if reverting and not outside else set[str]()
    lines: list[str] = []
    for test, baseline in sorted(checks.base_tests.items()):
        cases = current.get(test)
        expected = baseline["passed"] + baseline["failed"] + baseline["skipped"]
        observed = cases["passed"] + cases["failed"] + cases["skipped"] if cases else 0
        if observed < expected and test not in removed and test not in reverted:
            lines.append(
                f"{test} is missing in the candidate's report (expected {expected} cases, found {observed})"
            )
        if cases is not None and cases["skipped"] > baseline["skipped"]:
            lines.append(f"{test} is skipped in the candidate's report")
    if plan.batch_issues and checks.accepted_digest:
        declared = batch_tests or {}
        lines += [
            f"{label} has no declared test proof"
            for label, criterion in plan.build_criteria()
            if criterion["proof"]["kind"] in ("test", "contract")
            and label not in declared.values()
        ]
        lines += _batch_test_failures(declared, current, "passed")
    if lines and outside:
        lines.append(
            f"The revert changes files merge commit {sha} did not change, so it may not delete tests: {', '.join(outside)}"
        )
    return (
        (
            "The candidate weakens the checks. Restore these before the build can publish:\n"
            + "\n".join(f"- {line}" for line in lines)
        )
        if lines
        else ""
    )


def is_test_file(path: str) -> bool:
    """Whether a path is a test file, by the conventions test runners collect: a test or tests directory, or a test_ or
    _test name. The mutation sample leaves these out, and so does review's finding for files outside the plan's list."""
    *directories, name = path.split("/")
    stem = name.rsplit(".", 1)[0]
    return (
        bool({"test", "tests"} & set(directories))
        or stem.startswith("test_")
        or stem.endswith(("_test", ".test", ".spec"))
    )


def standing(
    claims: Mapping[str, str], findings: Sequence[FindingRecord]
) -> dict[str, str]:
    """The builder's equivalent-mutation claims that no blocking review finding rejects by naming the mutation's id (IM12).
    A rejected claim's mutation is in the next sample again."""
    return {
        mutation: reason
        for mutation, reason in claims.items()
        if not any(names_mutation(finding, mutation) for finding in findings)
    }


def survived(
    workspace: "Workspace",
    state: "DeliveryState",
    *,
    output: CheckOutput,
    attempt_parent: str | None = None,
) -> "ChecksState":
    """The checks after the mutation sample, with each mutation no test notices as the failure evidence (item 15, IM6).

    The sample is up to sample_cap of the lines the checked tree changes from the base outside test files, spread evenly over
    them, because the mutation command flips no line of a test (G14). The contract's
    mutation command reads it on standard input in the attempt container. A mutation the builder named equivalent, by its
    id, is left out while its claim stands. Each surviving round counts toward the failed-check cap. The checks keep the
    sample's mutations with each result."""
    assert "work" in state
    pinned, checks = state["run"].base_sha, state["checks"]
    checks = checks.model_copy(
        update={
            "equivalent_mutations": standing(
                checks.equivalent_mutations, state["review"].findings
            )
        }
    )
    # A revert restores code from before its merge commit, so the sample takes none of its lines.
    reverting = (state["plan"].slice or {}).get("kind") == "revert"
    baseline = attempt_parent or checks.candidate_base(pinned)
    changed = (
        []
        if reverting
        else [
            line
            for line in workspace.changed_lines(baseline, checks.checked_tree)
            if not is_test_file(line.rpartition(":")[0])
        ]
    )
    cap = checks.sample_cap
    lines = (
        [changed[index * len(changed) // cap] for index in range(cap)]
        if len(changed) > cap
        else changed
    )
    printed: list[str] = []

    def log(text: str) -> None:
        output(text)
        printed.append(text)

    command = f"printf '%s\\n' {shlex.join(lines)} | {{\n{checks.mutation}\n}}"
    if lines and (
        isinstance(result := workspace.run(command, base=pinned, log=log), TimedOut)
        or result in (126, 127)
    ):
        raise ContainerUnavailable(
            f"Mutation command {checks.mutation!r} {ended(result)}.\n\n{output.text}"
        )
    checks = checks.model_copy(
        update={
            "mutations": [mutation for mutation in map(_mutation, printed) if mutation]
        }
    )
    found = [
        f"- {mutation['line']} (id {mutation['id']})"
        for mutation in checks.mutations
        if mutation["result"] == "survived"
        and mutation["id"] not in checks.equivalent_mutations
    ]
    if not found:
        return checks
    return checks.model_copy(
        update={
            "verify": "survived",
            "verify_failures": checks.verify_failures + 1,
            "failure_output": (
                "No test notices these mutations of the changed lines. Add a test that notices each one, or name it in "
                "equivalent_mutations with the reason no test can notice it:\n"
                + "\n".join(found)
            ),
        }
    )


def _mutation(text: str) -> MutationRecord | None:
    """One mutation the command printed, or None for any other output line."""
    try:
        mutation: object = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(mutation, dict):
        return None
    fields = cast(dict[object, object], mutation)
    if not all(key in fields for key in ("line", "id", "result")):
        return None
    return {
        "line": str(fields["line"]),
        "id": str(fields["id"]),
        "result": str(fields["result"]),
    }
