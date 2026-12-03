"""Test review rounds."""

import json
import os
import shlex
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from foreman.adapters import Outcome
from foreman.adapters.claude import EXEC_TOOL
from foreman.config import ModelSpec
from foreman.delivery import LiveRun, compile_delivery, read_delivery_state, stage_text
from foreman.dry_run import (
    CLEAR,
    SCRIPTED_SESSION_ID,
    SCRIPTED_TOTALS,
    SCRIPTED_USAGE,
    ScriptHandler,
    scripted_weights,
)
from foreman.github import LiveForge, PublishedPullRequest, ReviewMoved
from foreman.pr_explanation import END, START
from foreman.review_context import ReviewContext, ReviewSide
from foreman.review_round import PASS_LABELS, history
from foreman.runner import snapshot_result
from foreman.smoke import smoke_verdict
from foreman.stage_output import DispatchPlan, Finding, GateReply
from foreman.stages import STAGES
from foreman.state import (
    SCHEMA_VERSION,
    ChecksState,
    PlanState,
    ReviewState,
    RunState,
    StartSettings,
    VerifyState,
    checkpoint_serializer,
)
from foreman.worker import (
    CliWorker,
    assignment,
    project_worker_state,
    run_worker_command,
)
from foreman.workspace import (
    LiveWorkspace,
    RelatedCheckout,
    ReviewScope,
    WorkState,
    WorktreeState,
)
from publication_fixture import BRANCH
from skill_fixture import skill_fixture
from test_adapters import codex_events, codex_process, fixture_process, worker_process
from test_runner import (
    APPROVE,
    BASE,
    EMPTY_SLICE,
    FINDING,
    HEAD,
    FakeGitHub,
    FakeWorkspace,
    WakeTest,
)
from tests import unittest


@contextmanager
def review_trees(*, fix_items=False):
    with TemporaryDirectory() as directory:
        root = Path(directory) / "checkout"
        root.mkdir()

        def git(*args):
            return subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    *args,
                ],
                cwd=root,
                text=True,
                stderr=subprocess.PIPE,
            ).strip()

        git("init", "-b", "main")
        (root / "items.txt").write_text("one\ntwo\n")
        (root / "shared.txt").write_text("base only line\n")
        (root / "deleted.txt").write_text("deleted from base\n")
        (root / "old.txt").write_text("rename source\n")
        git("add", ".")
        git("commit", "-m", "Base")
        base = git("rev-parse", "HEAD")
        git("switch", "-c", "review")
        (root / "docs").mkdir()
        for name in ("issue-36-verification.md", "plus-sign-validation.txt"):
            (root / "docs" / name).write_text("historical evidence\n" * 14)
        (root / "items.txt").write_text("one\none\n")
        (root / "shared.txt").write_text("previous\nextra line\n")
        (root / "deleted.txt").unlink()
        git("mv", "old.txt", "new.txt")
        git("add", ".")
        git("commit", "-m", "First reviewed head")
        previous = git("rev-parse", "HEAD")
        for path in (root / "docs").iterdir():
            path.unlink()
        if fix_items:
            (root / "items.txt").write_text("one\nthree\n")
        (root / "shared.txt").write_text("head line\n")
        git("add", ".")
        git("commit", "-m", "Repair reviewed changes")
        head = git("rev-parse", "HEAD")
        git("switch", "main")
        (root / "main.txt").write_text("base tip advance\n")
        git("add", ".")
        git("commit", "-m", "Advance base tip")
        tip = git("rev-parse", "HEAD")
        git("switch", "review")
        git("remote", "add", "origin", str(root))
        yield (
            LiveWorkspace(root, scratch=root.parent / "scratch"),
            tip,
            base,
            previous,
            head,
        )


class MergeReadbackForge(FakeGitHub, LiveForge):
    arm_auto_merge = LiveForge.arm_auto_merge

    def _graphql(self, repo, model, query, variables, *projection, write=False):
        head = self.target.headRefOid
        if write and "enablePullRequestAutoMerge" in query:
            if variables != {"id": f"PR_{self.target.number}", "head": head}:
                raise AssertionError("Merge request did not bind the published PR head")
            self.merge_calls.append(
                (
                    repo,
                    int(self.target.headRefName.split("-")[0]),
                    self.target.headRefName,
                    head,
                )
            )
            return model.model_validate({"data": {}})
        if variables.get("number") == self.target.number:
            return model.model_validate(
                {
                    "id": f"PR_{self.target.number}",
                    "number": self.target.number,
                    "headRefOid": head,
                    "baseRefOid": self.base,
                    "baseRefName": self.target.baseRefName,
                    "isDraft": False,
                    "state": "MERGED" if self.merge_calls else "OPEN",
                    "autoMergeRequest": None,
                    "mergeQueueEntry": None,
                }
            )
        raise AssertionError(f"Unexpected GitHub operation: {query}")

    def review_target(self, *args):
        self.target = super().review_target(*args)
        return self.target


def rendered_patch(workspace, state):
    scope = state["dispatch_plan"]["scope"]["command"]
    (diff,) = (line for line in scope.splitlines() if line.startswith("cat "))
    return subprocess.check_output(["sh", "-c", diff], cwd=workspace.root, text=True)


# The run's attempt container, as Workspace.container_route gives it.
def CONTAINER(base):
    return ("container-1", 1800)


SEARCH = "git --no-replace-objects grep -n FOREMAN_REMOVED_PATH {head} -- items.txt"


class ReviewRoundsTest(unittest.TestCase):
    def test_each_review_prompt_keeps_its_drawn_evidence(self):
        ruling = {"id": "spec:1", "text": "Keep the old client compatible."}
        assumption = {
            "fact": "The engine sorts the rows.",
            "citation": {"repository": "a/engine", "path": "rows.py"},
        }
        related = RelatedCheckout(
            repository="a/engine", commit="d" * 40, checkout="/pinned/engine"
        )
        removed = json.dumps(["", ["JUnit"], "Legacy", "test_removed"])
        changed_test = json.dumps(
            ["tests/test_changed.py", ["JUnit"], "", "test_changed"]
        )
        changed = {
            **EMPTY_SLICE,
            "files": ["items.txt"],
            "removed_tests": [
                {"test": removed, "reason": "Moved to the supported interface."}
            ],
        }
        prior = Finding.model_validate({**FINDING, "review_pass": "a"}).model_dump(
            mode="json"
        )
        proof = {
            "criterion": "The old client still works.",
            "result": "passed",
            "observation": "The old client listed two items.",
            "evidence": "/captures/items.json",
        }
        report = VerifyState(
            tested_head=HEAD,
            criteria=[proof],
            outcome="posted",
            evidence_url="https://github.com/a/items/pull/12#issuecomment-100",
        )
        branch = "8-items"
        request = "Keep the item order."
        pull = PublishedPullRequest(
            number=12,
            state="OPEN",
            headRefOid=HEAD,
            baseRefOid=BASE,
            headRefName=branch,
            baseRefName="main",
            autoMergeRequest=None,
            body=f"{START}\nBody evidence.\n{END}",
        )
        workspace = Mock(demonstrations=Path("/scratch/demonstrations"))
        workspace.inspect.return_value = WorktreeState(HEAD, True, branch)
        workspace.review_scope.return_value = ReviewScope(
            "cat /scratch/review.patch", None
        )
        workspace.review_context.return_value = ReviewContext(
            ReviewSide(
                BASE, frozenset(), {}, frozenset({"items.txt", "tests/test_changed.py"})
            ),
            ReviewSide(HEAD, frozenset(), {}, frozenset({"items.txt"})),
        )
        forge = Mock()
        forge.review_target.return_value = pull
        forge.parent_issue.return_value = None
        claimed = {"line": "items.txt:1", "id": "mut-1", "result": "survived"}
        unrelated = {"line": "items.txt:2", "id": "mut-2", "result": "killed"}
        passed = {"passed": 1, "failed": 0, "skipped": 0}
        check = ChecksState(
            check="make check",
            verified_head=HEAD,
            equivalent_mutations={"mut-1": "Identical at the boundary."},
            mutations=[unrelated, claimed],
            base_tests={
                removed: passed,
                changed_test: passed,
                "unrelated-baseline-id": passed,
            },
        )
        for completed, current in (([], "a"), (["a"], "b"), (["a", "b"], "c")):
            with self.subTest(review_pass=current):
                rounds = (
                    [
                        {
                            "reviewed_head": HEAD,
                            "base": BASE,
                            "passes": completed,
                            "findings": [prior],
                        }
                    ]
                    if completed
                    else []
                )
                state = {
                    "run": RunState(
                        repo="a/items", issue=8, request=request, base_sha=BASE
                    ),
                    "related": [related],
                    "work": WorkState(branch=branch, published_head=HEAD),
                    "checks": check,
                    "verify": report,
                    "plan": PlanState(
                        slice=changed,
                        assumptions=[assumption],
                        spec="Obsolete draft rationale.",
                        rejected_revisions=["old candidate digest"],
                    ),
                    "review": ReviewState(
                        review_findings=rounds,
                        findings=[prior],
                        settled_rulings=[ruling],
                    ),
                }
                stage = STAGES["review"]
                prepared = stage.prepare(state, workspace, forge)
                state["dispatch_plan"] = DispatchPlan(
                    models=[],
                    methods=[],
                    instruction="",
                    scope=prepared.scope.record(),
                    target=prepared.target,
                ).record()
                projected = project_worker_state("review", state, workspace)
                prompt = assignment(
                    "review",
                    projected,
                    stage_text("review") + prepared.instruction,
                    None,
                )
                delivered = json.loads(prompt.split("Delivery state:\n")[1])
                for fact in (
                    request,
                    PASS_LABELS[current],
                    "Pull request: a/items#12",
                    f"Diff base: {BASE}",
                    f"Head: {HEAD}",
                    "Granted diff command:\ncat /scratch/review.patch",
                    f"{related.repository} at {related.commit}: {related.checkout}",
                    "Demonstration directory:",
                    ruling["id"],
                    ruling["text"],
                ):
                    self.assertIn(fact, prompt)
                self.assertEqual(delivered["checks"]["check"], "make check")
                self.assertEqual(delivered["checks"]["verified_head"], HEAD)
                self.assertEqual(
                    delivered["checks"]["base_tests"],
                    {removed: passed, changed_test: passed},
                )
                self.assertEqual(
                    delivered["checks"]["base_test_totals"],
                    {"passed": 3, "failed": 0, "skipped": 0},
                )
                self.assertNotIn("review_test_selection", delivered)
                self.assertEqual(delivered["verify"]["tested_head"], HEAD)
                self.assertEqual(delivered["verify"]["criteria"], [proof])
                self.assertEqual(
                    delivered["verify"]["evidence_url"], report.evidence_url
                )
                self.assertNotIn("Use the approved drawing and checked trace", prompt)
                if current == "a":
                    self.assertNotIn("plan", delivered)
                    self.assertIn("Read all four required sections", prompt)
                    self.assertIn(
                        "The check section must give both a visible success example and a visible failure "
                        "example, each with evidence.",
                        " ".join(prompt.split()),
                    )
                    self.assertIn("Body evidence.", prompt)
                    continue
                self.assertEqual(
                    delivered["plan"],
                    {
                        "slice": state["plan"].slice,
                        "assumptions": [assumption],
                        "batch_issues": [],
                    },
                )
                self.assertEqual(
                    delivered["checks"]["equivalent_mutations"],
                    check.equivalent_mutations,
                )
                self.assertEqual(delivered["checks"]["mutations"], [claimed])
                self.assertEqual(
                    delivered["review"],
                    {
                        "review_findings": [
                            {
                                key: value
                                for key, value in rounds[0].items()
                                if key != "passes"
                            }
                        ]
                    },
                )
                self.assertEqual(prompt.count(ruling["text"]), 1)
                for old in (
                    "Read all four required sections",
                    "Body evidence.",
                    "Obsolete draft rationale.",
                    "old candidate digest",
                    "unrelated-baseline-id",
                ):
                    self.assertNotIn(old, prompt)
                self.assertEqual(state["review"].findings, [prior])

    def run_rounds(
        self,
        reviews,
        *,
        initial=None,
        crash=False,
        post_crash=False,
        review_crash=False,
        review_quota=False,
        rerun=False,
        answer=None,
        trees=None,
        repo="Example/Repo",
        mutate=None,
        later=None,
        weigh=scripted_weights,
        reviewed=None,
        restore_checkout=False,
    ):
        self.prompts = []
        self.forge = (
            MergeReadbackForge()
            if repo.startswith("bookout-labs/foreman-smoke")
            else FakeGitHub()
        )
        original_post = self.forge.post_review
        receipts = {}

        def post(*args, marker):
            if marker in receipts:
                return receipts[marker]
            receipts[marker] = original_post(*args, marker=marker)
            if post_crash:
                raise RuntimeError("process lost")
            return receipts[marker]

        self.forge.post_review = post
        with TemporaryDirectory() as directory, skill_fixture() as (settings, scratch):
            if review_quota:
                builder = settings.nodes["implement"]
                settings.nodes["implement"] = replace(
                    builder,
                    models=tuple(m for m in builder.models if m.family == "grok"),
                )

            class Workspace(FakeWorkspace):
                def review_scope(self, base, head):
                    return (
                        trees[0].review_scope(base, head)
                        if trees
                        else super().review_scope(base, head)
                    )

                def commit(self, message):
                    super().commit(message)
                    if trees:
                        self.current = type(self.current)(
                            trees[3] if implementations == 1 else trees[4],
                            True,
                            self.current.branch,
                        )

                def refresh(self, branch, head):
                    if not trees:
                        return super().refresh(branch, head)
                    assert (branch, head) == (self.current.branch, trees[4])
                    self.current = type(self.current)(head, True, branch)

                def review_context(self, base, head):
                    if trees:
                        return trees[0].review_context(base, head)
                    return super().review_context(base, head)

            if trees:
                self.forge.base = trees[1]
            replies = iter(reviews)
            crashed = False
            quota_returned = False
            workspace = Workspace(Path(directory))
            workspace.remote = self.forge.branches
            implementations = 0

            def dispatch(node, model, state, instruction):
                nonlocal crashed, implementations, quota_returned
                self.prompts.append((node, state, instruction))
                if node == "review":
                    if (weights := weigh(instruction)) is not None:
                        return Outcome("ran", weights, usage=SCRIPTED_USAGE)
                    if review_crash and not crashed:
                        crashed = True
                        raise RuntimeError("process lost")
                    if review_quota and not quota_returned:
                        quota_returned = True
                        return Outcome("quota", usage=SCRIPTED_USAGE)
                    # Each scripted reply is pass (a)'s. Passes (b) and (c) find nothing unless later answers for them.
                    raw = (
                        next(replies)
                        if PASS_LABELS["a"] in instruction
                        else later or APPROVE
                    )
                    if callable(raw):
                        raw = raw(state, instruction)
                    if reviewed is not None:
                        reviewed(workspace, instruction)
                    if mutate is not None and PASS_LABELS["c"] in instruction:
                        # The change lands once the round's last pass has answered.
                        mutate(self.forge)
                    return (
                        raw
                        if isinstance(raw, Outcome)
                        else Outcome(
                            "ran",
                            raw,
                            usage=SCRIPTED_USAGE,
                            session_id=SCRIPTED_SESSION_ID,
                            totals=SCRIPTED_TOTALS,
                        )
                    )
                if crash and state["review"].review_findings and not crashed:
                    crashed = True
                    raise RuntimeError("process lost")
                if node == "triage":
                    return Outcome(
                        "ran",
                        {
                            "triage": "plan",
                            "work_kind": "feature",
                            "human_question": None,
                        },
                        usage=SCRIPTED_USAGE,
                    )
                if node == "spec_check":
                    return Outcome("ran", CLEAR.model_dump(), usage=SCRIPTED_USAGE)
                if node == "verify":
                    return ScriptHandler()(node, model, state, instruction)
                implementations += 1
                workspace.current = type(workspace.current)(
                    workspace.current.head, False, workspace.current.branch
                )
                return Outcome(
                    "ran",
                    {
                        "implementation": "Fixed.",
                        "no_change": None,
                        "human_question": None,
                        "equivalent_mutations": [],
                    },
                    usage=SCRIPTED_USAGE,
                )

            with SqliteSaver.from_conn_string(
                str(Path(directory) / "checkpoint")
            ) as saver:
                saver.serde = checkpoint_serializer()
                graph = compile_delivery(
                    dispatch,
                    settings,
                    scratch=scratch,
                    run=LiveRun(
                        self.forge,
                        workspace,
                        start=StartSettings(
                            human_login="fixture-owner",
                            max_tokens=20_000_000,
                            max_budget_usd="3",
                        ),
                    ),
                    checkpointer=saver,
                )
                config = {"configurable": {"thread_id": "example/repo#8"}}
                state = {
                    "review": ReviewState(),
                    "schema_version": SCHEMA_VERSION,
                    "run": RunState(
                        repo=repo,
                        issue=8,
                        base_branch="main",
                        base_sha=workspace.current.head,
                    ),
                    "start": StartSettings(
                        human_login="fixture-owner",
                        max_tokens=20_000_000,
                        max_budget_usd="3",
                    ),
                    "plan": PlanState(issue_kind="slice", slice=EMPTY_SLICE),
                    "checks": ChecksState(check="exit 0"),
                    "pstack_pin": settings.pstack.model_dump(),
                    "matt_skills_pin": settings.matt_skills.model_dump(),
                    **(initial or {}),
                }
                if crash or post_crash or review_crash:
                    with self.assertRaisesRegex(RuntimeError, "process lost"):
                        graph.invoke(state, config)
                    self.interrupted = read_delivery_state(
                        {"stop": "interrupted", **graph.get_state(config).values}
                    )
                    self.interrupted_next = graph.get_state(config).next
                    if review_crash:
                        self.assertEqual(self.forge.reviews, [])
                    (scratch / "resume").mkdir()
                    graph = compile_delivery(
                        dispatch,
                        settings,
                        scratch=scratch / "resume",
                        run=LiveRun(
                            self.forge,
                            workspace,
                            start=StartSettings(
                                human_login="fixture-owner",
                                max_tokens=20_000_000,
                                max_budget_usd="3",
                            ),
                        ),
                        checkpointer=saver,
                    )
                    result = graph.invoke(None, config)
                else:
                    result = graph.invoke(state, config)
                if answer is not None:
                    asked = graph.get_state(config).interrupts[0].id
                    result = graph.invoke(
                        Command(resume=GateReply(interrupt=asked, answer=answer)),
                        config,
                    )
                if restore_checkout:
                    self.assertEqual(result["halt"], "dirty_worktree")
                    workspace.current = replace(
                        workspace.current, clean=True, changed_paths=()
                    )
                if rerun:
                    from unittest.mock import patch

                    from foreman.runner import run_live_delivery

                    with patch("foreman.runner.load_config", return_value=settings):
                        result = run_live_delivery(
                            repo=repo,
                            issue=8,
                            checkpoint=Path(directory) / "checkpoint",
                            run=LiveRun(self.forge, workspace),
                            dispatcher=dispatch,
                        )
                if (paused := graph.get_state(config, subgraphs=True)).interrupts:
                    return snapshot_result(paused)
                return read_delivery_state({"stop": "needs_human", **result})

    def test_claude_grants_each_rendered_review_command(self):
        with review_trees() as trees:
            workspace, tip, _, previous, head = trees
            result = self.run_rounds(
                [
                    {**APPROVE, "findings": [FINDING]},
                    APPROVE,
                ],
                trees=trees,
            )
            self.assertEqual(result["merge"].status, "merged")
            reviews = [
                p
                for p in self.prompts
                if p[0] == "review"
                and any(question in p[2] for question in PASS_LABELS.values())
            ]
            # Three fresh sessions per round, one per fixed question (RV10).
            self.assertEqual(
                [
                    next(
                        name
                        for name, question in PASS_LABELS.items()
                        if question in p[2]
                    )
                    for p in reviews
                ],
                [*"abcabc"],
            )
            git_free_bin = Path(self.enterContext(TemporaryDirectory()))
            (git_free_bin / "cat").symlink_to(shutil.which("cat"))
            for index, (node, state, instruction) in enumerate(reviews):
                scope = state["dispatch_plan"]["scope"]["command"]
                self.assertIn(scope, instruction)
                # One diff command and no per-file read list (RV10, item 16).
                commands = [
                    line for line in scope.splitlines() if line.startswith("cat ")
                ]
                self.assertEqual(len(commands), 1)
                (diff,) = commands
                current = head if index >= 3 else previous
                self.assertTrue(diff.endswith(f"review-{tip}-{current}.patch"))
                outside = (
                    "git status",
                    "git diff --output=escape",
                    "exit 0",
                    "head",
                    "history",
                    "base",
                )
                patch_bytes = subprocess.check_output(
                    ["/bin/sh", "-c", diff],
                    cwd=workspace.root,
                    env={"PATH": str(git_free_bin)},
                )
                self.assertEqual(
                    patch_bytes, os.fsencode(workspace.review_diff(tip, current).patch)
                )

                def runner(args, cwd, env, *, diff=diff, outside=outside, state=state):
                    permissions = json.loads(
                        Path(args[args.index("--settings") + 1]).read_text()
                    )["permissions"]
                    self.assertEqual(permissions["allow"], [EXEC_TOOL])
                    # The exec tool runs the diff and the contract's check in the container, and nothing else.
                    server = json.loads(
                        Path(args[args.index("--mcp-config") + 1]).read_text()
                    )["mcpServers"]["foreman"]
                    self.assertEqual(
                        server["args"][5:],
                        [diff, *(check for check in (state["checks"].check,) if check)],
                    )
                    self.assertEqual(
                        args[args.index("--permission-mode") + 1], "dontAsk"
                    )
                    self.assertEqual(
                        args[args.index("--output-format") :][:2],
                        ["--output-format", "json"],
                    )
                    envelope = json.loads(fixture_process(args, "success", 0).stdout)
                    envelope["permission_denials"] = [
                        {"tool_name": "Bash", "tool_input": {"command": c}}
                        for c in outside
                    ]
                    return subprocess.CompletedProcess(
                        args, 0, json.dumps(envelope), ""
                    )

                with self.subTest(round=index + 1):
                    # The answer counts without proof of reading, and denials of other commands don't void it.
                    outcome = CliWorker(
                        workspace.root,
                        runner,
                        scratch_root=Path(self.enterContext(TemporaryDirectory())),
                        containers=CONTAINER,
                    )(node, ModelSpec.parse("claude-opus-5-5-high"), state, instruction)
                    self.assertEqual(outcome.kind, "ran", outcome.detail)

    def test_review_runs_in_the_run_s_container_and_one_that_cannot_build_stops_with_env_unavailable(
        self,
    ):
        from unittest.mock import MagicMock

        from foreman.container import ContainerUnavailable
        from foreman.steps import review
        from foreman.workspace import WorktreeInspectionFailed, WorktreeState

        state = {
            "run": RunState(repo="a/b", issue=8, base_sha=BASE),
            "review": ReviewState(review_run_id="run-1"),
            "checks": ChecksState(check="true", verified_head=HEAD),
            "steps": [],
        }
        for failure, halt in (
            (
                ContainerUnavailable("Setup command 'npm ci' exited with 1."),
                "env_unavailable",
            ),
            (
                WorktreeInspectionFailed("The pinned base tracks no contract."),
                "git_failed",
            ),
        ):
            with self.subTest(halt=halt):
                run = MagicMock()
                run.workspace.inspect.return_value = WorktreeState(HEAD, True, BRANCH)
                run.workspace.prepare_container.side_effect = failure
                with patch.object(review, "DISPATCH") as dispatch:
                    update = review.inspect(state, run)
                self.assertEqual(update["halt"], halt)
                run.workspace.prepare_container.assert_called_once_with(
                    base=BASE, log=run.check_log
                )
                dispatch.invoke.assert_not_called()
                run.consult.assert_not_called()

    def test_worker_refuses_scratch_root_inside_checkout(self):
        with TemporaryDirectory() as directory:
            checkout = Path(directory) / "checkout"
            nested = checkout / "scratch"
            nested.mkdir(parents=True)
            beside = Path(directory) / "state"
            beside.mkdir()

            def refuse(*_):
                return self.fail("a refused worker must start no process")

            for scratch_root in (checkout, nested):
                with (
                    self.subTest(scratch_root=scratch_root),
                    self.assertRaises(ValueError) as refused,
                ):
                    CliWorker(checkout, refuse, scratch_root=scratch_root)
                self.assertIn(
                    f"scratch root {scratch_root.resolve()} ", str(refused.exception)
                )
                self.assertIn(
                    f"the checkout {checkout.resolve()} ", str(refused.exception)
                )
            with self.assertRaises(TypeError):
                CliWorker(checkout, refuse)
            state = {
                "dispatch_plan": {
                    "models": [],
                    "instruction": "",
                    "methods": [],
                    "target": None,
                    "scope": {"command": "git diff a...b --", "inline": []},
                }
            }

            def runner(args, cwd, env):
                self.assertTrue(
                    Path(env["TMPDIR"]).resolve().is_relative_to(beside.resolve())
                )
                return fixture_process(args, "success", 0)

            outcome = CliWorker(
                checkout, runner, scratch_root=beside, containers=CONTAINER
            )("review", ModelSpec.parse("claude-opus-5-5-high"), state, "Review.")
            self.assertEqual(outcome.kind, "ran", outcome.detail)
            self.assertEqual(list(checkout.iterdir()), [nested])
            self.assertEqual(list(nested.iterdir()), [])

    def test_review_payload_stays_off_exec_argv(self):
        with (
            review_trees() as (workspace, tip, _, previous, head),
            TemporaryDirectory() as scratch,
        ):
            scopes = [workspace.review_scope(tip, previous)]
            for index in range(2000):
                (workspace.root / f"blob-{index}.txt").write_text(str(index))
            subprocess.run(["git", "add", "."], cwd=workspace.root, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit",
                    "-qm",
                    "2000 blobs",
                ],
                cwd=workspace.root,
                check=True,
            )
            head = subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=workspace.root, text=True
            ).strip()
            scopes.append(workspace.review_scope(tip, head))
            for scope in scopes:
                instruction = "Review with standalone commands.\n" + scope.command
                plan = {
                    "models": [],
                    "instruction": instruction,
                    "methods": [],
                    "read_roots": [],
                    "target": None,
                    "scope": {"command": scope.command, "inline": []},
                }

                def runner(args, cwd, env, *, instruction=instruction):
                    settings = Path(args[args.index("--settings") + 1])
                    self.assertTrue(
                        settings.resolve().is_relative_to(Path(scratch).resolve())
                    )
                    self.assertFalse(
                        Path(env["TMPDIR"])
                        .resolve()
                        .is_relative_to(workspace.root.resolve())
                    )
                    with worker_process(fixture_process(args, "success", 0)) as execute:
                        result = run_worker_command(args, cwd, env)
                    prompt = execute.prompt
                    self.assertEqual(prompt.count(instruction), 1)
                    self.assertNotIn(
                        "dispatch_plan",
                        json.loads(prompt.split("Delivery state:\n")[1]),
                    )
                    self.assertLess(
                        sum(len(arg.encode()) + 1 for arg in execute.call_args.args[0]),
                        32768,
                    )
                    return result

                CliWorker(
                    workspace.root,
                    runner,
                    scratch_root=Path(scratch),
                    containers=CONTAINER,
                )(
                    "review",
                    ModelSpec.parse("claude-opus-5-5-high"),
                    {"dispatch_plan": plan},
                    instruction,
                )

    def test_review_dispatch_crash_resumes_with_one_accepted_round(self):
        result = self.run_rounds([APPROVE], review_crash=True)
        self.assertEqual(self.interrupted_next, ("review",))
        self.assertEqual(len(self.interrupted["review"].review_findings), 0)
        self.assertEqual(result["merge"].status, "merged")
        self.assertEqual(len(result["review"].review_findings), 1)
        self.assertEqual(len(self.forge.reviews), 1)
        self.assertEqual([p[0] for p in self.prompts].count("review"), 4)

    def test_review_quota_failover_accepts_one_round(self):
        result = self.run_rounds([APPROVE], review_quota=True)
        self.assertEqual(result["merge"].status, "merged")
        self.assertEqual(len(result["review"].review_findings), 1)
        attempts = [a for a in result["attempts"] if a["stage"] == "review"]
        self.assertEqual(
            [a["outcome"] for a in attempts], ["quota", "ran", "ran", "ran"]
        )
        self.assertNotEqual(attempts[0]["model"], attempts[1]["model"])
        self.assertEqual(len(self.forge.reviews), 1)

    def test_post_crash_reuses_accepted_round(self):
        result = self.run_rounds([APPROVE], post_crash=True)
        self.assertEqual(len(result["review"].review_findings), 1)
        self.assertEqual(len(self.forge.reviews), 1)
        self.assertEqual(result["review"].review_receipt["id"], 1)
        self.assertEqual([p[0] for p in self.prompts].count("review"), 3)

    def test_same_session_reweighs_a_rare_cheap_finding_to_a_note(self):
        path = "A provider interruption leaves an optional record incomplete."
        weight = {
            "path": path,
            "likelihood": "only after a named unusual event",
            "cost": "wasted spend",
        }

        def weigh(prompt):
            return (
                {"weights": [weight]} if scripted_weights(prompt) is not None else None
            )

        result = self.run_rounds([{**APPROVE, "findings": [FINDING]}], weigh=weigh)
        initial, weighed, *remaining = [
            prompt for prompt in self.prompts if prompt[0] == "review"
        ]
        self.assertIsNone(initial[1]["dispatch_plan"].get("resume"))
        self.assertEqual(
            weighed[1]["dispatch_plan"]["resume"]["id"], SCRIPTED_SESSION_ID
        )
        self.assertIn("wasted spend", weighed[2])
        self.assertEqual(len(remaining), 2)
        self.assertEqual(result["steps"].count("implement.edit"), 1)
        self.assertIn(path, self.forge.reviews[0][4][0]["body"])
        self.assertEqual(result["merge"].status, "merged")

    def test_foreman_smoke_optional_record_needs_no_repair(self):
        note = {
            **FINDING,
            "kind": "other",
            "weight": {
                "path": "A provider interruption exposes the optional record.",
                "likelihood": "only after a named unusual event",
                "cost": "misleading text",
            },
            "summary": "An optional diagnostics record would help future readers.",
        }
        result = self.run_rounds(
            [{**APPROVE, "findings": [note]}], repo="bookout-labs/foreman-smoke"
        )
        head = result["checks"].verified_head
        self.assertEqual(result["steps"].count("implement.edit"), 1)
        self.assertEqual(result["review"].review_receipt["commit_id"], head)
        self.assertEqual(
            self.forge.merge_calls, [("bookout-labs/foreman-smoke", 8, BRANCH, head)]
        )
        self.assertIn(note["summary"], self.forge.reviews[0][4][0]["body"])
        self.assertEqual(result["merge"].receipt["status"], "MERGED")
        self.assertEqual(result["merge"].receipt["source_head"], head)
        self.assertEqual(smoke_verdict(result).exit_code, 0)

    def test_foreman_smoke_npm_repairs_once_then_reposts_advice(self):
        note = {
            **FINDING,
            "id": "optional-record",
            "kind": "other",
            "weight": {
                "path": "A provider interruption exposes the optional record.",
                "likelihood": "only after a named unusual event",
                "cost": "misleading text",
            },
        }
        with review_trees(fix_items=True) as trees:
            workspace, tip, base, previous, head = trees

            def review(state, instruction):
                findings = [note]
                if "-two\n+one\n" in rendered_patch(workspace, state):
                    findings.append(FINDING)
                return {**APPROVE, "findings": findings}

            with patch.object(workspace, "_git", wraps=workspace._git) as git:
                result = self.run_rounds(
                    [review, review], trees=trees, repo="bookout-labs/foreman-smoke-npm"
                )
            fetches = [
                call.args[-2:] for call in git.call_args_list if call.args[0] == "fetch"
            ]
            self.assertEqual(fetches, [(tip, previous), (tip, head)])
            self.assertEqual(result["steps"].count("implement.edit"), 2)
            self.assertEqual(
                [post[1:3] for post in self.forge.reviews], [(12, previous), (12, head)]
            )
            self.assertEqual(self.forge.merge_calls[-1][-1], head)
            self.assertEqual(result["checks"].verified_head, head)
            self.assertEqual(result["review"].review_receipt["commit_id"], head)
            self.assertEqual(result["merge"].receipt["status"], "MERGED")
            self.assertEqual(result["merge"].receipt["source_head"], head)
            self.assertEqual(smoke_verdict(result).exit_code, 0)
            self.assertEqual(
                [
                    [finding["id"] for finding in report["findings"]]
                    for report in result["review"].review_findings
                ],
                [
                    ["optional-record", "f1", "foreman-outside-plan"],
                    ["optional-record", "foreman-outside-plan"],
                ],
            )
            reviews = (
                p for p in self.prompts if p[0] == "review" and PASS_LABELS["a"] in p[2]
            )
            for (_, state, _), current, line in zip(
                reviews, (previous, head), ("one", "three"), strict=True
            ):
                commands = state["dispatch_plan"]["scope"]["command"].splitlines()
                (diff,) = (
                    command for command in commands if command.startswith("cat ")
                )
                self.assertTrue(diff.endswith(f"review-{tip}-{current}.patch"))
                self.assertIn(f"# base = PR merge-base {base}", commands)
                self.assertIn(f"-two\n+{line}\n", rendered_patch(workspace, state))

    def test_RV7_a_pass_a_finding_whose_demonstration_passes_is_advisory(self):
        # RV7: Foreman runs a blocking pass (a) finding's demonstration at the head. One that passes posts as advisory and
        # routes none; one that fails routes to implement.
        passing = {**FINDING, "demonstration": {"command": "exit 0", "file": None}}
        result = self.run_rounds([{**APPROVE, "findings": [passing]}])
        self.assertEqual(result["merge"].status, "merged")
        self.assertEqual(result["steps"].count("implement.edit"), 1)
        report = history({"rounds": result["review"].review_findings}).rounds[-1]
        self.assertEqual(report.findings[0].demonstration_exit, 0)
        self.assertIn("[Note, pass (a)]", self.forge.reviews[0][4][0]["body"])
        result = self.run_rounds([{**APPROVE, "findings": [FINDING]}, APPROVE])
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        self.assertTrue(
            history({"rounds": result["review"].review_findings}).rounds[0].blockers
        )

    def test_RV7_a_demonstration_file_runs_from_scratch_and_is_never_committed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = FakeWorkspace(root / "checkout")
            workspace.scratch = root / "scratch"
            self.assertEqual(
                workspace.demonstrate(
                    f'test "$(cat {workspace.demonstrations}/tests/demo.sh)" = broken',
                    {"tests/demo.sh": "broken"},
                    base="HEAD",
                    log=None,
                ),
                0,
            )
            self.assertEqual(
                (workspace.demonstrations / "tests/demo.sh").read_text(), "broken"
            )
            self.assertFalse((root / "checkout/tests").exists())
            self.assertEqual(
                subprocess.check_output(
                    ["git", "status", "--porcelain"], cwd=root / "checkout", text=True
                ),
                "",
            )

    def test_glossary_finding_routes_to_repair_with_cited_text(self):
        naming = {
            **FINDING,
            "id": "glossary-naming",
            "kind": "scope",
            "cites": None,
            "demonstration": None,
            "weight": {
                "path": "The changed text names a halt 'terminalizer'.",
                "likelihood": "every run",
                "cost": "wrong merge",
            },
            "evidence": "The reference 'terminalizer' names the checked halt concept.",
        }
        result = self.run_rounds([{**APPROVE, "findings": [naming]}, APPROVE])
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        report = history({"rounds": result["review"].review_findings}).rounds[0]
        (blocker,) = report.blockers
        self.assertEqual(blocker.id, "glossary-naming")
        self.assertIn("[Blocking, pass (a)]", self.forge.reviews[0][4][0]["body"])

    def test_RV8_a_pass_c_finding_blocks_only_with_a_citation(self):
        # RV8: a pass (c) finding that cites the code it duplicates may be P1 and block. Without a citation it is advisory.
        cited = {
            **FINDING,
            "kind": "scope",
            "demonstration": None,
            "cites": {"side": "base", "path": "items.txt", "line": 1},
        }

        def pass_c(finding):
            # The first round's pass (c) returns the finding. Every other pass finds nothing.
            unsent = [finding]

            def reply(state, instruction):
                return {
                    **APPROVE,
                    "findings": [unsent.pop()]
                    if PASS_LABELS["c"] in instruction and unsent
                    else [],
                }

            return reply

        result = self.run_rounds([APPROVE, APPROVE], later=pass_c(cited))
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        report = history({"rounds": result["review"].review_findings}).rounds[0]
        self.assertEqual(
            (bool(report.blockers), report.findings[0].review_pass), (True, "c")
        )
        for citation in (None, {**cited["cites"], "line": None}):
            with self.subTest(citation=citation):
                result = self.run_rounds(
                    [APPROVE], later=pass_c({**cited, "cites": citation})
                )
                self.assertEqual(result["merge"].status, "merged")
                self.assertIn("[Note, pass (c)]", self.forge.reviews[0][4][0]["body"])

    def test_RV11_a_new_test_that_mocks_an_assumed_boundary_blocks_in_pass_b_without_a_demonstration(
        self,
    ):
        # RV11: the plan assumes an engine route, and a new test mocks it. Pass (b) cites the mock's file:line and the
        # assumption, with no demonstration, and the finding routes to implement.
        assumption = {
            "fact": "GET /engine/items returns each item once.",
            "citation": {"repository": "Example/Engine", "path": "routes/items.py"},
        }
        mocked = {
            **FINDING,
            "id": "mocked-route",
            "demonstration": None,
            "cites": {"side": "head", "path": "items.txt", "line": 1},
            "summary": "The new test mocks the engine route the plan assumes.",
            "evidence": f"items.txt:1 replaces the route of the assumption '{assumption['fact']}' with a stub.",
        }
        unsent = [mocked]

        def pass_b(state, instruction):
            return {
                **APPROVE,
                "findings": [unsent.pop()]
                if PASS_LABELS["b"] in instruction and unsent
                else [],
            }

        result = self.run_rounds(
            [APPROVE, APPROVE],
            later=pass_b,
            initial={
                "plan": PlanState(
                    issue_kind="slice", slice=EMPTY_SLICE, assumptions=[assumption]
                )
            },
        )
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        report = history({"rounds": result["review"].review_findings}).rounds[0]
        self.assertEqual(
            (
                bool(report.blockers),
                report.findings[0].review_pass,
                report.findings[0].demonstration_exit,
            ),
            (True, "b", None),
        )
        self.assertIn(
            "[Blocking, pass (b)] The new test mocks",
            self.forge.reviews[0][4][0]["body"],
        )

    def test_RV8_foremans_advisory_names_the_files_outside_the_plan(self):
        result = self.run_rounds(
            [APPROVE],
            initial={
                "plan": PlanState(
                    issue_kind="slice", slice={**EMPTY_SLICE, "files": ["other.txt"]}
                )
            },
        )
        self.assertEqual(result["merge"].status, "merged")
        (finding,) = (
            history({"rounds": result["review"].review_findings}).rounds[-1].findings
        )
        self.assertEqual(
            (finding.id, finding.blocking), ("foreman-outside-plan", False)
        )
        self.assertIn("items.txt", finding.evidence)

    def test_RV12_check_evidence_posts_at_each_head_and_only_the_gap_is_weighed(self):
        producer = (
            "GET /items preserves item order. test_items.test_list_order asserts "
            "that a request for two items returns their IDs in insertion order."
        )
        parity_check = (
            "The legacy caller accepts the response keys. "
            "test_legacy_client.test_response_keys asserts the full key set."
        )
        covered = {
            **FINDING,
            "id": "covered-promises",
            "kind": "check_evidence",
            "weight": {**FINDING["weight"], "path": None},
            "summary": "Checks behind accepted promises",
            "impact": "These checks cover accepted promises.",
            "evidence": producer,
            "demonstration": None,
        }
        gap = {
            **FINDING,
            "id": "response-key-parity",
            "summary": "Add a check for the legacy caller's response keys.",
            "evidence": "Unchanged legacy_client.py compares the full key set from GET /items.",
            "weight": {
                "path": "The legacy caller requests a response with an optional key.",
                "likelihood": "only after a named unusual event",
                "cost": "wrong merge",
            },
        }

        def check_disposition(disposition):
            with review_trees() as trees:
                _, _, _, first_head, repaired_head = trees
                weighed_findings = []

                def pass_b(state, instruction):
                    if PASS_LABELS["b"] not in instruction:
                        return APPROVE
                    if state["checks"].verified_head == repaired_head:
                        return {
                            **APPROVE,
                            "findings": [{**covered, "evidence": parity_check}],
                        }
                    findings = [covered] if disposition == "covered" else [covered, gap]
                    return {**APPROVE, "findings": findings}

                def weigh(instruction):
                    if not instruction.startswith("Re-weigh the findings"):
                        return None
                    weighed_findings.append(
                        json.loads(instruction.split("\n\nFindings to weigh:\n", 1)[1])
                    )
                    weight = gap["weight"]
                    if disposition == "note":
                        weight = {**weight, "cost": "wasted spend"}
                    return {"weights": [weight]}

                result = self.run_rounds(
                    [APPROVE, APPROVE], later=pass_b, weigh=weigh, trees=trees
                )
                self.assertEqual(result["merge"].status, "merged")
                self.assertEqual(
                    weighed_findings, [] if disposition == "covered" else [[gap]]
                )
                _, _, posted_head, body, comments = self.forge.reviews[0]
                self.assertEqual(posted_head, first_head)
                self.assertIn(f"Head: {first_head}.", body)
                self.assertIn(f"### Check evidence\n\n{producer}", body)
                self.assertTrue(
                    all(producer not in comment["body"] for comment in comments)
                )
                first = history({"rounds": result["review"].review_findings}).rounds[0]
                if disposition == "blocking":
                    (blocker,) = first.blockers
                    self.assertEqual(
                        (blocker.id, blocker.demonstration_exit), (gap["id"], 1)
                    )
                    self.assertEqual(result["steps"].count("implement.edit"), 2)
                    _, _, fixed_head, fixed_body, _ = self.forge.reviews[1]
                    self.assertEqual(fixed_head, repaired_head)
                    self.assertIn(f"### Check evidence\n\n{parity_check}", fixed_body)
                    repair_state, repair_instruction = [
                        (state, instruction)
                        for node, state, instruction in self.prompts
                        if node == "implement"
                    ][-1]
                    repair = assignment(
                        "implement", repair_state, repair_instruction, None
                    )
                    self.assertIn(gap["summary"], repair)
                    self.assertNotIn(producer, repair)
                else:
                    self.assertEqual(result["steps"].count("implement.edit"), 1)
                    self.assertEqual(first.passes, ["a", "b", "c"])
                    self.assertEqual(len(self.forge.reviews), 1)
                    if disposition == "note":
                        self.assertIn(
                            f"[Note, pass (b)] {gap['summary']}", comments[0]["body"]
                        )

        for disposition in ("blocking", "note", "covered"):
            with self.subTest(disposition=disposition):
                check_disposition(disposition)

    def test_multiple_blockers_count_once_per_round_at_cap(self):
        critical = {
            **FINDING,
            "id": "critical",
            "weight": {
                "path": "All runs reach the affected code.",
                "likelihood": "every run",
                "cost": "lost work",
            },
            "location": {
                "side": "head",
                "path": "docs/issue-36-verification.md",
                "line": 1,
            },
            "summary": "Remove the committed incident data.",
            "evidence": "The new verification record contains historical evidence.",
            "impact": "The evidence becomes public if this branch merges.",
        }
        with review_trees() as trees:
            workspace = trees[0]

            def review(state, instruction):
                patch = rendered_patch(workspace, state)
                findings = [FINDING] if "-two\n+one\n" in patch else []
                if "historical evidence" in patch:
                    findings.append(critical)
                return {**APPROVE, "findings": findings}

            result = self.run_rounds([review] * 3, trees=trees)
        self.assertEqual(result["halt"], "review_cap")
        self.assertEqual(result["steps"].count("implement.edit"), 3)
        self.assertEqual(
            [body.split(".")[0] for _, _, _, body, _ in self.forge.reviews],
            [
                "Review route: blocking",
                "Review route: blocking",
                "Review route: blocking",
            ],
        )
        self.assertFalse(self.forge.merge_calls)

    def test_check_evidence_is_rejected_outside_pass_b(self):
        mislabelled = {
            **APPROVE,
            "findings": [
                {
                    **FINDING,
                    "id": "pr-explanation",
                    "kind": "check_evidence",
                    "weight": {**FINDING["weight"], "path": None},
                    "demonstration": None,
                }
            ],
        }
        result = self.run_rounds([mislabelled, mislabelled])
        self.assertEqual(result["halt"], "invalid_output")
        self.assertIn("pass (b)", result["halt_detail"])
        self.assertFalse(self.forge.reviews)

    def test_settled_ruling_is_advisory_and_unknown_ruling_rejects(self):
        output = {**APPROVE, "findings": [{**FINDING, "ruling_id": "size"}]}
        result = self.run_rounds(
            [output],
            initial={
                "review": ReviewState(
                    settled_rulings=[
                        {"id": "size", "text": "Size rule lives in the contract."}
                    ]
                )
            },
        )
        self.assertEqual(result["merge"].status, "merged")
        self.assertIn("Note, settled by size", self.forge.reviews[0][4][0]["body"])
        result = self.run_rounds([output, output])
        self.assertEqual(result["halt"], "invalid_output")
        self.assertFalse(self.forge.reviews)

    def test_posted_comment_cannot_clear_a_moved_base(self):
        moved = "c" * 40

        def advance(forge):
            # The base advances after the first review, so the next review reads the new base.
            if not forge.reviews:
                forge.base = moved

        result = self.run_rounds([APPROVE, APPROVE], mutate=advance)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual([review[2] for review in self.forge.reviews], [HEAD, HEAD])
        self.assertEqual(
            history({"rounds": result["review"].review_findings}).rounds[-1].base, moved
        )
        self.assertEqual(len(self.forge.merge_calls), 1)

    def test_head_move_at_publication_rechecks_before_posting(self):
        with review_trees() as trees:
            _, _, _, original_head, moved = trees

            def advance(forge):
                if not forge.reviews and forge.branches[BRANCH] == original_head:
                    forge.branches[BRANCH] = moved
                    forge.opened[BRANCH] = forge.opened[BRANCH].model_copy(
                        update={"headRefOid": moved}
                    )
                    post = forge.post_review

                    def refuse_stale(repo, target, body, comments, *, marker):
                        if target.headRefOid == original_head:
                            raise ReviewMoved(moved)
                        return post(repo, target, body, comments, marker=marker)

                    forge.post_review = refuse_stale

            result = self.run_rounds([APPROVE, APPROVE], trees=trees, mutate=advance)
            self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
            self.assertEqual(
                [attempt["stage"] for attempt in result["attempts"]].count("implement"),
                1,
            )
            self.assertEqual(result["steps"].count("implement.edit"), 2)
            self.assertEqual(result["steps"].count("verify.drive"), 2)
            self.assertEqual(result["checks"].verified_head, moved)
            self.assertEqual(result["verify"].tested_head, moved)
            self.assertEqual([review[2] for review in self.forge.reviews], [moved])

    def test_tracked_edits_from_a_review_pass_stop_publication(self):
        for review_pass in ("a", "c"):
            with self.subTest(review_pass=review_pass):

                def dirty(workspace, instruction, *, review_pass=review_pass):
                    if PASS_LABELS[review_pass] in instruction:
                        workspace.current = replace(workspace.current, clean=False)

                result = self.run_rounds([APPROVE], reviewed=dirty)
                self.assertEqual(result.get("halt"), "dirty_worktree")
                self.assertIn("changes at the verified head", result["halt_detail"])
                self.assertFalse(self.forge.reviews)
                if review_pass == "a":
                    self.assertFalse(
                        any(PASS_LABELS["b"] in text for _, _, text in self.prompts)
                    )

                resumed = self.run_rounds(
                    [APPROVE], reviewed=dirty, rerun=True, restore_checkout=True
                )
                self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
                self.assertEqual(
                    [node for node, _, _ in self.prompts].count("review"), 3
                )
                self.assertEqual(len(self.forge.reviews), 1)
                self.assertEqual(resumed["start"].review_round_offset, 0)
                self.assertEqual(resumed["review"].review_receipt["id"], 1)

    def test_later_review_passes_receive_earlier_findings(self):
        note = {**FINDING, "weight": {**FINDING["weight"], "cost": "misleading text"}}

        def later(state, instruction):
            earlier = state["review"].review_findings[-1]["findings"]
            if PASS_LABELS["b"] in instruction:
                self.assertEqual([finding["id"] for finding in earlier], [note["id"]])
                return {**APPROVE, "findings": [{**note, "id": "pass-b"}]}
            self.assertEqual(
                [finding["id"] for finding in earlier], [note["id"], "pass-b"]
            )
            return APPROVE

        result = self.run_rounds([{**APPROVE, "findings": [note]}], later=later)
        self.assertEqual(result["stop"], "merged")

    def test_posted_comment_cannot_clear_an_unverified_head(self):
        def move(forge):
            readiness = forge.readiness

            def moved(*args):
                observation = readiness(*args)
                return observation.model_copy(
                    update={
                        "outcome": "head_changed",
                        "pr": observation.pr.model_copy(
                            update={
                                "head": observation.pr.head.model_copy(
                                    update={"sha": "c" * 40}
                                )
                            }
                        ),
                    }
                )

            forge.readiness = moved
            forge.foreign_heads.add("c" * 40)

        result = self.run_rounds([APPROVE], mutate=move)
        # Without ancestry from the checked head the run asks and neither adopts nor repairs the revision.
        self.assertEqual(result["stop"], "needs_human")
        self.assertIn("does not descend from the checked head", result["halt_detail"])
        self.assertFalse(self.forge.merge_calls)

    def test_failed_review_stops_without_comment_or_retry(self):
        result = self.run_rounds(
            [Outcome("failed", detail="Read denied.", usage=SCRIPTED_USAGE)]
        )
        self.assertEqual(result["halt"], "invalid_output")
        self.assertEqual([stage for stage, _, _ in self.prompts].count("review"), 1)
        self.assertFalse(self.forge.reviews)
        self.assertFalse(self.forge.merge_calls)

    def test_codex_review_ignores_failures_of_other_commands(self):
        for search, code in (
            (
                "git --no-replace-objects grep -n FOREMAN_REMOVED_PATH {head} -- items.txt",
                1,
            ),
            ("git grep -F '|' {head} -- items.txt", 1),
            ("git grep -F one {head} -- items.txt | grep -F FOREMAN_REMOVED_PATH", 1),
            ("git grep -F FOREMAN_REMOVED_PATH {head} -- items.txt; false", 1),
            (
                "git grep -F FOREMAN_REMOVED_PATH {head} -- items.txt > search-output.txt",
                1,
            ),
            ("git grep -G '[' {head} -- items.txt", 128),
        ):
            with self.subTest(search=search):
                self.check_codex_review_reads(search, search_exit=code)

    def test_codex_review_needs_no_proof_of_the_diff_read(self):
        # Foreman parses no proof of reading (item 16): a diff read that failed, was declined or never ran doesn't void the answer.
        for status in ("failed", "declined", "missing"):
            with self.subTest(status=status):
                self.check_codex_review_reads(
                    SEARCH, read_status=status, failing=" diff "
                )

    def check_codex_review_reads(
        self, search_template, *, search_exit=1, read_status=None, failing=""
    ):
        with review_trees() as trees:
            workspace = trees[0]

            def review(state, instruction):
                granted = [
                    line for line in instruction.splitlines() if line.startswith("git ")
                ]
                target = next(
                    (command for command in granted if failing and failing in command),
                    None,
                )
                head = state["dispatch_plan"]["target"]["headRefOid"]
                search = search_template.format(head=head)
                commands = []
                for command in [*granted, search]:
                    status = read_status if command == target else None
                    if status == "missing":
                        continue
                    code, output = None, ""
                    if status != "declined":
                        env = (
                            {
                                **os.environ,
                                "GIT_DIR": str(workspace.root / "missing.git"),
                            }
                            if status == "failed"
                            else None
                        )
                        argv = (
                            ["/bin/sh", "-c", command]
                            if command == search
                            else shlex.split(command)
                        )
                        completed = subprocess.run(
                            argv,
                            cwd=workspace.root,
                            env=env,
                            text=True,
                            capture_output=True,
                        )
                        code, output = (
                            completed.returncode,
                            completed.stdout + completed.stderr,
                        )
                        status = "failed" if code else "completed"
                    if command == search:
                        self.assertEqual(code, search_exit)
                        if search_exit == 1:
                            self.assertEqual(output, "")
                    commands.append(
                        {
                            "type": "item.completed",
                            "item": {
                                "id": f"read_{len(commands)}",
                                "type": "command_execution",
                                "command": f"/bin/zsh -lc {shlex.quote(command)}",
                                "exit_code": code,
                                "status": status,
                                "aggregated_output": output,
                            },
                        }
                    )
                events = codex_events()
                events[-2]["item"]["text"] = json.dumps(APPROVE)
                events[-2:-2] = commands
                worker = CliWorker(
                    workspace.root,
                    lambda *_: codex_process(events),
                    scratch_root=Path(self.enterContext(TemporaryDirectory())),
                    containers=CONTAINER,
                )
                # Dispatch charges the configured Claude reviewer, whose cost a capped run must know.
                return replace(
                    worker(
                        "review",
                        ModelSpec.parse("gpt-6.1-sol-high"),
                        state,
                        instruction,
                    ),
                    usage=SCRIPTED_USAGE,
                )

            result = self.run_rounds([review], trees=trees)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(len(self.forge.merge_calls), 1)

    def test_resuming_after_base_move_reviews_same_checked_head_again(self):
        new_base = "d" * 40

        def advance(forge):
            if not forge.reviews:
                forge.base = new_base

        result = self.run_rounds([APPROVE, APPROVE], rerun=True, mutate=advance)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(result["steps"].count("implement.edit"), 1)
        self.assertEqual(
            [(r["reviewed_head"], r["base"]) for r in result["review"].review_findings],
            [(HEAD, BASE), (HEAD, new_base)],
        )
        self.assertEqual(len(self.forge.reviews), 2)
        self.assertEqual(len(self.forge.merge_calls), 1)
        self.assertEqual(result["merge"].receipt["base"], new_base)

    def test_malformed_history_halts_only_in_review(self):
        result = self.run_rounds(
            [APPROVE],
            initial={"review": ReviewState(review_findings=[{"broken": True}])},
        )
        self.assertEqual(result["halt"], "invalid_output")
        self.assertIn("implement.edit", result["steps"])
        self.assertFalse(self.forge.reviews)
        self.assertFalse(self.forge.merge_calls)

    def test_interrupted_repair_keeps_the_posted_round(self):
        result = self.run_rounds(
            [{**APPROVE, "findings": [FINDING]}, APPROVE], crash=True
        )
        self.assertEqual(len(self.interrupted["review"].review_findings), 1)
        self.assertEqual(self.interrupted["review"].review_receipt["id"], 1)
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        self.assertEqual(len(self.forge.reviews), 2)
        self.assertEqual(result["stop"], "merged")

    def test_answer_reopens_review_before_repair(self):
        question = "Should the list include archived items?"
        answer = "Active items only."

        def after_answer(state, instruction):
            self.assertIn(answer, instruction)
            return APPROVE

        result = self.run_rounds(
            [
                {**APPROVE, "human_question": question, "findings": [FINDING]},
                after_answer,
            ],
            answer=answer,
        )
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(result["steps"].count("implement.edit"), 1)
        # The question pauses inspect, so only the answered review is posted.
        self.assertEqual(len(self.forge.reviews), 1)

    def test_report_with_unresolved_intent_holds_for_an_answer(self):
        question = "Should the list include archived items?"
        result = self.run_rounds([{**APPROVE, "human_question": question}])
        self.assertEqual(result["stop"], "needs_human")
        self.assertEqual(result["review"].review, "")
        self.assertTrue(result["halt_detail"].startswith(question))
        self.assertEqual(self.forge.reviews, [])
        self.assertFalse(self.forge.merge_calls)


class LargePlanReviewTest(unittest.TestCase):
    def test_second_completed_blocking_round_uses_the_existing_review_cap(self):
        from unittest.mock import Mock

        from foreman.review_round import ReviewRound
        from foreman.stage_output import Finding
        from foreman.steps import review

        blocker = Finding.model_validate(FINDING).model_copy(
            update={"review_pass": "a", "demonstration_exit": 1}
        )
        rounds = [
            ReviewRound(
                reviewed_head=head,
                base=BASE,
                findings=[blocker],
                passes=["a", "b", "c"],
            ).model_dump(mode="json")
            for head in (HEAD, "e" * 40)
        ]
        run = Mock(max_rounds=4, start=None)
        target = {"run": RunState(request=f"Batch\n\nlarge plan {'d' * 40} plan.yaml")}
        first = review.route(
            {**target, "review": ReviewState(review_findings=rounds[:1])}, run
        )
        self.assertEqual(first, {"stop": "blocking", "builder_session": None})
        second = review.route(
            {**target, "review": ReviewState(review_findings=rounds)}, run
        )
        self.assertEqual(second["halt"], "review_cap")
        run.start = StartSettings(
            human_login="owner",
            max_tokens=100,
            max_budget_usd="3",
            review_round_offset=2,
        )
        self.assertEqual(
            review.route(
                {**target, "review": ReviewState(review_findings=rounds)}, run
            ),
            {"stop": "blocking", "builder_session": None},
        )
        latest = [rounds[0], rounds[1], *[rounds[1]] * 2]
        self.assertEqual(
            review.route(
                {**target, "review": ReviewState(review_findings=latest)}, run
            )["halt"],
            "review_cap",
        )


class ReviewReadyTest(WakeTest):
    def test_rv13_ready_routes_posted_blockers_under_a_fresh_allowance(self):
        from foreman.config import load_config
        from foreman.delivery import LiveRun
        from foreman.runner import run_live_delivery

        changes = {**APPROVE, "findings": [FINDING]}
        for cap in (1, 3):
            with self.subTest(cap=cap):
                self.github = FakeGitHub()
                self.checkpoint = self.cwd.parent / f"review-cap-{cap}.sqlite3"
                config = replace(
                    load_config(),
                    max_review_rounds=cap,
                    pstack=self.pin,
                    matt_skills=self.pin.model_copy(update={"directory": "skills"}),
                )
                workspace = FakeWorkspace(self.cwd)
                with patch("foreman.runner.load_config", return_value=config):
                    first = self.walk(
                        [
                            {"triage": "plan"},
                            *[{"implementation": "built"}, changes] * cap,
                        ],
                        workspace=workspace,
                    )
                    self.assertEqual(
                        first["stop"], "review_cap", first.get("halt_detail")
                    )
                    self.assertIn(
                        "Add Ready to run `review.route`",
                        self.github.status["Example/Engine", 8],
                    )
                    booked = len(self.github.reviews)
                    self.assertEqual(booked, cap)
                    self.github.ready_again(8)
                    called = []
                    script = ScriptHandler(reviews=["changes"] * cap)

                    def dispatch(
                        node,
                        model,
                        state,
                        instruction,
                        *,
                        called=called,
                        script=script,
                        workspace=workspace,
                    ):
                        called.append(node)
                        if node == "implement":
                            workspace.current = replace(workspace.current, clean=False)
                        return script(node, model, state, instruction)

                    resumed = run_live_delivery(
                        repo="Example/Engine",
                        issue=8,
                        checkpoint=self.checkpoint,
                        run=LiveRun(self.github, workspace),
                        dispatcher=dispatch,
                    )
                self.assertEqual(
                    resumed["stop"], "review_cap", resumed.get("halt_detail")
                )
                self.assertEqual(called[0], "implement")
                self.assertEqual(
                    resumed["steps"][len(first["steps"]) :][:3],
                    ["review.inspect", "review.route", "implement.prepare"],
                )
                self.assertEqual(len(self.github.reviews), cap * 2)
                self.assertEqual(resumed["start"].review_round_offset, cap)
                self.assertEqual(
                    resumed["review"].review_findings[:cap],
                    first["review"].review_findings,
                )
                self.assertEqual(
                    resumed["attempts"][: len(first["attempts"])], first["attempts"]
                )

    def test_rv14_review_distinguishes_checkout_edits_wrong_branch_and_git_failure(
        self,
    ):
        from foreman.dry_run import DryRun
        from foreman.steps import StageRun, review
        from foreman.workspace import WorktreeInspectionFailed

        for tree, reason, evidence in (
            (
                WorktreeState(HEAD, False, BRANCH, ("changed file",)),
                "dirty_worktree",
                "changed file",
            ),
            (
                WorktreeState(HEAD, True, "other"),
                "dirty_worktree",
                "other instead of the owned branch",
            ),
            (
                WorktreeInspectionFailed("git status failed"),
                "git_failed",
                "git status failed",
            ),
        ):
            with self.subTest(reason=reason, evidence=evidence):
                workspace = FakeWorkspace(self.cwd)
                inspect = (
                    Mock(side_effect=tree)
                    if isinstance(tree, BaseException)
                    else Mock(return_value=tree)
                )
                workspace.inspect = inspect
                run = StageRun(
                    workspace,
                    DryRun(),
                    None,
                    3,
                    Mock(),
                    Mock(),
                    start=StartSettings(
                        human_login="owner", max_tokens=100, max_budget_usd="3"
                    ),
                )
                state = {
                    "run": RunState(repo="Example/Engine", issue=8),
                    "plan": PlanState(),
                    "review": ReviewState(),
                    "checks": ChecksState(verified_head=HEAD),
                    "work": WorkState(branch=BRANCH),
                }
                result = review.inspect(state, run)
                self.assertEqual(result["halt"], reason)
                self.assertIn(evidence, result["halt_detail"])
                inspect.assert_called_once()
                run.dispatch.assert_not_called()
