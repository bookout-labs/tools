"""Plain code for the acceptance test proof and the mutation sample, so implement.py stays a router (target.yaml implement invariants)."""

import json
import shlex
from collections.abc import Collection, Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from typing_extensions import TypedDict

from foreman._raw import is_dict
from foreman.check_output import (
    CheckEvidence,
    CheckOutput,
    ReportUnreadable,
    TestCases,
    TestReport,
    TestResult,
    canonical_test_id,
    test_file_matches,
)
from foreman.container import ContainerUnavailable, TimedOut, ended
from foreman.contract import (
    FOREMAN_DIRECTORY,
    WORKFLOWS_PATH,
    check_red,
    protected,
    under_directory,
)
from foreman.outcomes import Halt, stopped
from foreman.slices import only
from foreman.stage_output import (
    AcceptanceTestsOutput,
    CandidateAssertion,
    FinalCandidateProofOutput,
    FindingRecord,
    SliceRecord,
    names_mutation,
)
from foreman.workspace import (
    ImplementationRejected,
    InvalidVerifySkill,
    LiveWorkspace,
    UnrecognizedCheckout,
    WorkspaceError,
)

if TYPE_CHECKING:
    from foreman.dispatch import DispatchResult
    from foreman.stage_output import PlanState
    from foreman.state import ChecksState, DeliveryState, DeliveryUpdate, SliceProof
    from foreman.steps import StageRun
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
) -> dict[str, str]:
    """Read the latest validated writer receipt for each child whose tests have reached the check."""
    if not state["plan"].batch_issues or journal is None:
        return {}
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


def rejected(
    base: TestReport,
    current: TestReport,
    reports: Sequence[str],
    batch_tests: Mapping[str, str] | None = None,
) -> str:
    """The evidence against the acceptance tests, or an empty string when the report lists new tests and each fails (IM5).

    The base passed its check without them, so a new test is an ID the base's report does not list."""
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


def accept_red_tests(
    state: "DeliveryState", run: "StageRun", receipt: "DispatchResult"
) -> "DeliveryUpdate":
    assert "work" in state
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
        weakness = weakened_paths(
            workspace, checks, workspace.changed_files(base, workspace.tree(None))
        )
        evidence = weakness
        if not weakness:
            try:
                red_check, checked = check_red(
                    workspace, base=state["run"].base_sha, log=output
                )
                command = red_check or command
                assert checks.base_tests is not None
                report = checked.report()
                if checked.exit and checked.missing and not report:
                    evidence = (
                        "The check could not prove that the new tests fail at the base."
                    )
                else:
                    evidence = rejected(
                        checks.base_tests,
                        report,
                        checks.test_report,
                        batch_tests(receipt["output"])
                        if state["plan"].batch_issues
                        else None,
                    )
            except ReportUnreadable as exc:
                evidence = str(exc)
    except (ContainerUnavailable, WorkspaceError) as exc:
        reason = (
            Halt.env_unavailable
            if isinstance(exc, ContainerUnavailable)
            else Halt.git_failed
        )
        return {**update, **stopped(reason, str(exc)), "work": work, "checks": prior}
    if not evidence:
        accepted = checks.model_copy(
            update={
                "accepted_digest": digest(workspace.root, checks.acceptance_tests),
                "verify": "",
                "failure_output": "",
            }
        )
        return {**update, "work": work, "checks": accepted}
    ran = (
        f"\n\nCheck {command!r} {ended(checked.exit)} with the tests.\n\n"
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
    if (failures := run.failed_checks(checks)) >= run.max_rounds:
        detail = f"The acceptance tests were rejected {failures} times. {evidence}"
        return {
            **update,
            **stopped(Halt.failed_check_cap, detail),
            "work": work,
            "checks": checks,
        }
    return {**update, "work": work, "checks": checks}


def proof_tests(tests: Sequence[CandidateAssertion]) -> dict[str, str]:
    return {canonical_test_id(test.test_id): test.criterion for test in tests}


def proof_coverage(plan: "PlanState", tests: Sequence[CandidateAssertion]) -> str:
    required = {
        label
        for label, criterion in plan.build_criteria()
        if criterion["proof"]["kind"] in ("test", "contract")
    }
    declared = proof_tests(tests)
    if missing := sorted(required.difference(declared.values())):
        return "No independent assertion proof for " + ", ".join(missing)
    if set(declared.values()) - required or len(tests) != len(declared):
        return "Use each executable test ID once and map it to a pinned test or contract criterion."
    return ""


def confirmed_proof(
    child: int,
    tree: str,
    receipts: Mapping[int, "SliceProof"],
    plan: "PlanState | None" = None,
) -> "SliceProof":
    receipt = receipts.get(child)
    if (
        receipt is None
        or receipt.tree != tree
        or (plan is not None and proof_coverage(only(plan, child), receipt.tests))
    ):
        raise ImplementationRejected(
            f"Slice #{child} has no final-candidate proof for tree {tree}."
        )
    return receipt


def published_assertions(
    workspace: "Workspace",
    tree: str,
    proofs: Collection["SliceProof"],
) -> dict[str, str]:
    tests: dict[str, str] = {}
    for proof in proofs:
        if drift := sorted(
            workspace.changed_files(proof.tree, tree).intersection(proof.paths)
        ):
            raise ImplementationRejected(
                "Earlier published tests changed: " + ", ".join(drift)
            )
        for test, criterion in proof_tests(proof.tests).items():
            if tests.setdefault(test, criterion) != criterion:
                raise ImplementationRejected(
                    f"Test {test} proves multiple slice criteria."
                )
    return tests


def green_ids(
    evidence: CheckEvidence,
    files: Collection[str],
) -> list[str]:
    return sorted(
        test
        for test, cases in evidence.report().items()
        if _result(cases) == "passed"
        and any(test_file_matches(test, path) for path in files)
    )


def candidate_proof(
    workspace: LiveWorkspace,
    state: "DeliveryState",
    plan: "PlanState",
    output: FinalCandidateProofOutput,
    log: "CheckLog | None",
) -> tuple[list[CandidateAssertion], str]:
    assert "work" in state
    checks = state["checks"]
    parent, base = state["work"].attempt_head, state["run"].base_sha
    tree = checks.checked_tree
    files = set(plan.build_slices[0]["files"])
    tests = [test for control in output.controls for test in control.assertions]
    if problem := proof_coverage(plan, tests):
        return [], problem
    if invalid := sorted(
        path
        for path in set(output.fixtures)
        if path not in files or workspace.tracked_path(tree, path) != "file"
    ):
        return [], "Behavior proof fixtures must be owned files: " + ", ".join(invalid)
    protected_tests = (
        {test.path for test in tests}
        | set(output.fixtures)
        | {path for proof in checks.slice_proofs.values() for path in proof.paths}
    )
    for test in tests:
        if (
            test.path not in files
            or workspace.tracked_path(tree, test.path) != "file"
            or not test_file_matches(canonical_test_id(test.test_id), test.path)
            or canonical_test_id(test.test_id) not in checks.candidate_tests
        ):
            return (
                [],
                f"{test.criterion} must name a passing assertion in an owned test file: {test.test_id}",
            )
    for control in output.controls:
        path = control.path
        if (
            path not in files
            or path in protected_tests
            or is_test_file(path)
            or protected(path, checks.verify_skill)
            or (source := workspace.tracked_file(tree, path)) is None
        ):
            return [], f"Behavior control must change an owned production file: {path}"
        original, replacement = control.original.encode(), control.replacement.encode()
        if original == replacement or source.count(original) != 1:
            return [], f"Behavior control must replace one exact occurrence in {path}."
        changed = workspace.replace_tree_file(
            tree, path, source.replace(original, replacement, 1)
        )
        head = workspace.commit_tree(
            changed, (parent,), "Foreman behavior control", stable=True
        )
        output_log = CheckOutput(log)
        try:
            evidence = workspace.check(base=base, commit=head, log=output_log)
            report = evidence.report()
        except ReportUnreadable as exc:
            return (
                [],
                f"The behavior control in {path} produced no assertion evidence. {exc}",
            )
        declared = proof_tests(control.assertions)
        if (
            not isinstance(evidence.exit, int)
            or evidence.exit == 0
            or evidence.has_errors
            or not declared.keys() <= evidence.assertions_failed
            or _batch_test_failures(declared, report, "failed")
        ):
            return [], (
                f"The behavior control in {path} must fail the named assertions: "
                + ", ".join(declared)
                + "\n\n"
                + output_log.failure(evidence)
            )
    return tests, ""


def prove_candidate(
    state: "DeliveryState",
    run: "StageRun",
    child: int,
    receipt: "DispatchResult",
) -> "ChecksState":
    from foreman.state import SliceProof

    assert "work" in state and isinstance(run.workspace, LiveWorkspace)
    checks, workspace = state["checks"], run.workspace
    tree = checks.checked_tree
    if workspace.tree(None) != tree:
        raise UnrecognizedCheckout("The checkout differs from the green candidate.")
    plan = only(state["plan"], child)
    assert "output" in receipt
    output = FinalCandidateProofOutput.model_validate(receipt["output"])
    tests, failure = candidate_proof(workspace, state, plan, output, run.check_log)
    if failure:
        checks = checks.model_copy(
            update={
                "verify": "survived",
                "verify_failures": checks.verify_failures + 1,
                "failure_output": failure,
            }
        )
    else:
        paths = (
            set(output.fixtures)
            | {test.path for test in tests}
            | {
                path
                for path in plan.build_slices[0]["files"]
                if (
                    is_test_file(path)
                    or any(
                        test_file_matches(test, path) for test in checks.candidate_tests
                    )
                )
                and workspace.tracked_path(tree, path) == "file"
            }
        )
        proof = SliceProof(tree=tree, tests=tests, paths=sorted(paths))
        checks = checks.model_copy(
            update={"slice_proofs": {**checks.slice_proofs, child: proof}}
        )
    return checks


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
    if prior:
        lines += _batch_test_failures(prior, current, "passed")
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
        fields: object = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not is_dict(fields) or not all(
        key in fields for key in ("line", "id", "result")
    ):
        return None
    return {
        "line": str(fields["line"]),
        "id": str(fields["id"]),
        "result": str(fields["result"]),
    }
