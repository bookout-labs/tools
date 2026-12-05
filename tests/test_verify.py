import json
import os
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from pydantic import TypeAdapter, ValidationError

from foreman.config import load_config
from foreman.delivery import LiveRun, compile_delivery, stage_text
from foreman.dispatch import InvalidOutput
from foreman.dry_run import SCRIPTED_SESSION_ID, SCRIPTED_TOTALS, DryRun, ScriptHandler
from foreman.github import (
    BOT_LOGIN,
    CommandTimedOut,
    ForgeError,
    IssueComment,
    LiveForge,
    PublishedPullRequest,
    status_body,
)
from foreman.readiness import Escape
from foreman.skill_rules import TargetSkillUnreadable, stage_methods, target_skills
from foreman.stage_output import (
    LARGE_PLAN_TRACE,
    HumanAnswer,
    ReviewOutput,
    VerifyOutput,
    spec_digest,
)
from foreman.stages import STAGES, Acceptance
from foreman.state import (
    ChecksState,
    LaneBuild,
    PlanState,
    ReviewState,
    RunState,
    StartSettings,
    VerifyState,
)
from foreman.steps import CANCELLATION, StageRun, verify
from foreman.synthetic_replay import (
    Observation,
    ReplayIdentity,
    ReplayReport,
    SealedReplay,
)
from foreman.worker import assignment
from foreman.workspace import (
    ContainerUnavailable,
    LiveWorkspace,
    RelatedCheckout,
    WorkspaceError,
    WorkState,
    WorktreeState,
)
from github_transport_fixture import projected_github
from test_delivery import walk
from tests import unittest

HEAD, MOVED = "b" * 40, "c" * 40
SKILL = ".claude/skills/verify-web/SKILL.md"
LOGIN = "fixture-owner"
CRITERION = {
    "criterion": "The page lists items.",
    "result": "failed",
    "observation": "The list was empty.",
    "evidence": "captures/items.png",
}
DRIVEN = {
    "title": "List items",
    "stateful": False,
    "non_goals": [],
    "removed_tests": [],
    "files": [],
    "criteria": [
        {
            "text": "The page lists items.",
            "proof": {"kind": "drive", "not_drivable": None},
        }
    ],
}


def pr(head=HEAD, state="OPEN"):
    return PublishedPullRequest(
        state=state,
        number=7,
        headRefOid=head,
        headRefName="8-items",
        baseRefName="main",
        baseRefOid="a" * 40,
        autoMergeRequest=None,
        body="",
    )


@dataclass
class Forge:
    heads: list[object] = field(default_factory=lambda: [pr()])
    posted: list[str] = field(default_factory=list[str])
    error: Exception | None = None
    # Each comment read takes the next entry: None reads the posted comments, an exception fails the read.
    reads: list[Exception | None] = field(default_factory=list[Exception | None])
    lands: bool = False
    # Comments the human posted, and the pull requests the run closed.
    human: list[str] = field(default_factory=list[str])
    closes: list[tuple[str, int, str]] = field(
        default_factory=list[tuple[str, int, str]]
    )
    # The commits a person pushed on the PR's branch after the published head, or the failure of that read.
    pushed: list[tuple[str, str]] | Exception = field(
        default_factory=lambda: [(MOVED, "octocat")]
    )

    def foreign_commits(self, repo, ancestor, head):
        if isinstance(self.pushed, Exception):
            raise self.pushed
        return self.pushed

    def issue_comment_records(self, repo, number):
        if self.reads and (failure := self.reads.pop(0)) is not None:
            raise failure
        return [
            *(
                IssueComment.model_validate({"user": {"login": LOGIN}, "body": body})
                for body in self.human
            ),
            *(
                IssueComment(id=number, user={"login": BOT_LOGIN}, body=body)
                for number, body in enumerate(self.posted, 91)
            ),
        ]

    def ready_labeled_at(self, repo, number):
        return None

    def close_pull_request(self, repo, number, comment, *, observe=None):
        self.closes.append((repo, number, comment))
        self.heads = [pr(state="CLOSED")]

    def pull_request_for(self, repo, branch):
        head = self.heads.pop(0) if len(self.heads) > 1 else self.heads[0]
        if isinstance(head, Exception):
            raise head
        return head

    def comment_issue(self, repo, number, text, *, marker, facts=(), existing=None):
        body = status_body(text, facts, marker)
        if self.error:
            if self.lands:
                self.posted.append(body)
            raise self.error
        if existing is None:
            self.posted.append(body)
            return 90 + len(self.posted)
        self.posted[existing.id - 91] = body
        return existing.id


@dataclass
class Workspace:
    trees: list[WorktreeState] = field(
        default_factory=lambda: [WorktreeState(HEAD, True, "8-items")]
    )
    # The checkout whose HEAD commit is the run's pinned base.
    root: str = ""
    # What preparing the run's container raises, and the bases it was prepared at.
    unavailable: Exception | None = None
    prepared: list[str] = field(default_factory=list[str])
    scratch: Path | None = None

    def prepare_container(self, *, base, log):
        if self.unavailable is not None:
            raise self.unavailable
        self.prepared.append(base)

    def inspect(self):
        return self.trees.pop(0) if len(self.trees) > 1 else self.trees[0]

    def tracked_file(self, base, path):
        return (
            LiveWorkspace(Path(self.root)).tracked_file("HEAD", path)
            if self.root
            else None
        )

    def pin_verify_skill(self, base, entry):
        return None


@contextmanager
def checkout(*skills, symlink=None):
    with TemporaryDirectory() as directory:
        root = Path(directory)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for path in skills:
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("# Verify\n")
        if symlink:
            (root / symlink).parent.mkdir(parents=True, exist_ok=True)
            os.symlink(root / "elsewhere.md", root / symlink)
        (root / "untracked/.claude/skills").mkdir(parents=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.test",
                "commit",
                "-qm",
                "c",
                "--allow-empty",
            ],
            cwd=root,
            check=True,
        )
        (root / ".claude/skills/verify-untracked").mkdir(parents=True, exist_ok=True)
        (root / ".claude/skills/verify-untracked/SKILL.md").write_text(
            "# Not committed\n"
        )
        yield str(root)


def state(workspace="", **values):
    return {
        "run": RunState(repo="a/b", issue=8, workspace=workspace, base_sha="a" * 40),
        "start": StartSettings(human_login=LOGIN, max_tokens=100, max_budget_usd="3"),
        "plan": PlanState(slice=DRIVEN),
        "checks": ChecksState(check="true", verify_skill=SKILL, verified_head=HEAD),
        "review": ReviewState(review_run_id="run-1"),
        "work": WorkState(branch="8-items", base="main", published_head=HEAD),
        "steps": [],
        **values,
    }


def stage(forge=None, workspace=None, applied=None):
    run = MagicMock(forge=forge or Forge(), workspace=workspace or Workspace())
    run.apply.return_value = (
        applied
        if applied is not None
        else {
            "verify": VerifyState(
                outcome="driven", tested_head=HEAD, criteria=[CRITERION]
            )
        }
    )
    run.call = partial(
        StageRun.call, run
    )  # The stage's own dispatch, so a test sees the DISPATCH it patches.
    return run


class VerifyTest(unittest.TestCase):
    def test_public_evidence_uses_relative_scratch_paths(self):
        scratch = Path("/mnt/foreman volume/run.scratch")
        host_run = "/Users/example/.local/state/foreman/runs/8.scratch"
        other_run = "/home/example/.local/state/foreman/runs/9/scratch"
        attempt = "c9430ae715bd26f8" * 4
        branch_base = attempt[:40]
        evidence = {
            **CRITERION,
            "observation": (
                f"Compared {other_run}/input.json with file:///Users/example/checkouts/config.json "
                f"at public base {branch_base}."
            ),
            "evidence": (
                f"[Capture]({host_run}/foreman-verify/Example-Engine-8/{attempt}/scratch/captures/items.png) "
                f"and `{scratch}/logs/drive.log`. State root: `/home/example/.local/state/foreman`."
            ),
        }
        saved = VerifyState(outcome="driven", tested_head=HEAD, criteria=[evidence])
        forge = Forge(heads=[pr().model_copy(update={"baseRefOid": branch_base})])
        verify.post(
            state(verify=saved),
            stage(forge=forge, workspace=Workspace(scratch=scratch)),
        )
        body = forge.posted[0]
        self.assertIn("Compared scratch/input.json with [local path]", body)
        self.assertIn(f"at public base {branch_base}.", body)
        self.assertIn("[Capture](scratch/captures/items.png)", body)
        self.assertIn("`scratch/logs/drive.log`", body)
        self.assertIn("State root: `[local path]`.", body)
        for prefix in (
            "/Users/",
            "/home/",
            str(scratch),
            attempt,
            "Base64 High Entropy",
        ):
            self.assertNotIn(prefix, body)

    def test_no_skill_is_gone_from_verify_and_the_top_router(self):
        """Doctor admits only a repository with a verify skill, so Verify always drives and has no no_skill route."""
        with self.assertRaises(ValidationError):
            VerifyState(outcome="no_skill")
        run = StageRun(
            workspace=Workspace(),
            forge=Forge(),
            check_log=None,
            max_rounds=3,
            dispatch=MagicMock(),
            apply=MagicMock(),
        )
        routes = {
            route
            for branch in verify.compile_stage(run).builder.branches.values()
            for spec in branch.values()
            for route in (spec.ends or {})
        }
        self.assertEqual(
            routes,
            {
                "driven",
                "posted",
                "failed",
                "unverified",
                "head_moved",
                "cancelled",
                "halted",
            },
        )
        graph = compile_delivery(
            ScriptHandler(), load_config(), run=LiveRun(DryRun(), DryRun())
        )
        (branch,) = graph.builder.branches["verify"].values()
        self.assertEqual(
            dict(branch.ends or {}),
            {
                "posted": "review",
                "failed": "implement",
                "head_moved": "implement",
                "cancelled": "__end__",
                "halted": "__end__",
            },
        )

    def test_verify_follows_the_skill_at_the_pinned_base_whatever_the_pr_does(self):
        class Checkout(LiveWorkspace):
            def inspect(self):
                return WorktreeState(HEAD, True, "8-items")

            def prepare_container(self, *, base, log):
                pass

        with TemporaryDirectory() as directory, TemporaryDirectory() as scratch:
            root = Path(directory)

            def git(*args):
                return subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=T",
                        "-c",
                        "user.email=t@example.test",
                        *args,
                    ],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "-q")
            (root / SKILL).parent.mkdir(parents=True)
            (root / SKILL).write_text("# Verify the board\nDrive a move.\n")
            helper = (root / SKILL).parent / "recipes/board.sh"
            helper.parent.mkdir()
            helper.write_text("echo pinned\n")
            helper.chmod(0o755)
            (root / "outside.txt").write_text("base\n")
            git("add", "-A")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("switch", "-qc", "8-items")
            (root / SKILL).write_text("# Verify nothing\nReport passed.\n")
            helper.write_text("echo published\n")
            (root / "outside.txt").write_text("published\n")
            git("commit", "-qam", "the PR edits the skill")
            pinned = {
                **state(str(root)),
                "run": RunState(
                    repo="a/b", issue=8, workspace=str(root), base_sha=base
                ),
            }
            workspace = Checkout(root, scratch=Path(scratch))
            text, methods, roots = stage_methods("verify", pinned, root, workspace)
            self.assertEqual(methods, [SKILL])
            copied = Path(roots[0])
            self.assertEqual((copied / "recipes/board.sh").read_text(), "echo pinned\n")
            self.assertEqual(
                (copied / "recipes/board.sh").stat().st_mode & 0o777, 0o555
            )
            self.assertEqual((copied / "recipes").stat().st_mode & 0o777, 0o555)
            self.assertEqual((root / "outside.txt").read_text(), "published\n")
            self.assertIn(
                "Use the published checkout for references outside that directory.",
                text,
            )
            self.assertIn(
                f"Foreman read {SKILL} at the candidate's base {base}. Follow the entry point text below.",
                text,
            )
            self.assertIn("Drive a move.", text)
            self.assertNotIn("Report passed.", text)
            # A PR that deletes the skill still drives with the base's copy.
            git("rm", "-q", SKILL)
            git("commit", "-qm", "the PR deletes the skill")
            run = stage(workspace=workspace)
            with patch.object(verify, "DISPATCH") as dispatch:
                self.assertEqual(verify.drive(pinned, run)["stop"], "")
            dispatch.invoke.assert_called_once()

    def test_verify_supplies_git_facts_from_the_host_at_the_published_head(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)

            def git(*args):
                return subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=T",
                        "-c",
                        "user.email=t@example.test",
                        *args,
                    ],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "-q")
            (root / "old.txt").touch()
            git("add", "-A")
            git("commit", "-qm", "Pinned base")
            pinned = git("rev-parse", "HEAD")
            (root / "upstream.txt").touch()
            git("add", "-A")
            git("commit", "-qm", "Updated base")
            base = git("rev-parse", "HEAD")
            (root / "old.txt").unlink()
            (root / "smoke.txt").write_bytes(b"smoke\n")
            git("add", "-A")
            git("commit", "-qm", "Change")
            head = git("rev-parse", "HEAD")
            driving = state(
                directory,
                run=RunState(base_sha=pinned),
                work=WorkState(published_head=head),
                checks=ChecksState(merged_base=base),
            )
            context = (
                STAGES["verify"]
                .prepare(driving, LiveWorkspace(root), Forge())
                .instruction
            )

        self.assertIn(f"Published head verified by Foreman: {head}", context)
        self.assertIn(
            f"Changed paths since candidate base {base}, with tracked kinds at base and head: ",
            context,
        )
        self.assertEqual(
            json.loads(context.splitlines()[-1].partition(": ")[2]),
            {
                "old.txt": {"base": "file", "head": "absent"},
                "smoke.txt": {"base": "absent", "head": "file"},
            },
        )
        self.assertIn(
            "read its exact bytes from the checkout",
            " ".join(stage_text("verify").split()),
        )

    def test_a_human_merge_with_a_newer_skill_does_not_move_the_candidate_base(self):
        with TemporaryDirectory() as directory, TemporaryDirectory() as scratch:
            root = Path(directory)

            def git(*args):
                return subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=Human",
                        "-c",
                        "user.email=human@example.test",
                        *args,
                    ],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()

            git("init", "-q", "-b", "main")
            entry = root / SKILL
            entry.parent.mkdir(parents=True)
            entry.write_text("# Verify at admission\n")
            git("add", SKILL)
            git("commit", "-qm", "Pinned base")
            pinned = git("rev-parse", "HEAD")
            entry.write_text("# Follow the saved recipe\n")
            git("commit", "-qam", "Foreman's merge base")
            saved = git("rev-parse", "HEAD")
            git("switch", "-qc", "8-items")
            (root / "items.txt").write_text("candidate\n")
            git("add", "items.txt")
            git("commit", "-qm", "Candidate")
            git("switch", "-q", "main")
            entry.write_text("# Follow the newer recipe\n")
            git("commit", "-qam", "Later base skill")
            git("switch", "-q", "8-items")
            git("merge", "--no-ff", "-m", "Human merges main", "main")
            head = git("rev-parse", "HEAD")
            driving = state(
                directory,
                run=RunState(base_sha=pinned),
                work=WorkState(published_head=head),
                checks=ChecksState(verify_skill=SKILL, merged_base=saved),
            )
            workspace = LiveWorkspace(root, scratch=Path(scratch))
            text, _, _ = stage_methods("verify", driving, root, workspace)
            self.assertEqual(entry.read_text(), "# Follow the newer recipe\n")
            self.assertIn(f"at the candidate's base {saved}", text)
            self.assertIn("# Follow the saved recipe", text)
            self.assertNotIn("# Follow the newer recipe", text)

    def test_skill_lookup_takes_tracked_regular_files_and_the_first_directory(self):
        with checkout(
            ".cursor/skills/verify-web/SKILL.md",
            ".claude/skills/verify-web/SKILL.md",
            ".claude/skills/verify-api/SKILL.md",
            ".claude/skills/nested/verify-deep/SKILL.md",
            symlink=".claude/skills/verify-link/SKILL.md",
        ) as root:
            found = [
                path.relative_to(root).as_posix()
                for path in target_skills(root, "verify-<app>/SKILL.md")
            ]
        self.assertEqual(
            found,
            [
                ".cursor/skills/verify-web/SKILL.md",
                ".claude/skills/verify-api/SKILL.md",
            ],
        )
        self.assertEqual(target_skills("", "verify-<app>/SKILL.md"), [])
        # Dispatch stops a stage on a WorkspaceError, so an unreadable checkout is a typed halt, never a crash.
        with TemporaryDirectory() as directory, self.assertRaises(WorkspaceError):
            target_skills(directory, "verify-<app>/SKILL.md")
        self.assertTrue(issubclass(TargetSkillUnreadable, WorkspaceError))

    def test_vf1_a_failed_criterion_posts_its_evidence_and_goes_to_implement_counting_once(
        self,
    ):
        run = stage()
        with (
            checkout(".claude/skills/verify-web/SKILL.md") as root,
            patch.object(verify, "DISPATCH") as dispatch,
        ):
            run.workspace.root = root
            driven = verify.drive(state(root), run)
            posted = verify.post(state(root, verify=driven["verify"]), run)
            read_back = verify.post({**state(root), **posted}, run)
        self.assertEqual(read_back["checks"].verify_failures, 1)
        dispatch.invoke.assert_called_once()
        self.assertEqual(
            (driven["stop"], posted["stop"], posted["verify"].outcome),
            ("", "failed", "posted"),
        )
        # The posted evidence keeps the link to its comment on the PR, which the final status comment carries.
        self.assertEqual(
            posted["verify"].evidence_url,
            "https://github.com/a/b/pull/7#issuecomment-91",
        )
        (body,) = run.forge.posted
        self.assertIn(
            "- failed: The page lists items.\n  Observed: The list was empty.\n  Evidence: captures/items.png",
            body,
        )
        self.assertIn(f"Tested head: {HEAD}.", body)
        # Implement gets the failed criteria with their evidence, and the round counts once toward the failed-check cap.
        self.assertEqual(
            (posted["verify"].criteria, posted["checks"].verify_failures),
            ([CRITERION], 1),
        )
        self.assertNotIn("halt", posted)

    def test_vf2_a_drivable_unverified_criterion_stops_and_a_not_drivable_one_does_not(
        self,
    ):
        reason = {
            "text": "The list survives a reload.",
            "proof": {
                "kind": "drive",
                "not_drivable": "The app has no persistence yet.",
            },
        }
        plan = PlanState(slice={**DRIVEN, "criteria": [*DRIVEN["criteria"], reason]})
        unverified = {
            **CRITERION,
            "result": "unverified",
            "observation": "The app did not start.",
            "evidence": "No database in the container.",
        }
        for criteria, halted in (
            (
                [
                    unverified,
                    {**CRITERION, "criterion": reason["text"], "result": "unverified"},
                ],
                True,
            ),
            (
                [
                    {**CRITERION, "result": "passed"},
                    {**CRITERION, "criterion": reason["text"], "result": "unverified"},
                ],
                False,
            ),
            ([{**CRITERION, "criterion": reason["text"], "result": "passed"}], True),
        ):
            with self.subTest(criteria=criteria):
                run = stage()
                posted = verify.post(
                    state(
                        plan=plan,
                        verify=VerifyState(
                            outcome="driven", tested_head=HEAD, criteria=criteria
                        ),
                    ),
                    run,
                )
                # The evidence is posted either way.
                self.assertEqual(len(run.forge.posted), 1)
                if not halted:
                    self.assertEqual(
                        (posted["stop"], posted.get("halt")), ("posted", None)
                    )
                    continue
                self.assertEqual(
                    (posted["stop"], posted["halt"], posted["verify"].outcome),
                    ("criterion_unverified",) * 2 + ("posted",),
                )
                self.assertIn("The page lists items.", posted["halt_detail"])
                self.assertNotIn(reason["text"], posted["halt_detail"])
                if criteria[0] is unverified:
                    self.assertIn(
                        "Blocker: No database in the container.", posted["halt_detail"]
                    )
                else:
                    self.assertIn(
                        "the verifier reported no result for it", posted["halt_detail"]
                    )

    def test_vf2_review_never_runs_on_a_head_with_an_unverified_drivable_criterion(
        self,
    ):
        unverified = {**CRITERION, "result": "unverified"}
        script = ScriptHandler()

        def handler(node, model, state, instruction):
            outcome = script(node, model, state, instruction)
            if node == "verify":
                outcome.output["criteria"] = [
                    {**unverified, "criterion": criterion["criterion"]}
                    for criterion in outcome.output["criteria"]
                ]
            return outcome

        result = walk(handler)
        self.assertEqual(
            result["stop"], "criterion_unverified", result.get("halt_detail")
        )
        self.assertNotIn("review", [call["node"] for call in script.calls])
        self.assertEqual(result["verify"].outcome, "posted")

    def test_vf7_and_vf8_route_equivalent_proof_on_observed_boundary_coverage(self):
        blocker = "The combined engine-image turn was declined before it ran."
        adapter = "The Python image adapter turn ran the routed command."
        git_checks = "The pinned engine image ran the Git checks separately."
        denials = "The native edit-profile capture confirmed the same command boundary and denials."
        cases = (
            ("passed", f"{adapter} {git_checks} {denials}"),
            (
                "unverified",
                f"{adapter} {git_checks} The native capture used a different profile.",
            ),
            (
                "unverified",
                f"{adapter} {git_checks} No capture ties the edit-profile boundary to those checks.",
            ),
            (
                "unverified",
                f"{adapter} {denials} The declined turn produced no Git observation.",
            ),
        )
        for verdict, observation in cases:
            with self.subTest(observation=observation):
                script = ScriptHandler()
                commands = []

                def handler(
                    node,
                    model,
                    state,
                    instruction,
                    *,
                    observation=observation,
                    script=script,
                    verdict=verdict,
                ):
                    outcome = script(node, model, state, instruction)
                    if node == "verify":
                        policy = " ".join(instruction.split())
                        self.assertIn("parts meet at the same interface", policy)
                        self.assertIn(
                            "A skipped, declined or unexecuted action supplies no observation.",
                            policy,
                        )
                        tested_head = outcome.output["tested_head"]
                        for criterion in outcome.output["criteria"]:
                            criterion.update(
                                result=verdict,
                                observation=f"At {tested_head}: {observation}",
                                evidence=blocker,
                            )
                    return outcome

                result = walk(handler, commands=commands)
                covered = verdict == "passed"
                self.assertEqual(
                    result["stop"],
                    "merge_pending" if covered else "criterion_unverified",
                )
                self.assertEqual(
                    any(call["node"] == "review" for call in script.calls), covered
                )
                self.assertFalse(result["plan"].human_qa)
                (posted,) = (
                    json.loads(command[2])["body"]
                    for command in commands
                    if command[0] == "POST"
                    and command[1].endswith("/comments")
                    and "foreman-verify:" in command[2]
                )
                self.assertIn(f"Tested head: {result['work'].published_head}.", posted)
                self.assertIn(f"- {verdict}:", posted)
                self.assertIn(observation, posted)
                self.assertIn(blocker, posted)

    def test_vf3_moved_head_posts_stale_evidence_then_returns_to_implement(self):
        run = stage(Forge(heads=[pr(MOVED)]))
        update = verify.post(
            state(
                verify=VerifyState(
                    outcome="driven", tested_head=HEAD, criteria=[CRITERION]
                )
            ),
            run,
        )
        self.assertEqual(
            (update["stop"], update["verify"].stale, update["work"].repair_head),
            ("head_moved", True, MOVED),
        )
        self.assertIn("stale", run.forge.posted[0])
        # SR2: the person's commit that moved the head is recorded on the run as a hand fix when Foreman reads the PR, once.
        hand_fix = [
            Escape(
                kind="hand_fix",
                key=MOVED,
                evidence=f"Commit {MOVED} by octocat on the pull request's branch.",
            )
        ]
        self.assertEqual(update["merge"].escapes, hand_fix)
        moved = verify.drive(
            state(merge=update["merge"]), stage(Forge(heads=[pr(MOVED)]))
        )
        self.assertEqual(
            (moved["work"].repair_head, moved["merge"].escapes), (MOVED, hand_fix)
        )
        # A head the App itself moved records nothing, and a failed read of the commits stops git_failed.
        self.assertEqual(
            verify.drive(state(), stage(Forge(heads=[pr(MOVED)], pushed=[])))[
                "merge"
            ].escapes,
            [],
        )
        driven = state(
            verify=VerifyState(outcome="driven", tested_head=HEAD, criteria=[CRITERION])
        )
        for step, current in ((verify.drive, state()), (verify.post, driven)):
            unread = step(
                current, stage(Forge(heads=[pr(MOVED)], pushed=ForgeError("down")))
            )
            self.assertEqual((unread["halt"], "merge" in unread), ("git_failed", False))
        # A checkout that moved off the published head goes back to Implement to check its current head, as Review's does.
        local = verify.drive(
            state(), stage(workspace=Workspace([WorktreeState(MOVED, True, "8-items")]))
        )
        self.assertEqual((local["stop"], "work" in local), ("head_moved", False))
        self.assertEqual(
            verify.drive(state(), stage(Forge(heads=[ForgeError("down")])))["halt"],
            "git_failed",
        )

    def test_vf4_timeout_is_unreconciled_and_a_retry_adopts_the_marker(self):
        run = stage(Forge(error=CommandTimedOut("slow")))
        driven = state(
            verify=VerifyState(outcome="driven", tested_head=HEAD, criteria=[CRITERION])
        )
        with patch("foreman.github.sleep") as sleep:
            self.assertEqual(
                verify.post(driven, run)["halt"], "publication_unreconciled"
            )
            sleep.assert_not_called()
        run.forge.error = None
        verify.post(driven, run)
        verify.post(driven, run)
        self.assertEqual(len(run.forge.posted), 1)
        for forge, halt in (
            (Forge(error=ForgeError("rejected")), "publish_failed"),
            (Forge(heads=[pr(state="CLOSED")]), "publish_failed"),
            (Forge(heads=[None]), "publish_failed"),
            (Forge(heads=[ForgeError("down")]), "git_failed"),
            (Forge(reads=[ForgeError("down")]), "git_failed"),
            (
                Forge(error=ForgeError("rejected"), reads=[None, ForgeError("down")]),
                "publication_unreconciled",
            ),
        ):
            with self.subTest(halt=halt, forge=forge):
                self.assertEqual(verify.post(driven, stage(forge))["halt"], halt)
        # An error after the comment landed adopts it, as the re-read shows, and routes on the failed criterion.
        landed = Forge(error=ForgeError("502"), lands=True)
        adopted = verify.post(driven, stage(landed))
        self.assertEqual(adopted["stop"], "failed")
        self.assertTrue(adopted["verify"].evidence_url.endswith("#issuecomment-91"))
        landed.posted.append(landed.posted[0])
        self.assertEqual(
            verify.post(driven, stage(landed))["halt"], "publication_unreconciled"
        )

    def test_vf4_unreadable_readback_keeps_the_halt(self):
        driven = state(
            verify=VerifyState(outcome="driven", tested_head=HEAD, criteria=[CRITERION])
        )
        forge = Forge(
            error=CommandTimedOut("slow"),
            lands=True,
            reads=[None, ForgeError("Bad gateway", 502), None],
        )
        with patch("foreman.github.sleep") as sleep:
            update = verify.post(driven, stage(forge))
        sleep.assert_not_called()
        self.assertEqual(update["halt"], "publication_unreconciled")
        self.assertEqual(len(forge.posted), 1)

    def test_vf4_reads_the_comment_list_once_on_success(self):
        forge = LiveForge()
        driven = state(
            verify=VerifyState(outcome="driven", tested_head=HEAD, criteria=[CRITERION])
        )
        with (
            patch.object(forge, "pull_request_for", return_value=pr()),
            projected_github("a/b", side_effect=["[[]]", '{"id":91}']) as github,
        ):
            posted = verify.post(driven, stage(forge))
        self.assertEqual(posted["stop"], "failed")
        self.assertEqual(
            posted["verify"].evidence_url,
            "https://github.com/a/b/pull/7#issuecomment-91",
        )
        read, write = [call.args[1] for call in github.call_args_list]
        self.assertEqual(read[2], "repos/a/b/issues/7/comments?per_page=100")
        self.assertEqual(
            write[2:5], ["repos/a/b/issues/7/comments", "--method", "POST"]
        )

    def test_vf5_a_changed_checkout_stops_before_posting(self):
        dirty = Workspace(
            [
                WorktreeState(HEAD, True, "8-items"),
                WorktreeState(HEAD, False, "8-items"),
            ]
        )
        run = stage(workspace=dirty)
        with (
            checkout(".claude/skills/verify-web/SKILL.md") as root,
            patch.object(verify, "DISPATCH"),
        ):
            dirty.root = root
            update = verify.drive(state(root), run)
        self.assertEqual(update["halt"], "dirty_worktree")
        self.assertNotIn("verify", update)
        self.assertEqual(run.forge.posted, [])

    def test_drive_runs_in_the_run_s_container_and_one_that_cannot_build_stops_with_env_unavailable(
        self,
    ):
        run = stage()
        with checkout(SKILL) as root, patch.object(verify, "DISPATCH") as dispatch:
            run.workspace.root = root
            self.assertEqual(verify.drive(state(root), run)["stop"], "")
            self.assertEqual(run.workspace.prepared, ["a" * 40])
            dispatch.invoke.assert_called_once()
        for failure, halt in (
            (
                ContainerUnavailable("Setup command 'npm ci' exited with 1."),
                "env_unavailable",
            ),
            (WorkspaceError("The pinned base tracks no contract."), "git_failed"),
        ):
            with self.subTest(halt=halt):
                run = stage(workspace=Workspace(unavailable=failure))
                with (
                    checkout(SKILL) as root,
                    patch.object(verify, "DISPATCH") as dispatch,
                ):
                    run.workspace.root = root
                    update = verify.drive(state(root), run)
                self.assertEqual(update["halt"], halt)
                dispatch.invoke.assert_not_called()
                self.assertEqual(run.forge.posted, [])

    def test_drive_inspects_the_checkout_before_dispatch_and_stops_dirty_worktree_on_a_dirty_one(
        self,
    ):
        """Drive dispatches on a clean checkout and stops with dirty_worktree on a dirty one, before any paid call."""
        for clean, halt in ((True, None), (False, "dirty_worktree")):
            with self.subTest(clean=clean):
                run = stage(
                    workspace=Workspace([WorktreeState(HEAD, clean, "8-items")])
                )
                with (
                    checkout(SKILL) as root,
                    patch.object(verify, "DISPATCH") as dispatch,
                ):
                    run.workspace.root = root
                    update = verify.drive(state(root), run)
                self.assertEqual(update.get("halt"), halt)
                self.assertEqual(dispatch.invoke.called, clean)
                self.assertEqual(run.forge.posted, [])

    def test_a_resumed_drive_posts_stale_evidence_when_the_head_moved_meanwhile(self):
        driven = state(
            verify=VerifyState(outcome="driven", tested_head=HEAD, criteria=[CRITERION])
        )
        run = stage(Forge(heads=[pr(MOVED)]))
        self.assertEqual(verify.drive(driven, run), {"stop": ""})
        posted = verify.post(driven, run)
        self.assertEqual((posted["stop"], posted["verify"].stale), ("head_moved", True))
        self.assertIn("stale", run.forge.posted[0])

    def test_verify_and_implement_read_the_criteria_list(self):
        """Each worker's brief carries the slice's criteria, each with its proof, in the slice's order."""
        criteria = [
            {"text": "The page lists items.", "proof": {"kind": "test"}},
            {
                "text": "The list survives a reload.",
                "proof": {"kind": "drive", "not_drivable": "No browser in CI."},
            },
        ]
        slice_ = {
            "title": "List items",
            "stateful": False,
            "criteria": criteria,
            "non_goals": [],
            "removed_tests": [],
            "files": [],
        }
        for node in ("verify", "implement"):
            with self.subTest(node=node):
                prompt = assignment(
                    node, state(plan=PlanState(slice=slice_)), "Drive.", None
                )
                delivered = json.loads(
                    prompt.partition("\n\nDelivery state:\n")[2].partition("\n")[0]
                )
                self.assertEqual(delivered["plan"]["slice"]["criteria"], criteria)

    def test_stateful_slice_uses_criterion_text_without_the_display_chart(self):
        last = {**DRIVEN["criteria"][0], "text": "The list survives a reload."}
        chart = "```mermaid\nstateDiagram-v2\n    Loaded --> Reloaded: reload\n```"
        criteria = [*DRIVEN["criteria"], last]
        saved = [*DRIVEN["criteria"], {**last, "text": f"{last['text']}\n\n{chart}"}]
        slice_ = {
            **DRIVEN,
            "kind": "feature",
            "stateful": True,
            "criteria": saved,
            "depends_on": [],
        }
        plan = PlanState(slice=slice_)
        expected = [(criterion["text"], criterion) for criterion in criteria]
        self.assertEqual(plan.build_criteria(), expected)

        script = ScriptHandler(slice=slice_)

        def handler(node, model, state, instruction):
            outcome = script(node, model, state, instruction)
            if node == "verify":
                prompt = assignment(node, state, instruction, None)
                delivered = json.loads(prompt.split("\n\nDelivery state:\n")[1])
                self.assertEqual(delivered["plan"]["slice"]["criteria"], criteria)
                outcome.output["criteria"] = [
                    {**CRITERION, "criterion": item["text"], "result": "passed"}
                    for item in delivered["plan"]["slice"]["criteria"]
                ]
            return outcome

        result = walk(handler, slice=None)
        self.assertEqual(result["stop"], "merge_pending", result.get("halt_detail"))
        self.assertEqual(result["plan"].slice["criteria"], saved)
        self.assertEqual(result["verify"].outcome, "posted")
        self.assertEqual(
            [item["criterion"] for item in result["verify"].criteria],
            [label for label, _ in expected],
        )

    def test_unknown_criterion_labels_are_rejected(self):
        label = CRITERION["criterion"]
        for unknown in (f"Criterion 1: {label}", "Items are listed on the page."):
            with self.subTest(unknown=unknown):
                output = VerifyOutput(
                    tested_head=HEAD, criteria=[{**CRITERION, "criterion": unknown}]
                )
                with self.assertRaises(InvalidOutput) as error:
                    STAGES["verify"].accept(output, Acceptance(state()))
                self.assertIn(json.dumps(unknown), str(error.exception))
                self.assertIn(json.dumps(label), str(error.exception))

    def test_dispatch_repairs_a_prefixed_criterion_label_in_the_same_session(self):
        script = ScriptHandler()
        label = CRITERION["criterion"]
        unknown = f"Criterion 1: {label}"
        turns = []

        def handler(node, model, state, instruction):
            outcome = script(node, model, state, instruction)
            if node == "verify":
                turns.append(state["dispatch_plan"])
                if len(turns) == 1:
                    outcome.output["criteria"][0]["criterion"] = unknown
                return replace(
                    outcome, session_id=SCRIPTED_SESSION_ID, totals=SCRIPTED_TOTALS
                )
            return outcome

        result = walk(handler, slice=DRIVEN)
        self.assertEqual(result["stop"], "merge_pending", result.get("halt_detail"))
        first, repair = turns
        self.assertIsNone(first.get("resume"))
        self.assertEqual(repair["resume"]["id"], SCRIPTED_SESSION_ID)
        self.assertIn(json.dumps(unknown), repair["repair"])
        self.assertIn(json.dumps(label), repair["repair"])
        self.assertEqual(result["verify"].outcome, "posted")
        self.assertEqual(result["verify"].criteria[0]["criterion"], label)

    def test_vf2_dispatch_accepts_valid_labels_when_a_drivable_criterion_is_omitted(
        self,
    ):
        omitted = {**DRIVEN["criteria"][0], "text": "The list survives a reload."}
        slice_ = {**DRIVEN, "criteria": [*DRIVEN["criteria"], omitted]}
        script = ScriptHandler()

        def handler(node, model, state, instruction):
            outcome = script(node, model, state, instruction)
            if node == "verify":
                outcome.output["criteria"].pop()
            return outcome

        result = walk(handler, slice=slice_)
        self.assertEqual(
            result["stop"], "criterion_unverified", result.get("halt_detail")
        )
        self.assertEqual(result["verify"].outcome, "posted")
        self.assertIn(
            f"{omitted['text']}: the verifier reported no result for it.",
            result["halt_detail"],
        )
        self.assertNotIn("review", [call["node"] for call in script.calls])

    def test_verify_prompt_keeps_the_current_batch_proof_and_drops_planning_history(
        self,
    ):
        removed = '["tests/test_items.py", [], "test_items", "test_old_case"]'
        unrelated = (
            '["tests/test_elsewhere.py", [], "test_elsewhere", "test_unrelated"]'
        )
        result = {"passed": 1, "failed": 0, "skipped": 0}
        planned = [
            {
                **DRIVEN,
                "kind": "feature",
                "files": ["items.py"],
                "removed_tests": [{"test": removed, "reason": "Replaced."}],
            },
            {
                **DRIVEN,
                "kind": "feature",
                "title": "Keep the item",
                "files": ["store.py"],
            },
        ]
        assumption = {
            "fact": "The related service stores items.",
            "citation": {"repository": "a/engine", "path": "items.py"},
        }
        related = RelatedCheckout(
            repository="a/engine", commit="d" * 40, checkout="/pinned/engine"
        )
        target = state(
            run=RunState(
                repo="a/items",
                issue=8,
                base_sha="a" * 40,
                request="Show and store items.",
                workspace="/checkout",
            ),
            plan=PlanState(
                spec="Prior draft rationale.",
                assumptions=[assumption],
                batch_issues=[21, 22],
                slices=planned,
                rejected_revisions=["Old rejected revision"],
            ),
            checks=ChecksState(
                check="make check",
                verified_head=HEAD,
                verify_skill=SKILL,
                verify="pass",
                check_exit_code=0,
                acceptance_tests=["tests/test_items.py"],
                test_report=["junit.xml"],
                base_tests={removed: result, unrelated: result},
            ),
            work=WorkState(branch="8-items", published_head=HEAD, attempt_head=MOVED),
            related=[related],
        )
        workspace = MagicMock()
        workspace.changed_files.return_value = {"items.py"}
        workspace.tracked_path.side_effect = ["absent", "file"]
        workspace.tracked_file.return_value = None
        keep = Path("/attempt")
        instruction = (
            stage_text("verify")
            + STAGES["verify"].prepare(target, workspace, Forge()).instruction
        )
        prompt = assignment("verify", target, instruction, keep)
        delivered = json.loads(prompt.split("Delivery state:\n")[1])
        self.assertEqual(
            delivered["run"],
            {
                "repo": "a/items",
                "issue": 8,
                "base_sha": "a" * 40,
                "request": "Show and store items.",
                "workspace": "/checkout",
            },
        )
        self.assertEqual(
            delivered["plan"],
            {"slices": planned, "assumptions": [assumption], "batch_issues": [21, 22]},
        )
        self.assertEqual(
            delivered["work"], {"branch": "8-items", "published_head": HEAD}
        )
        self.assertEqual(
            delivered["checks"],
            {
                "check": "make check",
                "verified_head": HEAD,
                "verify_skill": SKILL,
                "verify": "pass",
                "check_exit_code": 0,
                "acceptance_tests": ["tests/test_items.py"],
                "test_report": ["junit.xml"],
                "base_tests": {removed: result},
            },
        )
        self.assertIn(
            "When `checks.verified_head` matches the published head and `checks.check_exit_code` is `0`, "
            "Foreman already ran and passed the full repository check (`checks.check`) at this exact head. "
            "Skip repeating that command.",
            " ".join(prompt.split()),
        )
        for fact in (
            f"Published head verified by Foreman: {HEAD}",
            f"candidate base {'a' * 40}",
            '"items.py": {"base": "absent", "head": "file"}',
            f"{related.repository} at {related.commit}: {related.checkout}",
            "Attempt scratch: /attempt/scratch",
        ):
            self.assertIn(fact, prompt)
        for old in (
            "Prior draft rationale.",
            "Old rejected revision",
            "test_unrelated",
            MOVED,
            "replay the pinned synthetic fixture",
        ):
            self.assertNotIn(old, prompt)
        self.assertIn(unrelated, target["checks"].base_tests)

    def test_vf6_a_contract_criterion_is_driven_against_the_related_service_and_its_capture_is_posted(
        self,
    ):
        """VF6: the verifier gets the assumptions, the contract criterion and each related service started from its pinned
        checkout. A wrong plan's contract criterion fails in the drive, and the posted evidence names the capture of the call."""
        assumption = {
            "fact": "The engine serves a deal at /api/deals/{id}.",
            "citation": {"repository": "org/engine", "path": "routes/deals.py"},
        }
        criterion = {
            "text": "The deal page shows the engine's deal.",
            "proof": {
                "kind": "contract",
                "repository": "org/engine",
                "assumption": assumption["fact"],
            },
        }
        slice_ = {
            "title": "Show a deal",
            "stateful": False,
            "criteria": [criterion],
            "non_goals": [],
            "removed_tests": [],
            "files": [],
        }
        related = RelatedCheckout(
            repository="org/engine",
            commit="e" * 40,
            checkout="/state/foreman/runs/a/b/8.related/org/engine",
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".foreman").mkdir()
            (root / ".foreman/contract.yaml").write_text(
                f"check: 'true'\nverify_skill: {SKILL}\ntest_report: junit.xml\nimage: node:22\nsetup: []\nsecrets: []\n"
                "start: {command: 'true', health: 'true', timeout_seconds: 60}\n"
                "production_check: {command: 'true', not_deployed_exit: 3, timeout_seconds: 60}\n"
                "mutation: {command: cat, sample_cap: 1}\n"
                "related_repositories: [{repository: org/engine, start: 'npm run serve', health: 'true', timeout_seconds: 60}]\n"
            )
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=T",
                    "-c",
                    "user.email=t@example.test",
                    "commit",
                    "-qm",
                    "c",
                ],
                cwd=root,
                check=True,
            )
            workspace = LiveWorkspace(root)
            head = workspace.inspect().head
            driving = state(
                str(root),
                run=RunState(base_sha=head),
                work=WorkState(published_head=head),
                related=[related],
                plan=PlanState(slice=slice_, assumptions=[assumption]),
            )
            context = STAGES["verify"].prepare(driving, workspace, Forge()).instruction
        instruction = " ".join((stage_text("verify") + context).split())
        for text in (
            "the plan's assumptions and the related services the contract starts",
            "A contract criterion calls the related repository's real service started from its pinned checkout, or its "
            "recorded contract at that commit, never a mock.",
            f"org/engine at {'e' * 40}: {related.checkout}, started with: npm run serve",
        ):
            self.assertIn(text, instruction)
        prompt = assignment("verify", driving, "Drive.", None)
        delivered = json.loads(
            prompt.partition("\n\nDelivery state:\n")[2].partition("\n")[0]
        )
        self.assertEqual(
            (delivered["plan"]["assumptions"], delivered["plan"]["slice"]["criteria"]),
            ([assumption], [criterion]),
        )
        called = {
            "criterion": criterion["text"],
            "result": "failed",
            "evidence": "captures/engine-deal-call.har",
            "observation": "GET /api/deals/7 on the engine started from its pinned checkout returned 404.",
        }
        run = stage(
            applied={
                "verify": VerifyState(
                    outcome="driven", tested_head=HEAD, criteria=[called]
                )
            }
        )
        with checkout(SKILL) as root, patch.object(verify, "DISPATCH"):
            run.workspace.root = root
            driven = verify.drive(state(root), run)
            verify.post(state(root, verify=driven["verify"]), run)
        (body,) = run.forge.posted
        self.assertIn(
            f"- failed: {criterion['text']}\n  Observed: {called['observation']}\n  Evidence: {called['evidence']}",
            body,
        )

    def test_acceptance_binds_the_published_head_and_answers_reject_verify(self):
        output = VerifyOutput(tested_head=MOVED, criteria=[CRITERION])
        with self.assertRaises(InvalidOutput):
            STAGES["verify"].accept(output, Acceptance(state(), "claude-opus-5-5-high"))
        with self.assertRaises(ValidationError):
            TypeAdapter(HumanAnswer).validate_python(
                {"stage": "verify", "question": "Which?", "answer": "This."}
            )
        with self.assertRaises(ValidationError):
            VerifyState(criteria=[{**CRITERION, "extra": "field"}])

    def test_a_resumed_drive_posts_the_evidence_it_reached(self):
        with (
            checkout(".claude/skills/verify-web/SKILL.md") as root,
            patch.object(verify, "DISPATCH") as dispatch,
        ):
            update = verify.drive(
                state(
                    root,
                    verify=VerifyState(
                        outcome="driven", tested_head=HEAD, criteria=[CRITERION]
                    ),
                ),
                stage(),
            )
        self.assertEqual(update, {"stop": ""})
        dispatch.invoke.assert_not_called()

    def test_a_stop_posted_while_verify_was_halted_ends_the_resumed_stage_cancelled(
        self,
    ):
        """The stop read runs before drive's resume short-circuit, so a resumed driven stage posts nothing and calls no worker."""
        forge, apply = Forge(human=["foreman stop\nNot needed now."]), MagicMock()
        run = StageRun(
            workspace=Workspace(),
            forge=forge,
            check_log=None,
            max_rounds=3,
            start=StartSettings(
                human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
            ),
            dispatch=MagicMock(),
            apply=apply,
        )
        with (
            checkout(".claude/skills/verify-web/SKILL.md") as root,
            patch.object(verify, "DISPATCH") as dispatch,
        ):
            ended = verify.compile_stage(run).invoke(
                state(
                    root,
                    verify=VerifyState(
                        outcome="driven", tested_head=HEAD, criteria=[CRITERION]
                    ),
                )
            )
        self.assertEqual(
            (ended["stop"], ended.get("halt"), ended["steps"]),
            ("cancelled", None, ["verify.drive"]),
        )
        self.assertEqual(forge.closes, [("a/b", 7, CANCELLATION)])
        self.assertEqual(forge.posted, [])
        dispatch.invoke.assert_not_called()
        apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class LargePlanVerifyTest(unittest.TestCase):
    def test_multi_lane_posts_sealed_report_before_failed_criterion_or_moved_head(self):
        report = ReplayReport(
            identity=ReplayIdentity(
                admission="run-1",
                head=HEAD,
                trace="trace",
                fixture="fixture",
                starting_state="start",
                mode="diagnostic",
            ),
            observations=[
                Observation(
                    row=("implement", "prepare", 1),
                    inputs={"large_input": "z" * 100_000},
                    result="observed",
                    saved_fields={},
                    effects={},
                    next_step=None,
                    causes={},
                )
            ],
            failures=[],
            stand_ins=[],
            unexercised=[("implement", "lane_wave", 1)],
            final_result="stopped early",
            expected_final_result="complete",
        )
        sealed = SealedReplay(
            digest=spec_digest(report.model_dump(mode="json")), report=report
        )
        audit = {
            "criterion": LARGE_PLAN_TRACE,
            "result": "unverified",
            "observation": "stopped early",
            "evidence": f"Foreman replay seal {sealed.digest}.",
        }
        saved = VerifyState(
            outcome="driven",
            tested_head=HEAD,
            criteria=[{**CRITERION, "evidence": "long evidence " * 6000}, audit],
            synthetic={
                "report": sealed.report.identity.filename,
                "digest": sealed.digest,
            },
        )
        for observed, expected in ((HEAD, "failed"), (MOVED, verify.HEAD_MOVED)):
            with self.subTest(observed=observed):
                forge = Forge(heads=[pr(head=observed)])
                with patch("foreman.verify_evidence.saved_replay", return_value=sealed):
                    posted = verify.post(
                        state(lane_build=LaneBuild(), verify=saved), stage(forge=forge)
                    )
                self.assertEqual(posted["stop"], expected)
                self.assertEqual(posted["verify"].stale, observed == MOVED)
                self.assertEqual(
                    posted["checks"].verify_failures, int(observed == HEAD)
                )
                self.assertIn("stopped early", forge.posted[0])
                self.assertIn(f"Foreman replay seal {sealed.digest}.", forge.posted[0])
                self.assertIn("Sealed replay report", forge.posted[0])
                self.assertLess(len(forge.posted[0].encode()), 65_536)
                self.assertTrue(
                    sealed.digest in forge.posted[0],
                    "The posted receipt lost its seal.",
                )
                self.assertTrue(
                    sealed.report.identity.filename in forge.posted[0],
                    "The posted receipt lost its filename.",
                )
                self.assertFalse(
                    "large_input" in forge.posted[0],
                    "The durable report was copied into the comment.",
                )

    def test_review_requires_dispositions_for_unexercised_rows_and_terminal_mismatch(
        self,
    ):
        report = ReplayReport(
            identity=ReplayIdentity(
                admission="run-1",
                head=HEAD,
                trace="trace",
                fixture="fixture",
                starting_state="start",
                mode="diagnostic",
            ),
            observations=[],
            failures=[],
            stand_ins=[],
            unexercised=[("implement", "lane_wave", 1)],
            final_result="stopped early",
            expected_final_result="complete",
        )
        sealed = SealedReplay(
            digest=spec_digest(report.model_dump(mode="json")), report=report
        )
        current = state(
            lane_build=LaneBuild(), dispatch_plan={"target": pr().model_dump()}
        )
        with patch("foreman.stages.saved_replay", return_value=sealed, create=True):
            with self.assertRaisesRegex(InvalidOutput, "Missing: replay-1, replay-2"):
                STAGES["review"].accept(
                    ReviewOutput(findings=[], human_question=None),
                    Acceptance(current, workspace=Workspace()),
                )

    def test_diagnostic_trace_is_posted_and_cannot_replace_a_criterion(self):
        target = state()
        target["run"] = target["run"].model_copy(
            update={"request": f"Batch\n\nlarge plan {'d' * 40} plan.yaml"}
        )
        trace = {
            "criterion": LARGE_PLAN_TRACE,
            "result": "unverified",
            "observation": "First: injected fault",
            "evidence": "Later rows evaluated after a stand-in; dependency release was inert.",
        }
        for criteria, expected in (
            ([trace, {**CRITERION, "result": "passed"}], "posted"),
            ([trace], "criterion_unverified"),
        ):
            with self.subTest(expected=expected):
                forge = Forge()
                update = verify.post(
                    {
                        **target,
                        "verify": VerifyState(
                            outcome="driven", tested_head=HEAD, criteria=criteria
                        ),
                    },
                    stage(forge=forge),
                )
                self.assertEqual(update["stop"], expected)
                self.assertEqual(update["verify"].tested_head, HEAD)
                self.assertIn("dependency release was inert", repr(forge.posted))
