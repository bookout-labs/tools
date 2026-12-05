import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import test_runner
from foreman.adapters import Outcome
from foreman.delivery import run_delivery, stage_text
from foreman.dispatch import InvalidOutput
from foreman.dry_run import (
    DRY_CONTRACT,
    SCRIPTED_SESSION_ID,
    SCRIPTED_TOTALS,
    SCRIPTED_USAGE,
    DryRun,
    ScriptHandler,
    scripted_weights,
)
from foreman.github import IssueComment
from foreman.skill_rules import git
from foreman.spec_check import AcceptedSpecCheck, SpecHistory, SpecRound, accept
from foreman.stage_output import (
    InvalidSlicePlan,
    PlanState,
    Slice,
    SpecAuthor,
    SpecCandidate,
    SpecCheckOutput,
    load_stored_slice,
    parse_output,
)
from foreman.stages import STAGES, clean_slices
from foreman.state import ChecksState, ReviewState, RunState, StartSettings
from foreman.steps import StageRun, spec
from foreman.worker import assignment
from foreman.workspace import LiveWorkspace, RelatedCheckout
from skill_fixture import skill_fixture
from test_spec_candidate import (
    DECISION,
    PREREQUISITE_QUESTION,
    SLICE,
    WORKER_SLICE,
    prerequisite_run,
)

FINDING = dict(
    weight={
        "path": "The draft omits the required ID rule.",
        "likelihood": "some runs",
        "cost": "wrong merge",
    },
    id="f1",
    kind="contract",
    slice="Save",
    section="slice",
    summary="Keep IDs unique.",
    ruling_id=None,
    cites="Save with a unique ID.",
)


def output(findings=(), notes=()):
    return parse_output(
        SpecCheckOutput,
        dict(
            findings=[
                *findings,
                *(
                    {**note, "weight": {**note["weight"], "path": None}}
                    for note in notes
                ),
            ],
            human_question=None,
        ),
    )


def candidate(**changes):
    raw = dict(
        slices=[SLICE],
        spec="Save with a unique ID.",
        work_kind="feature",
        author=SpecAuthor(stage="spec", model="gpt-test", family="gpt"),
    )
    return SpecCandidate.model_validate({**raw, **changes})


def pinned_tree(root):
    """A tree with a regular file, a directory, a file symlink, a directory symlink and a submodule."""
    git(root, "init", "-q")
    (root / "pkg").mkdir()
    (root / "items.py").touch()
    (root / "pkg" / "mod.py").touch()
    os.symlink("items.py", root / "link.py")
    os.symlink("pkg", root / "linked")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Tree",
    )
    git(
        root,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{git(root, 'rev-parse', 'HEAD')},sub",
    )
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Submodule",
    )
    return git(root, "rev-parse", "HEAD")


class SpecCheckTests(unittest.TestCase):
    def test_checker_prompt_binds_one_exact_candidate_and_the_applicable_rulings(self):
        target = RunState(
            repo="a/api", issue=8, request="Store the id.", base_sha="a" * 40
        )
        related = RelatedCheckout(
            repository="a/engine", commit="b" * 40, checkout="/pinned/engine"
        )
        checked = candidate(target=target.target())
        record = checked.record()
        prior = candidate(spec="Old proposal")
        ruling = {"id": "spec:1", "text": "The id is case sensitive."}
        answer = {
            "stage": "spec_check",
            "question": "What is the ID format?",
            "answer": "Case sensitive.",
            "candidate": checked.revision,
        }
        stale = {**answer, "answer": "Old answer", "candidate": prior.revision}
        plan = checked.update(
            PlanState(
                human_qa=[answer, stale],
                spec_history={
                    "settled": [ruling],
                    "rounds": accept(SpecHistory(), output(), prior).history.rounds,
                },
                rejected_revisions=[prior.revision],
            ),
            single=True,
        )
        state = {
            "run": target,
            "plan": plan,
            "related": [related],
            "checks": Mock(verify_skill="verify/SKILL.md"),
        }
        stage = STAGES["spec_check"]
        instruction = (
            stage_text("spec_check")
            + stage.prepare(state, LiveWorkspace(Path.cwd()), DryRun()).instruction
        )
        projected, _ = stage.project(state, LiveWorkspace(Path.cwd()))
        prompt = assignment("spec_check", projected, instruction, None)
        inputs = json.loads(prompt.split("Delivery state:\n")[1])
        self.assertEqual(inputs["run"]["request"], target.request)
        self.assertEqual(
            inputs["plan"],
            {"spec_candidate": record, "spec_history": {"settled": [ruling]}},
        )
        self.assertEqual(inputs["human_answers"], [answer])
        for fact in (
            f"target_repository: {target.repo}",
            f"target_checkout: {Path.cwd()}",
            f"pinned base: {target.base_sha}",
            f"{related.repository} at {related.commit}: {related.checkout}",
            "Verify skill path from the pinned contract: verify/SKILL.md",
        ):
            self.assertIn(fact, prompt)
        self.assertNotIn("Old proposal", prompt)
        self.assertNotIn("Old answer", prompt)
        self.assertEqual(prompt.count(checked.spec), 1)
        self.assertEqual(plan.human_qa, [answer, stale])

    def test_common_validator_rejects_unsafe_file_lists_and_bad_dependencies(self):
        """SC4: a listed path must be a tracked regular file or absent at the pinned base, and dependencies name sibling
        titles without a cycle. A path under a tracked symlink or submodule resolves through it, so it is not absent."""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            base = pinned_tree(root)
            workspace = LiveWorkspace(root)

            def clean(*slices):
                return clean_slices(
                    [Slice.model_validate({**WORKER_SLICE, **item}) for item in slices],
                    workspace,
                    base,
                )

            self.assertEqual(
                clean(
                    {
                        "files": [
                            "items.py",
                            "new.py",
                            "pkg/mod.py",
                            "pkg/new.py",
                            "fresh/new.py",
                            "items.py/new.py",
                        ]
                    }
                )[0]["files"],
                [
                    "items.py",
                    "new.py",
                    "pkg/mod.py",
                    "pkg/new.py",
                    "fresh/new.py",
                    "items.py/new.py",
                ],
            )
            for path in (
                "pkg",
                "link.py",
                "linked",
                "linked/mod.py",
                "sub",
                "sub/mod.py",
                "/items.py",
                str(root / "items.py"),
                "../items.py",
                "pkg/../items.py",
                "./items.py",
                "pkg//mod.py",
            ):
                with (
                    self.subTest(path=path),
                    self.assertRaises(InvalidSlicePlan) as raised,
                ):
                    clean({"files": [path]})
                self.assertEqual(raised.exception.reason["kind"], "file_path")
                self.assertIn(path, raised.exception.reason["detail"])
            for path in (
                ".foreman/new-check.sh",
                "verify/recipes/login.md",
                ".github/workflows/ci.yml",
            ):
                with (
                    self.subTest(path=path),
                    self.assertRaisesRegex(InvalidSlicePlan, "own protected slice"),
                ):
                    clean_slices(
                        [Slice.model_validate({**WORKER_SLICE, "files": [path]})],
                        workspace,
                        base,
                        "verify/SKILL.md",
                    )
            first, second = (
                {"title": "First"},
                {"title": "Second", "depends_on": ["First"]},
            )
            self.assertEqual(
                [item["title"] for item in clean(second, first)], ["First", "Second"]
            )
            for slices, kind in (
                (
                    (first, second, {"title": "Third", "depends_on": ["Fourth"]}),
                    "unknown_dependency",
                ),
                (({"title": "First", "depends_on": ["First"]},), "unknown_dependency"),
                (({**first, "depends_on": ["Second"]}, second), "dependency_cycle"),
            ):
                with (
                    self.subTest(kind=kind, slices=slices),
                    self.assertRaises(InvalidSlicePlan) as raised,
                ):
                    clean(*slices)
                self.assertEqual(raised.exception.reason["kind"], kind)

    def test_the_last_allowed_rejection_of_a_file_list_or_cycle_reports_spec_cap(self):
        """SC4: within one start, each rejected draft is a plan revision, and the last one allowed halts spec_cap with no check."""
        cyclic = [
            {**WORKER_SLICE, "title": "First", "files": [], "depends_on": ["Second"]},
            {**WORKER_SLICE, "title": "Second", "files": [], "depends_on": ["First"]},
        ]
        for kind, slices in (
            ("file_path", [{**WORKER_SLICE, "files": ["linked/mod.py"]}]),
            ("dependency_cycle", cyclic),
        ):
            with self.subTest(kind=kind), TemporaryDirectory() as directory:
                root = Path(directory)
                pinned_tree(root)
                script = ScriptHandler(triage="plan", slices=slices)
                nodes = []

                def handler(
                    node, model, state, instruction, *, nodes=nodes, script=script
                ):
                    nodes.append(node)
                    script.spec = f"Draft {nodes.count('spec')}"
                    return script(node, model, state, instruction)

                with skill_fixture() as (config, scratch):
                    result = run_delivery(
                        handler,
                        repo="org/repo",
                        request="Save",
                        config=config,
                        scratch=scratch,
                        checkout=root,
                    )
                self.assertEqual(result["halt"], "spec_cap")
                self.assertEqual(result["plan"].spec_failures, config.max_review_rounds)
                self.assertEqual(result["plan"].spec_rejection["kind"], kind)
                self.assertEqual(
                    nodes, ["triage"] + ["spec"] * config.max_review_rounds
                )

    def test_only_verified_citations_send_the_candidate_back_to_draft(self):
        """SC7: the delivery graph uses checkable evidence to decide whether to redraft or carry a note."""
        request = "Reject duplicate IDs without changing the public interface."
        drafted = {
            **WORKER_SLICE,
            "criteria": [
                {
                    "text": "save() returns ids.count(item) == 1.",
                    "proof": {"kind": "drive", "not_drivable": None},
                }
            ],
        }
        summary = "The criterion dictates the expression ids.count(item) == 1."
        cases = (
            (request, True),
            ({"repository": "org/repo", "path": "items.py"}, True),
            (None, False),
            ("A quote the issue never contained.", False),
            ({"repository": "org/repo", "path": "missing.py"}, False),
            ({"repository": "org/repo", "path": "link.py"}, False),
            ({"repository": "other/repo", "path": "items.py"}, False),
        )
        for citation, blocks in cases:
            with (
                self.subTest(citation=citation),
                TemporaryDirectory() as directory,
                skill_fixture() as (config, scratch),
            ):
                root = Path(directory)
                pinned_tree(root)
                script = ScriptHandler(triage="plan", slices=[drafted])
                nodes = []

                def handler(
                    node,
                    model,
                    state,
                    instruction,
                    *,
                    citation=citation,
                    nodes=nodes,
                    script=script,
                ):
                    nodes.append(node)
                    script.spec = f"Draft {nodes.count('spec')}"
                    if node == "spec_check" and nodes.count("spec_check") == 1:
                        finding = {
                            **FINDING,
                            "slice": drafted["title"],
                            "summary": summary,
                            "cites": citation,
                        }
                        return Outcome(
                            "ran",
                            {"findings": [finding], "human_question": None},
                            usage=SCRIPTED_USAGE,
                            session_id=SCRIPTED_SESSION_ID,
                            totals=SCRIPTED_TOTALS,
                        )
                    return script(node, model, state, instruction)

                commands = []
                result = run_delivery(
                    handler,
                    repo="org/repo",
                    request=request,
                    config=config,
                    scratch=scratch,
                    checkout=root,
                    commands=commands,
                )
                (publish,) = (
                    command
                    for command in commands
                    if command[:2] == ["POST", "/repos/org/repo/pulls"]
                )
                self.assertEqual(summary in json.loads(publish[2])["body"], not blocks)
                rounds = SpecHistory.model_validate(result["plan"].spec_history).rounds
                expected = ["triage", "spec", "spec_check", "spec_check"] + (
                    ["spec", "spec_check"] if blocks else []
                )
                self.assertEqual(nodes[: len(expected) + 1], [*expected, "implement"])
                self.assertEqual(
                    [f.summary for f in rounds[0].findings], [summary] if blocks else []
                )
                self.assertEqual(
                    [f.summary for f in rounds[0].notes], [] if blocks else [summary]
                )
                self.assertEqual(result["plan"].spec_failures, int(blocks))

    def first(self):
        return accept(
            SpecHistory(), output([FINDING]), candidate(), cited=lambda _: True
        )

    def test_SC8_a_wrong_literal_boundary_or_check_returns_to_draft(self):
        week_proof = (
            "In the existing database check, request a historical week using PostgreSQL now() "
            "and assert a tally of one for an eligible row between the UTC and Central cutoffs."
        )
        week_issue = "Use the Central cutoff for historical weeks and keep PostgreSQL now() as the clock."
        cursor_proof = (
            "In the engine check, seed 51 eligible rows including imported rows whose ID order differs "
            "from time order and tied rows across pages. Assert the exact IDs and order on both pages "
            "and a final next_before === null."
        )
        cursor_issue = "The engine check asserts exact page order for imported and tied rows and the final null cursor."
        cases = (
            (
                "Assert seven bytes before LF in the repository check.",
                "Assert eight bytes before LF in the repository check for smoke 72.",
                "The file is exactly smoke 72 followed by LF.",
            ),
            ("Use the UTC cutoff for historical weeks.", week_proof, week_issue),
            (
                "Replace PostgreSQL now() with the application clock.",
                week_proof,
                week_issue,
            ),
            (
                "Assert the week-end tally with the only row before both cutoffs.",
                week_proof,
                week_issue,
            ),
            (
                "Assert page order with chronological IDs and no ties across pages.",
                cursor_proof,
                cursor_issue,
            ),
            (
                "Assert page order in the engine check and the final null cursor in Drive.",
                cursor_proof,
                cursor_issue,
            ),
        )
        for wrong, exact, issue in cases:
            with (
                self.subTest(wrong=wrong),
                TemporaryDirectory() as directory,
                skill_fixture() as (config, scratch),
            ):
                root = Path(directory)
                pinned_tree(root)
                script = ScriptHandler(triage="plan")

                def handler(
                    node,
                    model,
                    state,
                    instruction,
                    *,
                    exact=exact,
                    issue=issue,
                    script=script,
                    wrong=wrong,
                ):
                    if node == "spec":
                        self.assertIn("state exactly what it must observe", instruction)
                        plan = PlanState.model_validate(state["plan"])
                        script.slices = [
                            {
                                **WORKER_SLICE,
                                "criteria": [
                                    {
                                        "text": exact if plan.spec_failures else wrong,
                                        "proof": {"kind": "test"},
                                    },
                                ],
                            }
                        ]
                    if (
                        node == "spec_check"
                        and "Read the exact candidate" in instruction
                    ):
                        plan = PlanState.model_validate(state["plan"])
                        self.assertIn(
                            "pinned assertion, fixture and repository check entry",
                            instruction,
                        )
                        proposed = plan.spec_candidate["slices"][0]["criteria"][0][
                            "text"
                        ]
                        if proposed == wrong:
                            finding = {
                                **FINDING,
                                "kind": "proof-obligation",
                                "summary": f"The proposed proof misses the requirement: {wrong}",
                                "cites": issue,
                            }
                            return Outcome(
                                "ran",
                                {"findings": [finding], "human_question": None},
                                usage=SCRIPTED_USAGE,
                                session_id=SCRIPTED_SESSION_ID,
                                totals=SCRIPTED_TOTALS,
                            )
                        self.assertEqual(proposed, exact)
                    return script(node, model, state, instruction)

                result = run_delivery(
                    handler,
                    repo="org/repo",
                    request=issue,
                    config=config,
                    scratch=scratch,
                    checkout=root,
                )
                plan = result["plan"]
                rounds = SpecHistory.model_validate(plan.spec_history).rounds
                self.assertEqual(len(rounds), 2, result.get("halt_detail"))
                rejected, cleared = rounds
                self.assertEqual(
                    plan.rejected_revisions, [rejected.candidate["revision"]]
                )
                self.assertEqual(rejected.findings[0].cites, issue)
                self.assertEqual(
                    cleared.candidate["slices"][0]["criteria"][0]["text"], exact
                )
                self.assertTrue(SpecHistory.cleared(plan))
                steps = result["steps"]
                self.assertEqual(
                    steps[steps.index("spec.draft") : steps.index("implement.prepare")],
                    ["spec.draft", "spec.validate", "spec.check"] * 2,
                )

    def test_SC9_admitted_decisions_reach_single_reviews_and_the_relevant_children(
        self,
    ):
        compatibility = "Reloading at page one after deployment is allowed."
        scope = "Repair the route, check and drawing without an index or migration."
        request = f"Repair cursor pagination.\n\n{compatibility}\n{scope}"
        final_cursor = "On the last page, next_before === null."
        route = {
            **WORKER_SLICE,
            "title": "Repair the route",
            "settled_rulings": [compatibility, scope],
            "non_goals": ["An index or migration"],
            "criteria": [
                {"text": final_cursor, "proof": {"kind": "drive", "not_drivable": None}}
            ],
        }
        drawing = {
            **route,
            "title": "Document scope",
            "settled_rulings": [scope],
            "depends_on": [route["title"]],
        }
        for slices in ([route], [route, drawing]):
            with self.subTest(slices=len(slices)), skill_fixture() as (config, scratch):
                script = ScriptHandler(triage="plan", slices=slices)
                commands = []
                seen = {}

                def handler(
                    node, model, state, instruction, *, script=script, seen=seen
                ):
                    if node == "spec":
                        self.assertEqual(state["run"].request, request)
                        self.assertIn(
                            "explicit compatibility, release or interface decision",
                            instruction,
                        )
                    if node == "spec_check":
                        plan = state["plan"]
                        settled = SpecHistory.model_validate(plan.spec_history).settled
                        seen.update((ruling.text, ruling.id) for ruling in settled)
                        self.assertEqual(set(seen), {compatibility, scope})
                        self.assertIn(
                            "assigned to the repository check must run there",
                            instruction,
                        )
                        self.assertEqual(
                            plan.spec_candidate["slices"][0]["criteria"],
                            route["criteria"],
                        )
                    if node == "review":
                        for decision, ruling_id in seen.items():
                            self.assertIn(decision, instruction)
                            self.assertIn(ruling_id, instruction)
                    return script(node, model, state, instruction)

                result = run_delivery(
                    handler,
                    repo="org/repo",
                    request=request,
                    config=config,
                    scratch=scratch,
                    commands=commands,
                )
                self.assertEqual(
                    result["stop"], "merge_pending", result.get("halt_detail")
                )
                self.assertFalse(result["plan"].human_qa)
                self.assertEqual(
                    {
                        ruling["text"]: ruling["id"]
                        for ruling in result["review"].settled_rulings
                    },
                    seen,
                )
                children = [
                    load_stored_slice(json.loads(command[2])["body"])
                    for command in commands
                    if command[:2] == ["POST", "/repos/org/repo/issues"]
                ]
                if len(slices) == 2:
                    self.assertEqual(children[0].non_goals, route["non_goals"])
                    self.assertEqual(children[0].criteria[0].text, final_cursor)
                    self.assertEqual(
                        [child.depends_on for child in children], [[], [route["title"]]]
                    )
                    self.assertEqual(
                        [
                            {ruling.id for ruling in child.settled_rulings}
                            for child in children
                        ],
                        [{seen[compatibility], seen[scope]}, {seen[scope]}],
                    )
                else:
                    self.assertEqual(children, [])

    def test_SC9_repair_that_only_adds_a_settled_ruling_is_checked_and_filed(self):
        compatibility = "Reloading at page one after deployment is allowed."
        scope = "The repair requires no index or migration."
        request = f"Repair cursor pagination.\n\n{compatibility}\n{scope}"
        route = {
            **WORKER_SLICE,
            "title": "Repair the route",
            "settled_rulings": [scope],
            "criteria": [
                {
                    "text": "On the last page, next_before === null.",
                    "proof": {"kind": "drive", "not_drivable": None},
                }
            ],
        }
        drawing = {**route, "title": "Document scope", "depends_on": [route["title"]]}
        repaired = {**route, "settled_rulings": [compatibility, scope]}
        script = ScriptHandler(triage="plan", slices=[route, drawing])
        commands = []

        def handler(node, model, state, instruction):
            if node == "spec" and state["plan"].spec_failures:
                script.slices = [repaired, drawing]
            if (
                node == "spec_check"
                and "Read the exact candidate" in instruction
                and not state["plan"].spec_failures
            ):
                finding = {
                    **FINDING,
                    "slice": route["title"],
                    "cites": compatibility,
                    "weight": {
                        **FINDING["weight"],
                        "path": "The route draft omits the deployment ruling.",
                    },
                    "summary": "Carry the settled page-one decision into the route slice.",
                }
                return Outcome(
                    "ran",
                    {"findings": [finding], "human_question": None},
                    usage=SCRIPTED_USAGE,
                    session_id=SCRIPTED_SESSION_ID,
                    totals=SCRIPTED_TOTALS,
                )
            return script(node, model, state, instruction)

        with skill_fixture() as (config, scratch):
            result = run_delivery(
                handler,
                repo="org/repo",
                request=request,
                config=config,
                scratch=scratch,
                commands=commands,
            )
        plan = result["plan"]
        rounds = SpecHistory.model_validate(plan.spec_history).rounds
        self.assertEqual(len(rounds), 2, result.get("halt_detail"))
        rejected, cleared = rounds
        self.assertEqual(rejected.findings[0].cites, compatibility)
        self.assertEqual(plan.rejected_revisions, [rejected.candidate["revision"]])
        self.assertNotEqual(
            cleared.candidate["revision"], rejected.candidate["revision"]
        )
        self.assertTrue(SpecHistory.cleared(plan))
        self.assertEqual(result["stop"], "merge_pending", result.get("halt_detail"))
        self.assertEqual(
            [
                [ruling["text"] for ruling in item["settled_rulings"]]
                for item in cleared.candidate["slices"]
            ],
            [[compatibility, scope], [scope]],
        )
        children = [
            load_stored_slice(json.loads(command[2])["body"])
            for command in commands
            if command[:2] == ["POST", "/repos/org/repo/issues"]
        ]
        self.assertEqual(
            [(child.title, child.record()["settled_rulings"]) for child in children],
            [
                (item["title"], item["settled_rulings"])
                for item in cleared.candidate["slices"]
            ],
        )

    def test_SC9_an_unanswered_choice_still_opens_the_checker_gate(self):
        request = "Repair cursor pagination. Reloading at page one after deployment is allowed."
        question = "Which ordering should apply to tied records?"
        item = {**WORKER_SLICE, "settled_rulings": [request]}
        script = ScriptHandler(triage="plan", slices=[item])

        def handler(node, model, state, instruction):
            if node == "spec_check":
                (ruling,) = SpecHistory.model_validate(
                    state["plan"].spec_history
                ).settled
                self.assertEqual(ruling.text, request)
                return Outcome(
                    "ran",
                    {"findings": [], "human_question": question},
                    usage=SCRIPTED_USAGE,
                )
            return script(node, model, state, instruction)

        with skill_fixture() as (config, scratch):
            result = run_delivery(
                handler,
                repo="org/repo",
                request=request,
                config=config,
                scratch=scratch,
            )
        self.assertEqual(result["stop"], "needs_human")
        self.assertEqual(result["steps"][-1], "spec.check")
        self.assertIn(question, result["halt_detail"])
        self.assertNotIn("implement.prepare", result["steps"])

    def test_draft_gate_answer_reaches_the_checker_after_a_proof_finding(self):
        hosted = "Observe the save in hosted staging."
        narrowed = "Use only the local intake test to observe the save."
        script = ScriptHandler(triage="plan")
        checked = []

        def handler(node, model, state, instruction):
            plan = state["plan"]
            if node == "spec":
                if narrowed not in state.get("human_answers", []):
                    return Outcome(
                        "ran",
                        {
                            "spec": "Pending staging decision",
                            "spec_gate": "needs_human",
                            "slices": None,
                            "questions": [
                                {
                                    "question": PREREQUISITE_QUESTION,
                                    "checked_paths": [DECISION],
                                    "why_code_unanswered": "The pinned decision leaves rollout pending.",
                                }
                            ],
                            "assumptions": [],
                        },
                        usage=SCRIPTED_USAGE,
                    )
                proof = narrowed if plan.spec_failures else hosted
                script.slices = [
                    {
                        **WORKER_SLICE,
                        "criteria": [{"text": proof, "proof": {"kind": "test"}}],
                    }
                ]
            if node == "spec_check" and not scripted_weights(instruction):
                checked.append(plan.spec_candidate["revision"])
                if narrowed not in state["human_answers"]:
                    return Outcome(
                        "ran",
                        {"findings": [], "human_question": PREREQUISITE_QUESTION},
                        usage=SCRIPTED_USAGE,
                    )
                (answer,) = plan.human_qa
                self.assertIn(PREREQUISITE_QUESTION, answer["question"])
                self.assertEqual(
                    (answer["answer"], answer["candidate"]), (narrowed, checked[0])
                )
                if plan.spec_candidate["slices"][0]["criteria"][0]["text"] == hosted:
                    finding = {
                        **FINDING,
                        "kind": "proof-obligation",
                        "summary": "The candidate still requires staging.",
                        "weight": {
                            **FINDING["weight"],
                            "path": "The planned proof still needs the staging binding.",
                        },
                        "cites": {"repository": "example/engine", "path": DECISION},
                    }
                    return Outcome(
                        "ran",
                        {"findings": [finding], "human_question": None},
                        usage=SCRIPTED_USAGE,
                        session_id=SCRIPTED_SESSION_ID,
                        totals=SCRIPTED_TOTALS,
                    )
            return script(node, model, state, instruction)

        with (
            skill_fixture() as (config, scratch),
            patch("foreman.runner.load_config", return_value=config),
        ):
            forge, run = prerequisite_run(scratch, handler, setup=["test -f ready"])
            paused = run()
            self.assertEqual(paused["stop"], "needs_human")
            self.assertEqual(paused["steps"][-1], "spec.draft")
            self.assertEqual(checked, [])

            forge.answer(paused["halt_detail"], narrowed)
            resumed = run(wake=True)
            self.assertEqual(resumed["stop"], "env_unavailable")
            rejected, cleared = SpecHistory.model_validate(
                resumed["plan"].spec_history
            ).rounds
            self.assertEqual(
                checked, [rejected.candidate["revision"], cleared.candidate["revision"]]
            )
            self.assertEqual(rejected.findings[0].kind, "proof-obligation")
            self.assertEqual(
                cleared.candidate["slices"][0]["criteria"][0]["text"], narrowed
            )
            self.assertTrue(SpecHistory.cleared(resumed["plan"]))

    def test_SC10_a_checker_pauses_before_weighing_and_a_narrowing_answer_becomes_a_ruling(
        self,
    ):
        hosted = "Observe the save in hosted staging."
        narrowed = "Use only the local intake test to observe the save."
        finding = {
            **FINDING,
            "kind": "proof-obligation",
            "summary": "The candidate still calls for hosted staging.",
            "weight": {
                **FINDING["weight"],
                "path": "The planned drive reaches staging without its required binding.",
            },
            "cites": {"repository": "example/engine", "path": DECISION},
        }
        script = ScriptHandler()
        calls = []

        def handler(node, model, state, instruction):
            if scripted_weights(instruction):
                calls.append("weigh")
                return script(node, model, state, instruction)
            calls.append(node)
            plan = state["plan"]
            if node == "spec":
                proof = narrowed if plan.spec_failures else hosted
                script.slices = [
                    {
                        **WORKER_SLICE,
                        "criteria": [{"text": proof, "proof": {"kind": "test"}}],
                    }
                ]
            if node == "spec_check":
                self.assertIn("with empty `findings`", instruction)
                history = SpecHistory.model_validate(plan.spec_history)
                if not history.settled:
                    return Outcome(
                        "ran",
                        {"findings": [], "human_question": PREREQUISITE_QUESTION},
                        usage=SCRIPTED_USAGE,
                    )
                (ruling,) = history.settled
                self.assertEqual(ruling.id, "spec:1")
                self.assertEqual(
                    ruling.text, f"{PREREQUISITE_QUESTION}\nAnswer: {narrowed}"
                )
                if plan.spec_candidate["slices"][0]["criteria"][0]["text"] == hosted:
                    return Outcome(
                        "ran",
                        {"findings": [finding], "human_question": None},
                        usage=SCRIPTED_USAGE,
                        session_id=SCRIPTED_SESSION_ID,
                        totals=SCRIPTED_TOTALS,
                    )
            return script(node, model, state, instruction)

        with (
            skill_fixture() as (config, scratch),
            patch("foreman.runner.load_config", return_value=config),
        ):
            forge, run = prerequisite_run(scratch, handler, setup=["test -f ready"])
            paused = run()
            self.assertEqual(
                (paused["stop"], calls),
                ("needs_human", ["triage", "spec", "spec_check"]),
            )
            self.assertIn(PREREQUISITE_QUESTION, forge.status["Example/Engine", 8])
            self.assertEqual(paused["plan"].spec_failures, 0)
            self.assertEqual(
                SpecHistory.model_validate(paused["plan"].spec_history).rounds, []
            )
            self.assertEqual(
                (forge.created, forge.opened, forge.branches), ([], {}, {})
            )

            forge.answer(paused["halt_detail"], narrowed)
            resumed = run(wake=True)
            self.assertEqual(resumed["stop"], "env_unavailable")
            expected_calls = [
                "triage",
                "spec",
                "spec_check",
                "spec_check",
                "weigh",
                "spec",
                "spec_check",
            ]
            self.assertEqual(calls, expected_calls)
            history = SpecHistory.model_validate(resumed["plan"].spec_history)
            rejected, cleared = history.rounds
            self.assertEqual(rejected.candidate, paused["plan"].spec_candidate)
            self.assertEqual(rejected.findings[0].cites, finding["cites"])
            self.assertEqual(
                resumed["plan"].rejected_revisions, [rejected.candidate["revision"]]
            )
            self.assertEqual(cleared.findings, [])
            self.assertEqual(
                cleared.candidate["slices"][0]["criteria"][0]["text"], narrowed
            )
            writes = list(forge.status_writes)
            forge.answer(paused["halt_detail"], narrowed)
            duplicate = run(wake=True)
            self.assertEqual(
                duplicate["plan"].spec_history, resumed["plan"].spec_history
            )
            self.assertEqual((calls, forge.status_writes), (expected_calls, writes))
            self.assertEqual(
                (forge.created, forge.opened, forge.branches), ([], {}, {})
            )

    def test_SC11_an_available_or_equivalent_proof_uses_the_existing_check_path(self):
        skill_path = "verification/guide.md"
        observation = (
            "The existing database check requests a historical week and asserts a tally of one with "
            "a single eligible row between the UTC and Central cutoffs."
        )
        item = {
            **WORKER_SLICE,
            "criteria": [{"text": observation, "proof": {"kind": "test"}}],
        }
        with TemporaryDirectory() as directory, skill_fixture() as (config, scratch):
            root = Path(directory)
            pinned_tree(root)
            (root / skill_path).parent.mkdir()
            (root / skill_path).write_text(
                "The database check calls the historical-week endpoint.\n"
            )
            git(root, "add", skill_path)
            git(
                root,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.invalid",
                "commit",
                "-qm",
                "Verify skill",
            )
            base = git(root, "rev-parse", "HEAD")
            (root / skill_path).write_text("Working copy changed the proof.\n")
            contract = DRY_CONTRACT.replace(
                b".claude/skills/verify-web/SKILL.md", skill_path.encode()
            )

            def handler(node, model, state, instruction):
                if node in ("spec", "spec_check"):
                    self.assertIn(
                        f"Verify skill path from the pinned contract: {skill_path}",
                        instruction,
                    )
                    self.assertIn(
                        "same candidate revision", " ".join(instruction.split())
                    )
                    self.assertIn(f"git show {base}:<path>", instruction)
                    self.assertEqual(
                        git(root, "show", f"{base}:{skill_path}"),
                        "The database check calls the historical-week endpoint.",
                    )
                if node in ("spec_check", "implement_tests"):
                    criterion = state["plan"].spec_candidate["slices"][0]["criteria"][0]
                    self.assertEqual(criterion, item["criteria"][0])
                return script(node, model, state, instruction)

            environments = (
                "Use the running PostgreSQL test service.",
                "The browser fixture is unavailable. The pinned database test calls the same endpoint.",
            )
            for index, environment in enumerate(environments):
                with self.subTest(environment=environment):
                    script = ScriptHandler(triage="plan", slices=[item])
                    request = (
                        f"Use the Central cutoff for historical weeks. {environment}"
                    )
                    run_scratch = scratch / str(index)
                    run_scratch.mkdir()
                    with patch(
                        "foreman.delivery.DryRun",
                        side_effect=lambda **kwargs: DryRun(
                            root=root, head=base, **kwargs
                        ),
                    ):
                        result = run_delivery(
                            handler,
                            repo="org/repo",
                            request=request,
                            contract=contract,
                            config=config,
                            scratch=run_scratch,
                            checkout=root,
                        )
                    self.assertTrue(SpecHistory.cleared(result["plan"]))
                    self.assertFalse(result["plan"].human_qa)
                    self.assertIn("implement.tests", result["steps"])
                    self.assertEqual(
                        [
                            call["node"]
                            for call in script.calls
                            if call["node"] in ("spec", "spec_check")
                        ],
                        ["spec", "spec_check"],
                    )
                    self.assertEqual(result["plan"].spec_failures, 0)

    def test_a_cleared_plan_proceeds_without_the_human_and_a_stop_ends_the_run_first(
        self,
    ):
        """SC5: the model's clearance alone moves a validated plan on. The human's stop, read at the spec entry, ends the run
        cancelled before any check, build or filing."""
        target = {"repo": "a/b", "issue": 8, "base": "a" * 40}
        checked = candidate(target=target)
        plan = checked.update(PlanState(triage="supplied_slice"), single=True)
        state = {
            "run": RunState(repo="a/b", issue=8, base_sha="a" * 40),
            "start": StartSettings(
                human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
            ),
            "steps": [],
            "plan": plan.model_copy(
                update={
                    "spec_history": {
                        "rounds": accept(
                            SpecHistory(), output(), checked
                        ).history.rounds
                    }
                }
            ),
        }
        for comments, stop in (([], None), (["foreman stop"], "cancelled")):
            with self.subTest(stop=stop):
                forge = Mock(
                    **{
                        "ready_labeled_at.return_value": None,
                        "issue_comment_records.return_value": [
                            IssueComment.model_validate(
                                {"user": {"login": "fixture-owner"}, "body": body}
                            )
                            for body in comments
                        ],
                    }
                )
                run = StageRun(
                    workspace=Mock(),
                    forge=forge,
                    check_log=None,
                    max_rounds=3,
                    start=StartSettings(
                        human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
                    ),
                    dispatch=Mock(side_effect=AssertionError("no worker call")),
                    apply=Mock(),
                )
                ended = spec.compile_stage(run).invoke(state)
                self.assertEqual(
                    (ended.get("stop"), ended.get("halt"), ended.get("steps")),
                    (
                        stop,
                        None,
                        ["spec.validate"] if stop else ["spec.validate", "spec.check"],
                    ),
                )
                self.assertTrue(SpecHistory.cleared(ended["plan"]))
                self.assertEqual(
                    {call[0] for call in forge.method_calls},
                    {"issue_comment_records", *(["ready_labeled_at"] if stop else [])},
                )
                self.assertNotIn("human_approval", PlanState.model_fields)

    def test_a_slice_whose_changes_belong_in_a_related_repository_stops_before_the_check(
        self,
    ):
        """SC1 and SC2: a related repository is a read root, never a write scope. Validate stops a slice scoped to it with
        foreign_repository before any paid check, and the checker reads the related checkout at its pin to catch the
        implied case, including a path that exists in both repositories."""
        related = RelatedCheckout(
            repository="a/api",
            commit="c" * 40,
            checkout="/state/foreman/runs/a/b/8.related/a/api",
        )
        state = {
            "run": RunState(repo="a/b", issue=8, base_sha="a" * 40),
            "related": [related],
            "steps": [],
            "start": StartSettings(
                human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
            ),
            "plan": PlanState(
                triage="supplied_slice",
                slice={
                    **SLICE,
                    "depends_on": [],
                    "blocker_numbers": [],
                    "repository": "a/api",
                },
            ),
        }
        forge = Mock(
            **{
                "ready_labeled_at.return_value": None,
                "issue_comment_records.return_value": [],
            }
        )
        dispatch = Mock(side_effect=AssertionError("no worker call"))
        run = StageRun(
            workspace=Mock(),
            forge=forge,
            check_log=None,
            max_rounds=3,
            start=StartSettings(
                human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
            ),
            dispatch=dispatch,
            apply=Mock(),
        )
        ended = spec.compile_stage(run).invoke(state)
        self.assertEqual(
            (ended["halt"], ended["halt_detail"].split(":")[0], ended["steps"]),
            ("invalid_output", "foreign_repository", ["spec.validate"]),
        )
        dispatch.assert_not_called()
        workspace = Mock(**{"root.resolve.return_value": "/state/foreman/runs/a/b/8"})
        instruction = " ".join(
            (
                stage_text("spec_check")
                + STAGES["spec_check"].prepare(state, workspace, forge).instruction
            ).split()
        )
        for text in (
            "the pinned target and related repository checkouts",
            f"a/api at {'c' * 40}: {related.checkout}",
        ):
            self.assertIn(text, instruction)

    def filed(self, protected_files):
        """A cleared one-feature plan that needs a protected change, drafted as that change's own protected slice and the
        feature depending on it. It returns the stage's result and the fake GitHub it filed the children on."""
        from test_runner import FakeGitHub

        run_state = RunState(repo="Example/Engine", issue=8, base_sha="a" * 40)
        protected = {
            **SLICE,
            "title": "Run the new suite in the check",
            "kind": "protected",
            "files": protected_files,
            "depends_on": [],
            "blocker_numbers": [],
        }
        feature = {**SLICE, "depends_on": [protected["title"]], "blocker_numbers": []}
        checked = candidate(slices=[protected, feature], target=run_state.target())
        plan = checked.update(
            PlanState(
                triage="plan",
                work_kind="feature",
                issue_kind="parent",
                spec_history={
                    "rounds": accept(SpecHistory(), output(), checked).history.rounds
                },
            ),
            single=False,
        )
        github = FakeGitHub(["Ready"])
        start = StartSettings(
            human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
        )
        run = StageRun(
            workspace=Mock(),
            forge=github,
            check_log=None,
            max_rounds=3,
            start=start,
            dispatch=Mock(side_effect=AssertionError("no worker call")),
            apply=Mock(),
        )
        ended = spec.compile_stage(run).invoke(
            {"run": run_state, "start": start, "steps": [], "plan": plan}
        )
        return ended, github

    def test_a_protected_change_is_its_own_child_with_ready_and_the_feature_depends_on_it(
        self,
    ):
        """SC6: a plan that needs a check command change is a parent. Check routes it validated_parent, and file_children
        files the protected slice with Ready and the feature with a dependency on it, so the protected child runs first."""
        ended, github = self.filed(
            [".foreman/check.sh", ".claude/skills/verify-web/recipes/login.md"]
        )
        self.assertEqual(ended["stop"], "children_filed")
        self.assertEqual(
            [title for title, _, _ in github.created],
            ["Run the new suite in the check", "Save"],
        )
        self.assertEqual(github.dependencies, {102: [101]})
        self.assertEqual(
            github.release_labels(),
            [
                ("Example/Engine", 101, ["Ready"], []),
                ("Example/Engine", 102, ["Ready"], []),
            ],
        )
        stored = json.loads(
            github.created[0][1].partition("```json\n")[2].removesuffix("\n```")
        )
        self.assertEqual(stored["kind"], "protected")

    def test_a_ci_workflow_slice_is_filed_without_ready(self):
        """protected_rule: Foreman never builds a CI workflow change, so its child carries no Ready. The feature still
        carries Ready and waits on it as a blocker."""
        ended, github = self.filed([".github/workflows/ci.yml"])
        self.assertEqual(ended["stop"], "children_filed")
        self.assertEqual(github.dependencies, {102: [101]})
        self.assertEqual(
            github.release_labels(), [("Example/Engine", 102, ["Ready"], [])]
        )
        self.assertEqual(ended["released"], ["Example/Engine#102"])

    def test_the_draft_prompt_puts_a_protected_change_in_its_own_slice(self):
        drafted = " ".join(stage_text("spec").split())
        self.assertIn(
            "puts that change in its own protected slice. Name the individual files. File the slice as its own "
            "issue and make the feature depend on it. File a CI workflow slice without Ready.",
            drafted,
        )

    def test_native_fixture_and_contradictions(self):
        raw = json.loads(Path("tests/fixtures/spec-check.json").read_text())
        checked = parse_output(SpecCheckOutput, raw)
        self.assertEqual(accept(SpecHistory(), checked, candidate()).verdict, "clear")
        self.assertEqual(accept(SpecHistory(), output(), candidate()).verdict, "clear")
        for verdict in ("clear", "gaps"):
            with self.assertRaises(InvalidOutput):
                parse_output(SpecCheckOutput, {**raw, "verdict": verdict})
        for summary in ("", " \t"):
            with self.assertRaises(InvalidOutput):
                output([{**FINDING, "summary": summary}])
        self.assertEqual(
            output([{**FINDING, "summary": "  Valid.  "}]).findings[0].summary, "Valid."
        )

    def test_clear_approval_is_bound_and_round_history_roundtrips(self):
        accepted = accept(SpecHistory(), output(notes=[FINDING]), candidate())
        self.assertEqual(accepted.verdict, "clear")
        self.assertTrue(accepted.approval.matches(candidate()))
        self.assertFalse(accepted.approval.matches(candidate(spec="Changed")))
        self.assertEqual(
            SpecHistory.model_validate_json(accepted.history.model_dump_json()),
            accepted.history,
        )
        self.assertEqual(accepted.history.rounds[0].notes[0].id, "f1")
        self.assertEqual(
            AcceptedSpecCheck.model_validate_json(accepted.model_dump_json()), accepted
        )
        for history, approval in (
            (self.first().history, accepted.approval),
            (accepted.history, None),
            (accepted.history, {"revision": "0" * 64, "round": 1}),
            (accepted.history, {"revision": candidate().revision, "round": 2}),
        ):
            with (
                self.subTest(approval=approval),
                self.assertRaisesRegex(ValueError, "approval must match"),
            ):
                AcceptedSpecCheck(history=history, approval=approval)
            raw = dict(
                history=json.loads(history.model_dump_json()),
                approval=approval.model_dump()
                if hasattr(approval, "model_dump")
                else approval,
            )
            with self.assertRaisesRegex(ValueError, "approval must match"):
                AcceptedSpecCheck.model_validate_json(json.dumps(raw))

    def test_rounds_store_only_the_checked_candidate_and_its_report(self):
        raw = self.first().history.model_dump()
        for extra in ("resolutions", "interdiff"):
            entry = {**raw["rounds"][0], extra: {}}
            with (
                self.subTest(extra=extra),
                self.assertRaisesRegex(ValueError, "Extra inputs are not permitted"),
            ):
                SpecRound(**entry)

    def test_targets_missing_renamed_and_duplicate_titles(self):
        for payload in (
            output([{**FINDING, "slice": "Missing"}]),
            output(notes=[{**FINDING, "slice": "Missing"}]),
        ):
            with self.assertRaisesRegex(InvalidOutput, "unknown candidate slice"):
                accept(SpecHistory(), payload, candidate())
        renamed = candidate(slices=[{**SLICE, "title": "Renamed"}])
        with self.assertRaisesRegex(InvalidOutput, "unknown candidate slice"):
            accept(self.first().history, output([FINDING]), renamed)
        accepted = accept(
            self.first().history,
            output([{**FINDING, "slice": "Renamed"}]),
            renamed,
            cited=lambda _: True,
        )
        self.assertEqual(accepted.verdict, "gaps")
        self.assertEqual(accept(accepted.history, output(), renamed).verdict, "clear")
        with self.assertRaisesRegex(ValueError, "titles must be unique"):
            candidate(slices=[SLICE, SLICE])

    def test_a_plan_level_finding_names_no_slice(self):
        # App #1067 run b: a clear verdict whose one note concerns the plan's spec, not a slice.
        plan_note = dict(
            weight=FINDING["weight"],
            id="N1",
            kind="proof-obligation",
            section="spec",
            summary="Name the proof for the whole plan.",
            ruling_id=None,
        )
        accepted = accept(SpecHistory(), output(notes=[plan_note]), candidate())
        self.assertEqual(accepted.verdict, "clear")
        self.assertTrue(accepted.approval.matches(candidate()))
        self.assertEqual(
            SpecHistory.model_validate_json(accepted.history.model_dump_json()),
            accepted.history,
        )
        work_kind = dict(
            plan_note, id="f2", section="work_kind", cites=FINDING["cites"]
        )
        self.assertEqual(
            accept(
                SpecHistory(), output([work_kind]), candidate(), cited=lambda _: True
            ).verdict,
            "gaps",
        )
        # The schema itself rules out an invented slice on a plan finding and a missing one on a slice finding.
        for bad in (
            {**plan_note, "slice": "plan"},
            {**FINDING, "section": "spec"},
            {k: v for k, v in FINDING.items() if k != "slice"},
        ):
            with self.subTest(bad=bad), self.assertRaises(InvalidOutput):
                output(notes=[bad])
        shapes = SpecCheckOutput.model_json_schema()["$defs"]
        self.assertEqual(
            shapes["PlanFinding"]["properties"]["section"]["enum"],
            ["spec", "work_kind"],
        )
        self.assertNotIn("slice", shapes["PlanFinding"]["properties"])
        self.assertIn("slice", shapes["SliceFinding"]["required"])
        for shape in ("PlanFinding", "SliceFinding"):
            self.assertIn("cites", shapes[shape]["required"])

    def test_ids_are_unique_within_a_round_only(self):
        for payload in (
            dict(findings=[FINDING, FINDING]),
            dict(findings=[FINDING], notes=[FINDING]),
        ):
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(InvalidOutput, "unique within a round"),
            ):
                accept(SpecHistory(), output(**payload), candidate())
        # Engine #1225: round 3 repeated an earlier note's ID. Each round reports on its own candidate.
        noted = accept(SpecHistory(), output(notes=[FINDING]), candidate())
        changed = candidate(spec="Changed")
        second = accept(noted.history, output([FINDING]), changed, cited=lambda _: True)
        self.assertEqual(second.verdict, "gaps")
        for payload in (
            output(notes=[FINDING]),
            output([{**FINDING, "summary": "Different gap."}]),
        ):
            with self.subTest(payload=payload):
                third = accept(second.history, payload, candidate(spec="Again"))
                self.assertEqual(len(third.history.rounds), 3)
        self.assertEqual(
            accept(second.history, output(notes=[FINDING]), changed).verdict, "clear"
        )

    def test_verdict_and_clearance_follow_the_latest_check_of_a_revision(self):
        gaps = self.first()
        self.assertEqual([f.id for f in gaps.findings], ["f1"])
        self.assertFalse(gaps.history.clears(candidate().revision))
        cleared = accept(gaps.history, output(), candidate())
        self.assertTrue(cleared.history.clears(candidate().revision))
        self.assertTrue(cleared.approval.matches(candidate()))
        reopened = accept(
            cleared.history, output([FINDING]), candidate(), cited=lambda _: True
        )
        self.assertFalse(reopened.history.clears(candidate().revision))
        self.assertFalse(cleared.history.clears(candidate(spec="Unchecked").revision))
        plan = PlanState(
            spec_candidate=candidate().record(),
            spec_history={"rounds": cleared.history.rounds},
        )
        self.assertTrue(SpecHistory.cleared(plan))
        self.assertFalse(
            SpecHistory.cleared(plan.model_copy(update={"spec_candidate": None}))
        )

    def test_settled_rulings_turn_findings_into_notes_and_unknown_rulings_fail(self):
        past = SpecHistory(settled=[dict(id="design:1", text="Use a unique ID.")])
        current = candidate()
        accepted = accept(
            past,
            output([{**FINDING, "ruling_id": "design:1"}]),
            current,
            cited=lambda _: True,
        )
        self.assertEqual(accepted.verdict, "clear")
        self.assertEqual(accepted.history.rounds[0].notes[0].id, "f1")
        self.assertEqual(accepted.history.settled, past.settled)
        for payload in (
            output([{**FINDING, "ruling_id": "unknown"}]),
            output(notes=[{**FINDING, "ruling_id": "unknown"}]),
            output([{**FINDING, "ruling_id": "finding:f1"}]),
        ):
            with (
                self.subTest(payload=payload),
                self.assertRaisesRegex(InvalidOutput, "unknown settled ruling"),
            ):
                accept(self.first().history, payload, current)

    def test_candidate_snapshot_is_preserved(self):
        current = candidate()
        accepted = accept(SpecHistory(), output(), current)
        checked_revision = accepted.history.rounds[0].candidate["revision"]
        current.slices[0].non_goals.append("Changed after acceptance")
        self.assertFalse(accepted.approval.matches(current))
        self.assertEqual(
            accepted.history.rounds[0].candidate["revision"], checked_revision
        )
        raw = json.loads(accepted.history.model_dump_json())
        raw["rounds"][0]["candidate"]["spec"] = "Tampered"
        with self.assertRaises(ValueError):
            SpecHistory.model_validate(raw)


class LargePlanAdmissionTests(unittest.TestCase):
    def test_keep_or_drop_table_is_shown_once_and_the_approval_stays_in_worker_context(
        self,
    ):
        from foreman.stage_output import HumanPrompt

        drawing, base = "a" * 40, "b" * 40
        target = RunState(
            repo="a/b",
            issue=8,
            request=f"Build the plan\n\nlarge plan {drawing} plan.yaml",
            base_sha=base,
        )
        checked = candidate(target=target.target())
        history = accept(SpecHistory(), output(), checked).history
        plan = checked.update(
            PlanState(spec_history=history.model_dump()), single=False
        )
        index = {**plan_index(base), "keep_or_drop": "plans/current-state.md"}
        table = "## Keep-or-drop reconciliation\n\n| Admission difference | Keep the existing route |\n"
        full_table = (
            "# Current behavior\n\n"
            + table
            + "\n## Executable source inventory\n"
            + "```text\n"
            + "RAW-REGEX-PROBE\n" * 1300
            + "```\n"
        )
        workspace = Mock()
        workspace.tracked_file.side_effect = lambda _, path: {
            "plan.yaml": json.dumps(index).encode(),
            index["keep_or_drop"]: full_table.encode(),
        }.get(path, b"Pinned context")
        run = StageRun(workspace, Mock(), None, 3, Mock(), Mock())
        exact = f"approve {drawing} {base} {checked.revision}"

        with patch.object(
            spec, "interrupt", return_value={"answer": exact}
        ) as interrupt:
            approved = spec.check(
                {"run": target, "plan": plan, "review": ReviewState()}, run
            )

        human_prompt = HumanPrompt.model_validate(interrupt.call_args.args[0])
        self.assertIn(table.strip(), human_prompt.question)
        self.assertIn(f"{drawing}:{index['keep_or_drop']}", human_prompt.question)
        self.assertNotIn("Current behavior", human_prompt.question)
        self.assertNotIn("RAW-REGEX-PROBE", human_prompt.question)
        self.assertLess(len(human_prompt.question), 1000)
        self.assertIn(exact, human_prompt.question)
        worker_prompt = assignment(
            "spec_check",
            {"run": target, "plan": approved["plan"]},
            "Check the plan.",
            None,
        )
        (answer,) = json.loads(worker_prompt.split("Delivery state:\n")[1])[
            "human_answers"
        ]
        self.assertNotIn("Admission difference", worker_prompt)
        for reference in (drawing, base, checked.revision, index["keep_or_drop"]):
            self.assertIn(reference, answer["question"])
        self.assertEqual(answer["answer"], exact)
        self.assertEqual(answer["candidate"], checked.revision)
        self.assertEqual(answer["revision"], human_prompt.revision)

    def test_selection_and_index_are_read_at_the_pinned_drawing(self):
        from foreman.workspace import LargePlan

        drawing, base = "a" * 40, "b" * 40
        selection = LargePlan.from_body(
            f"large plan {drawing} plans/index.yaml\nOriginal request"
        )
        self.assertEqual(
            selection,
            LargePlan.from_request(
                f"Title\n\nlarge plan {drawing} plans/index.yaml\nOriginal request"
            ),
        )
        self.assertIsNone(
            LargePlan.from_body(
                f"Ordinary request\nlarge plan {drawing} plans/index.yaml"
            )
        )
        for line in (
            "large plan",
            f"large plan {drawing[:8]} index.yaml",
            f"large plan {drawing} ../index.yaml",
        ):
            with self.subTest(line=line), self.assertRaises(InvalidOutput):
                LargePlan.from_body(line)
        workspace = Mock()
        keys = (
            "brief",
            "drawing",
            "glossary",
            "decisions",
            "projection",
            "keep_or_drop",
            "slices",
            "trace",
            "fixture",
            "starting_state",
        )
        index = {"base": base, **{key: f"plans/{key}.md" for key in keys}}

        def read(revision, path):
            self.assertEqual(revision, drawing)
            return (
                json.dumps(index).encode()
                if path == "plans/index.yaml"
                else b"pinned contents"
            )

        workspace.tracked_file.side_effect = read
        workspace.contains_commit.return_value = False
        self.assertEqual(selection.read(workspace, base), index)
        with self.assertRaisesRegex(InvalidOutput, "admitted base"):
            selection.read(workspace, "c" * 40)

    def test_exact_drawing_answer_uses_the_existing_reply_marker(self):
        from foreman.stage_output import HumanPrompt, spec_digest

        expected = f"approve {'a' * 40} {'b' * 40} {'c' * 64}"
        question = f"Approve this drawing and base comparison?\n\nKeep the existing route.\n\nReply with `{expected}` or `cancel`."
        prompt = HumanPrompt(
            stage="spec_check",
            revision=spec_digest(["run one", expected]),
            question=question,
        )
        newer = prompt.model_copy(
            update={"revision": spec_digest(["run two", expected])}
        )
        self.assertIn(expected, prompt.reply)
        self.assertEqual(
            prompt.answer_in(f"{prompt.answer_marker}\n{expected}"), expected
        )
        self.assertEqual(prompt.answer_in(f"{prompt.answer_marker}\ncancel"), "cancel")
        for reply in (
            "approved",
            expected[:-1] + "d",
            expected.replace("b" * 40, "e" * 40),
        ):
            self.assertIsNone(prompt.answer_in(f"{prompt.answer_marker}\n{reply}"))
        self.assertIsNone(newer.answer_in(f"{prompt.answer_marker}\n{expected}"))


def plan_index(base):
    return {
        "base": base,
        "slices": "slices.yaml",
        **dict.fromkeys(
            (
                "brief",
                "drawing",
                "glossary",
                "decisions",
                "projection",
                "keep_or_drop",
                "trace",
                "fixture",
                "starting_state",
            ),
            "context.md",
        ),
    }


class LargePlanGitTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Fixture")
        git(self.root, "config", "user.email", "fixture@example.invalid")
        self.workspace = LiveWorkspace(self.root)

    def commit(self, files):
        for path, content in files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "Fixture")
        return git(self.root, "rev-parse", "HEAD")

    def pin(self, base, slices):
        from foreman.workspace import LargePlan

        drawing = self.commit(
            {
                "index.yaml": json.dumps(plan_index(base)).encode(),
                "slices.yaml": json.dumps(slices).encode(),
                "context.md": b"Pinned plan context",
            }
        )
        git(self.root, "switch", "--detach", base)
        return LargePlan(drawing, "index.yaml")

    def spec_stage(self, base, slices, human_login):
        selection = self.pin(base, slices)
        forge = test_runner.FakeGitHub()
        forge.body = f"large plan approved {selection.drawing} {selection.index}"
        state = {
            "run": RunState(
                repo="a/b",
                issue=8,
                base_sha=base,
                request=f"Build the plan\n\n{forge.body}",
            ),
            "plan": PlanState(triage="plan", issue_kind="parent"),
            "review": ReviewState(),
            "checks": ChecksState(),
        }
        run = StageRun(
            self.workspace,
            forge,
            None,
            3,
            Mock(side_effect=AssertionError("paid call")),
            Mock(),
            start=StartSettings(
                human_login=human_login, max_tokens=1, max_budget_usd="1"
            ),
        )
        return spec.compile_stage(run), forge, state

    def test_owner_preapproval_files_the_committed_candidate_without_paid_calls(self):
        base = self.commit({"README.md": b"Base"})
        save = {**WORKER_SLICE, "title": "Save"}
        load = {
            **WORKER_SLICE,
            "title": "Load",
            "files": ["load.py"],
            "depends_on": ["Save"],
        }
        graph, forge, state = self.spec_stage(base, [load, save], "OCTOCAT")

        result = graph.invoke(state)

        self.assertNotIn("__interrupt__", result)
        self.assertEqual(result["steps"][-1], "spec.file_children")
        plan = result["plan"]
        self.assertEqual([item["title"] for item in plan.slices], ["Save", "Load"])
        self.assertEqual(
            (plan.issue_kind, plan.work_kind, plan.slice), ("parent", "feature", None)
        )
        self.assertEqual(plan.batch_issues, [101, 102])
        self.assertEqual(forge.blockers("a/b", 102)[0].number, 101)
        self.assertEqual(SpecHistory.model_validate(plan.spec_history).rounds, [])
        (approval,) = plan.human_qa
        self.assertEqual(approval["candidate"], plan.spec_candidate["revision"])
        self.assertIn("Owner pre-approval by octocat", approval["question"])
        self.assertIn(approval["question"], forge.created[0][1])

    def test_author_mismatch_still_drafts_checks_and_pauses_for_approval(self):
        base = self.commit({"README.md": b"Base"})
        slices = [WORKER_SLICE, {**WORKER_SLICE, "title": "Load", "files": ["load.py"]}]
        graph, forge, state = self.spec_stage(base, slices, "different-owner")

        def consult(_, name, current, *args, **kwargs):
            plan = current["plan"]
            if name == "spec":
                return {
                    "plan": plan.model_copy(
                        update={"spec": "Build the plan", "slices": slices}
                    )
                }, ""
            checked = SpecCandidate.from_record(plan.spec_candidate)
            history = accept(SpecHistory(), output(), checked).history
            return {
                "plan": plan.model_copy(update={"spec_history": history.model_dump()})
            }, ""

        with patch.object(StageRun, "consult", side_effect=consult) as worker:
            result = graph.invoke(state)

        self.assertEqual(
            [call.args[1] for call in worker.call_args_list], ["spec", "spec_check"]
        )
        (gate,) = result["__interrupt__"]
        self.assertIn(
            "Approve this drawing and base comparison?", gate.value["question"]
        )
        self.assertEqual(forge.created, [])

    def test_owner_preapproval_rejects_invalid_committed_slices_before_filing(self):
        base = self.commit({"README.md": b"Base"})
        for slices, error in (
            ([], "at least two feature slices"),
            ([{"title": "Missing fields"}], "slices.yaml:"),
            (
                [WORKER_SLICE, {**WORKER_SLICE, "title": "Load"}],
                "save.py is declared by both",
            ),
        ):
            with self.subTest(error=error):
                graph, forge, state = self.spec_stage(base, slices, "octocat")
                result = graph.invoke(state)
                self.assertEqual(result["halt"], "invalid_output")
                self.assertIn(error, result["halt_detail"])
                self.assertEqual(forge.created, [])

    def test_exact_base_needs_no_explicit_file_list(self):
        base = self.commit({"README.md": b"Base"})
        selection = self.pin(
            base, [{k: v for k, v in WORKER_SLICE.items() if k != "files"}]
        )
        self.assertEqual(selection.read(self.workspace, base), plan_index(base))

    def test_advanced_base_accepts_unrelated_files_and_rejects_overlaps(self):
        base = self.commit(
            {
                ".foreman/contract.yaml": DRY_CONTRACT,
                ".claude/skills/verify-web/SKILL.md": b"Pinned verification",
            }
        )
        selection = self.pin(base, [WORKER_SLICE])
        unrelated = self.commit(
            {".claude/skills/verify-web-extra/notes.md": b"Unrelated"}
        )
        self.assertEqual(selection.read(self.workspace, unrelated), plan_index(base))

        for path in (
            "save.py",
            ".foreman/contract.yaml",
            ".claude/skills/verify-web/check.py",
        ):
            with self.subTest(path=path):
                git(self.root, "switch", "--detach", base)
                changed = self.commit({path: b"Changed"})
                with self.assertRaises(InvalidOutput) as rejected:
                    selection.read(self.workspace, changed)
                self.assertIn(changed, str(rejected.exception))
                self.assertIn(path, str(rejected.exception))

    def test_advanced_base_still_checks_workflows_when_contract_is_absent(self):
        base = self.commit({"README.md": b"Base"})
        selection = self.pin(base, [WORKER_SLICE])
        changed = self.commit({".github/workflows/check.yaml": b"Changed"})
        with self.assertRaisesRegex(InvalidOutput, r"\.github/workflows/check\.yaml"):
            selection.read(self.workspace, changed)

    def test_advanced_base_rejects_unreadable_pinned_contract(self):
        base = self.commit({".foreman/contract.yaml": bytes([255])})
        selection = self.pin(base, [WORKER_SLICE])
        changed = self.commit({"README.md": b"Unrelated"})
        with self.assertRaisesRegex(InvalidOutput, r"\.foreman/contract\.yaml"):
            selection.read(self.workspace, changed)

    def test_advanced_base_requires_a_nonempty_slice_list_with_explicit_files(self):
        base = self.commit({"README.md": b"Base"})
        for slices in ([], [{k: v for k, v in WORKER_SLICE.items() if k != "files"}]):
            with self.subTest(slices=slices):
                git(self.root, "switch", "--detach", base)
                selection = self.pin(base, slices)
                changed = self.commit({"README.md": b"Unrelated"})
                with self.assertRaisesRegex(InvalidOutput, rf"{changed}.*slices\.yaml"):
                    selection.read(self.workspace, changed)

    def test_non_ancestor_base_is_rejected(self):
        base = self.commit({"README.md": b"Base"})
        sibling = self.commit({"sibling.txt": b"Separate branch"})
        selection = self.pin(sibling, [WORKER_SLICE])
        git(self.root, "switch", "--detach", base)
        admitted = self.commit({"README.md": b"Advanced on main"})
        with self.assertRaisesRegex(InvalidOutput, rf"{admitted}.*ancestor"):
            selection.read(self.workspace, admitted)


class LargePlanValidationTests(unittest.TestCase):
    def test_mismatch_reaches_the_next_draft_with_slice_titles_and_field_names(self):
        drawing, base = "a" * 40, "b" * 40
        index = plan_index(base)
        save = {**WORKER_SLICE, "title": "Save"}
        load = {**WORKER_SLICE, "title": "Load", "files": ["load.py"]}
        pinned = [save, load]
        workspace = Mock()
        workspace.tracked_path.return_value = "absent"
        workspace.tracked_file.side_effect = lambda _, path: {
            "plan.yaml": json.dumps(index).encode(),
            "slices.yaml": json.dumps(pinned).encode(),
            "context.md": b"Pinned context",
        }[path]
        run = StageRun(workspace, Mock(), None, 3, Mock(), Mock())
        target = RunState(
            repo="a/b",
            issue=8,
            base_sha=base,
            request=f"Build the plan\n\nlarge plan {drawing} plan.yaml",
        )
        for slices, expected in (
            (
                [{**save, "non_goals": ["Publishing"]}, {**load, "stateful": False}],
                ("Save", "non_goals", "Load", "stateful"),
            ),
            ([load, save], ("order", "Save", "Load")),
            ([save, load, {**save, "title": "Extra"}], ("count", "2", "3")),
            ([save, {**load, "title": "Read"}], ("title", "Load", "Read")),
        ):
            with (
                self.subTest(expected=expected),
                patch.object(spec, "human_stop", return_value={}),
            ):
                outcome = spec.validate(
                    {"run": target, "plan": PlanState(slices=slices)}, run
                )
                self.assertNotIn("halt", outcome)
                rejection = outcome["plan"].spec_rejection
                self.assertIsNotNone(rejection)
                for detail in expected:
                    self.assertIn(detail, rejection["detail"])


class SpecReadyTest(test_runner.WakeTest):
    def test_ready_after_a_repeated_checker_rejection_returns_to_draft(self):
        from dataclasses import replace

        from foreman.config import load_config
        from foreman.contract import CONTRACT_PATH
        from foreman.delivery import LiveRun
        from foreman.runner import run_live_delivery
        from test_runner import EMPTY_SLICE, FakeWorkspace, slice_body

        self.github.body = "Save with a unique ID.\n\n" + slice_body(
            {**EMPTY_SLICE, "files": [CONTRACT_PATH]}
        )
        workspace = FakeWorkspace(self.cwd)
        config = replace(
            load_config(),
            max_review_rounds=1,
            pstack=self.pin,
            matt_skills=self.pin.model_copy(update={"directory": "skills"}),
        )
        script = ScriptHandler()
        drafts = iter(
            (
                "Save with a unique ID.",
                "Save with a unique ID.",
                "Save with a revised ID rule.",
            )
        )
        calls = []

        def handler(node, model, state, instruction):
            calls.append(node)
            if node == "spec":
                return Outcome(
                    "ran",
                    {
                        "spec": next(drafts),
                        "slices": [{**WORKER_SLICE, "title": "Save"}],
                        "spec_gate": "ready",
                        "questions": [],
                        "assumptions": [],
                    },
                    usage=SCRIPTED_USAGE,
                )
            if node == "spec_check" and scripted_weights(instruction) is None:
                return Outcome(
                    "ran",
                    {"findings": [FINDING], "human_question": None},
                    usage=SCRIPTED_USAGE,
                    session_id=SCRIPTED_SESSION_ID,
                    totals=SCRIPTED_TOTALS,
                )
            return script(node, model, state, instruction)

        def start():
            return run_live_delivery(
                repo="Example/Engine",
                issue=8,
                checkpoint=self.checkpoint,
                run=LiveRun(self.github, workspace),
                dispatcher=handler,
            )

        with patch("foreman.runner.load_config", return_value=config):
            self.assertEqual(start()["stop"], "spec_cap")
            self.github.ready_again(8)
            checked = start()
            self.assertEqual(
                (checked["stop"], checked["steps"][-1]), ("spec_cap", "spec.check")
            )

            self.github.ready_again(8)
            before_repeat = len(calls)
            repeated = start()
            self.assertEqual(
                (repeated["stop"], repeated["steps"][-1]),
                ("invalid_output", "spec.validate"),
            )
            self.assertIn("Revision repeats a rejected plan.", repeated["halt_detail"])
            self.assertEqual(
                repeated["plan"].rejected_revisions, checked["plan"].rejected_revisions
            )
            self.assertEqual(calls[before_repeat:], ["spec"])

            self.github.ready_again(8)
            before_resume = len(calls)
            resumed = start()
        self.assertEqual(
            (resumed["stop"], resumed["steps"][-1]), ("spec_cap", "spec.check")
        )
        self.assertEqual(calls[before_resume:], ["spec", "spec_check", "spec_check"])
        self.assertEqual(
            resumed["plan"].rejected_revisions[:-1], checked["plan"].rejected_revisions
        )
        self.assertEqual(
            resumed["plan"].spec_failures, checked["plan"].spec_failures + 1
        )

    def test_sc12_ready_at_a_supplied_slice_cap_drafts_with_a_fresh_allowance(self):
        from dataclasses import replace

        from foreman.config import load_config
        from foreman.contract import CONTRACT_PATH
        from foreman.delivery import LiveRun
        from foreman.runner import run_live_delivery
        from test_runner import EMPTY_SLICE, FakeWorkspace, slice_body

        protected = {**EMPTY_SLICE, "files": [CONTRACT_PATH]}
        self.github.body = "Save with a unique ID.\n\n" + slice_body(protected)
        workspace = FakeWorkspace(self.cwd)
        config = replace(
            load_config(),
            pstack=self.pin,
            matt_skills=self.pin.model_copy(update={"directory": "skills"}),
        )
        script = ScriptHandler()
        calls = []
        good = {**WORKER_SLICE, "title": "Save"}
        wrapped = {**good, "builds": ["unexpected"]}
        drafts = iter(
            (
                {"spec": "Save with a unique ID.", "slices": [good]},
                {"spec": "Bad schema", "slices": [wrapped]},
                {"spec": "Bad path", "slices": [{**good, "files": [CONTRACT_PATH]}]},
                {"spec": "Bad schema", "slices": [wrapped]},
            )
        )

        def handler(node, model, state, instruction):
            calls.append(node)
            if node == "spec":
                reply = {
                    **next(drafts),
                    "spec_gate": "ready",
                    "questions": [],
                    "assumptions": [],
                }
                return Outcome("ran", reply, usage=SCRIPTED_USAGE)
            if node == "spec_check":
                if (weights := scripted_weights(instruction)) is not None:
                    return Outcome("ran", weights, usage=SCRIPTED_USAGE)
                return Outcome(
                    "ran",
                    {"findings": [FINDING], "human_question": None},
                    usage=SCRIPTED_USAGE,
                    session_id=SCRIPTED_SESSION_ID,
                    totals=SCRIPTED_TOTALS,
                )
            return script(node, model, state, instruction)

        def start(limit):
            with patch(
                "foreman.runner.load_config",
                return_value=replace(config, max_review_rounds=limit),
            ):
                return run_live_delivery(
                    repo="Example/Engine",
                    issue=8,
                    checkpoint=self.checkpoint,
                    run=LiveRun(self.github, workspace),
                    dispatcher=handler,
                )

        supplied = start(1)
        self.assertEqual(
            (supplied["stop"], supplied["steps"][-1]), ("spec_cap", "spec.validate")
        )
        self.assertIn(
            "start again at `spec.draft`", self.github.status["Example/Engine", 8]
        )
        self.github.ready_again(8)
        revised = start(3)
        self.assertEqual(revised["stop"], "spec_cap", revised.get("halt_detail"))
        self.assertEqual(revised["plan"].spec_failures, 4)
        self.assertEqual(revised["start"].spec_rejections_at_start, 1)
        self.assertEqual(
            revised["plan"].rejected_revisions[:1], supplied["plan"].rejected_revisions
        )
        self.assertEqual(
            revised["attempts"][: len(supplied["attempts"])], supplied["attempts"]
        )
        self.assertEqual(revised["run"], supplied["run"])
        self.assertEqual(
            calls, ["triage", "spec", "spec_check", "spec_check", "spec", "spec"]
        )
        self.assertFalse(self.github.created)

        self.github.settings["FOREMAN_MAX_TOKENS"] = "1"
        self.github.ready_again(8)
        exhausted = start(3)
        self.assertEqual(
            (exhausted["stop"], exhausted["start"].budget_attempt_offset),
            ("budget_exceeded", 0),
        )
        self.assertEqual(exhausted["attempts"], revised["attempts"])

        del self.github.settings["FOREMAN_MAX_TOKENS"]
        self.github.ready_again(8)
        repeated = start(3)
        self.assertEqual(
            (repeated["stop"], repeated["steps"][-1]), ("invalid_output", "spec.draft")
        )
        self.assertIn("Revision repeats a rejected plan.", repeated["halt_detail"])
        self.assertEqual(
            repeated["plan"].rejected_revisions, revised["plan"].rejected_revisions
        )
        self.assertEqual(calls[-2:], ["spec", "spec"])
        self.assertFalse(self.github.created)
