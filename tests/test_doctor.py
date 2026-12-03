"""Doctor's quick requirements, its command, and admission reading the contract at the pinned base (target.yaml target_contract, doctor)."""

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import unittest.mock
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import httpx
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from langgraph.checkpoint.sqlite import SqliteSaver

from foreman.check_output import CheckEvidence
from foreman.cli import SETUP_PAGE, main, setup_page
from foreman.contract import CONTRACT_PATH, ContractError, parse_contract
from foreman.credentials import (
    CredentialFailure,
    NotInstalled,
    Subscription,
    Unanswered,
)
from foreman.delivery import LiveRun
from foreman.doctor import (
    CHECK,
    EVENTS,
    MUTATION,
    PRODUCTION,
    QUICK,
    RELATED,
    REQUIREMENTS,
    SETUP,
    WRITE_ACCESS,
    GreenChecks,
    NotReady,
    ReadFailed,
    contract,
    repository,
)
from foreman.doctor import FULL as FULL_CHECK
from foreman.doctor import START as APP_START
from foreman.dry_run import ScriptHandler
from foreman.github import ForgeError, LiveForge
from foreman.outcomes import Halt
from foreman.runner import issue_thread, run_live_delivery, saved_workspace
from foreman.state import ChecksState, PlanState, ReviewState, RunState, StartSettings
from foreman.steps import triage
from foreman.workspace import DetachedContainer, LiveWorkspace
from github_transport_fixture import patch_github
from publication_fixture import PROOF_LAUNCHER, PROOF_SCRIPT, SUBSCRIBED, proof_command
from skill_fixture import fixture_skills
from test_runner import FakeGitHub, FakeWorkspace
from tests import unittest

SKILL = ".claude/skills/verify-web/SKILL.md"
START = "start: {command: npm start, health: curl -sf localhost:3000, timeout_seconds: 60}\n"
PRODUCTION_CHECK = (
    "production_check: {command: 'true', not_deployed_exit: 3, timeout_seconds: 60}\n"
)
MINIMAL = (
    f"check: npm run check\nverify_skill: {SKILL}\ntest_report: reports/junit.xml\nimage: node:22\nsetup: []\nsecrets: []\n"
    f"mutation: {{command: npx stryker run, sample_cap: 20}}\n{PRODUCTION_CHECK}{START}"
)
# A related repository's health command that answers at once.
HEALTHY = {"health": "true", "timeout_seconds": 60}
# The contract without its start, for a case that writes its own.
STARTLESS = MINIMAL.removesuffix(START)
# A contract whose full part runs on the host through the container double: setup writes a file with the test value, the
# check reads it, the check's test report is in place, and the app's start writes the file its health command waits for.
HOST_CONTRACT = f"""check: 'test "$(cat built)" = "$TOKEN" && echo "<testsuite/>" > reports/junit.xml'
verify_skill: {SKILL}
test_report: reports/junit.xml
image: node:22
setup: ['printf %s "$TOKEN" > built', 'mkdir -p reports && touch reports/junit.xml']
secrets: [TOKEN]
start: {{command: sleep 1 && touch started, health: test -f started, timeout_seconds: 30}}
production_check: {{command: 'test "$1" = "$(git rev-parse HEAD)"', not_deployed_exit: 3, timeout_seconds: 60}}
mutation: {{command: 'cat >/dev/null', sample_cap: 1}}
"""
FULL = f"""check: npm run check
check_timeout_seconds: 3600
verify_skill: {SKILL}
test_report: [reports/unit.xml, reports/e2e.xml]
image: node:22
setup: [npm ci]
network: run
start: {{command: npm start, health: curl -sf localhost:3000, timeout_seconds: 60}}
related_repositories:
  - {{repository: Example/Api, start: npm start, health: curl -sf localhost:4000, timeout_seconds: 60}}
secrets: [DATABASE_URL, AUTH0_SECRET]
mutation: {{command: npx stryker run, sample_cap: 20}}
production_check: {{command: ./confirm.sh, not_deployed_exit: 3, timeout_seconds: 900}}
"""


def ready_contract(text):
    terms = yaml.safe_load(text)
    terms["check"] = proof_command(terms["check"])
    for field in ("mutation", "production_check"):
        terms[field]["command"] = proof_command(terms[field]["command"])
    return yaml.safe_dump(terms)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.test", *args],
        cwd=root,
        capture_output=True,
        check=True,
        text=True,
    ).stdout.strip()


def commit(root: Path, files: dict[str, str]) -> str:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c", "--allow-empty")
    return git(root, "rev-parse", "HEAD")


class Pinned(LiveWorkspace):
    """A real checkout whose base is a local commit, so admission needs no remote. Everything else is real Git."""

    def __init__(self, root: Path, base: str, **directories: Path):
        super().__init__(root, **directories)
        self.base, self.calls = base, []

    def validate_origin(self, repo):
        pass

    def pin_base(self, base, *, observe=None):
        self.calls.append("pin_base")
        return self.base

    def tracked_file(self, base, path):
        self.calls.append(("tracked_file", base, path))
        return super().tracked_file(base, path)


def admit(workspace):
    github = FakeGitHub(labels=["Ready"])
    run = MagicMock(forge=github, workspace=workspace)
    state = {
        "run": RunState(repo="Example/Engine", issue=8),
        "start": StartSettings(
            human_login="fixture-owner", max_tokens=100, max_budget_usd="3"
        ),
        "plan": PlanState(),
        "checks": ChecksState(),
        "review": ReviewState(),
        "steps": [],
    }
    return triage.admit(state, run)


class ContractTest(unittest.TestCase):
    def test_a_full_contract_parses_each_field_with_its_drawn_type(self):
        contract = parse_contract(FULL.encode())
        self.assertEqual(
            (
                contract.check,
                contract.check_timeout_seconds,
                contract.verify_skill,
                contract.network,
            ),
            ("npm run check", 3600, SKILL, "run"),
        )
        self.assertEqual((contract.image, contract.setup), ("node:22", ["npm ci"]))
        self.assertEqual(contract.test_report, ["reports/unit.xml", "reports/e2e.xml"])
        self.assertEqual(
            (contract.related_repositories[0].repository, contract.secrets),
            ("Example/Api", ["DATABASE_URL", "AUTH0_SECRET"]),
        )
        self.assertEqual(
            (
                contract.start and contract.start.timeout_seconds,
                contract.mutation.sample_cap,
                contract.production_check
                and contract.production_check.not_deployed_exit,
            ),
            (60, 20, 3),
        )

    def test_a_related_repository_is_owner_and_name_in_github_name_characters(self):
        for name in (
            "Example/Api",
            "bookout-labs/foreman-smoke.npm",
            "Owner_1/.github",
        ):
            with self.subTest(name=name):
                contract = parse_contract(
                    (
                        MINIMAL
                        + f"related_repositories: [{{repository: {name}, start: a, health: b, timeout_seconds: 1}}]\n"
                    ).encode()
                )
                self.assertEqual(contract.related_repositories[0].repository, name)

    def test_check_verify_skill_test_report_image_setup_secrets_production_check_and_mutation_are_required(
        self,
    ):
        contract = parse_contract(MINIMAL.encode())
        # A field with a default stays optional: network and the check's time limit.
        self.assertEqual(
            (
                contract.check_timeout_seconds,
                contract.network,
                contract.related_repositories,
            ),
            (1800, "setup", []),
        )
        # implement.tests reads the report, so test_report is required from S18 (target_contract.field_rollout).
        self.assertEqual(
            (contract.test_report, contract.reports),
            ("reports/junit.xml", ["reports/junit.xml"]),
        )
        # Implement's mutate step runs the mutation command, so mutation is required from S22.
        self.assertEqual(
            (contract.mutation.command, contract.mutation.sample_cap),
            ("npx stryker run", 20),
        )
        # A repository with no app names no start.
        self.assertIsNone(parse_contract(STARTLESS.encode()).start)
        for field in (
            "test_report",
            "image",
            "setup",
            "secrets",
            "production_check",
            "mutation",
        ):
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ContractError, f"^{field}: Field required$"),
            ):
                parse_contract(
                    "".join(
                        line
                        for line in MINIMAL.splitlines(keepends=True)
                        if not line.startswith(field)
                    ).encode()
                )

    def test_each_refinement_names_its_field(self):
        cases = {
            "check: ''\nverify_skill: a.md\n": "check",
            f"verify_skill: {SKILL}\n": "check",
            "check: x\n": "verify_skill",
            "check: 7\nverify_skill: a.md\n": "check",
            "check: x\nverify_skill: /abs/SKILL.md\n": "verify_skill",
            "check: x\nverify_skill: ../SKILL.md\n": "verify_skill",
            "check: x\nverify_skill: a//SKILL.md\n": "verify_skill",
            MINIMAL + "check_timeout_seconds: 0\n": "check_timeout_seconds",
            MINIMAL + "check_timeout_seconds: '600'\n": "check_timeout_seconds",
            MINIMAL.replace(
                "test_report: reports/junit.xml", "test_report: /tmp/report.xml"
            ): "test_report",
            MINIMAL.replace(
                "test_report: reports/junit.xml", "test_report: [../report.xml]"
            ): "test_report",
            MINIMAL.replace(
                "test_report: reports/junit.xml", "test_report: []"
            ): "test_report",
            MINIMAL.replace(
                "test_report: reports/junit.xml", "test_report: '   '"
            ): "test_report",
            "check: x\nverify_skill: ' '\n": "verify_skill",
            MINIMAL.replace("image: node:22", "image: [node]"): "image",
            MINIMAL.replace("setup: []", "setup: npm ci"): "setup",
            MINIMAL + "network: always\n": "network",
            STARTLESS + "start: {command: a, health: b}\n": "start.timeout_seconds",
            STARTLESS
            + "start: {command: a, health: b, timeout_seconds: '60'}\n": "start.timeout_seconds",
            MINIMAL
            + "related_repositories: [{repository: noslash, start: a}]\n": "related_repositories.0.repository",
            MINIMAL
            + "related_repositories: [{repository: ../.., start: a}]\n": "related_repositories.0.repository",
            MINIMAL
            + "related_repositories: [{repository: ./., start: a}]\n": "related_repositories.0.repository",
            MINIMAL
            + "related_repositories: [{repository: Owner/.., start: a}]\n": "related_repositories.0.repository",
            MINIMAL
            + "related_repositories: [{repository: Ówner/name, start: a}]\n": "related_repositories.0.repository",
            MINIMAL
            + "related_repositories: [{repository: A/B, start: a, health: b, timeout_seconds: 1, commit: abc}]\n": "related_repositories.0.commit",
            MINIMAL
            + "related_repositories: [{repository: A/B, start: a, health: b, timeout_seconds: 1, sha: abc}]\n": "related_repositories.0.sha",
            MINIMAL.replace("secrets: []", "secrets: [database_url]"): "secrets.0",
            MINIMAL.replace("secrets: []", "secrets: [1DB]"): "secrets.0",
            MINIMAL.replace("sample_cap: 20", "sample_cap: 0"): "mutation.sample_cap",
            MINIMAL.replace(
                "not_deployed_exit: 3", "not_deployed_exit: 0"
            ): "production_check.not_deployed_exit",
            MINIMAL.replace(
                "not_deployed_exit: 3", "not_deployed_exit: 256"
            ): "production_check.not_deployed_exit",
            MINIMAL + "deploy: now\n": "deploy",
            MINIMAL + "check: again\n": "duplicate key 'check'",
            # A merge key would fold keys in past the strict model and the duplicate check.
            MINIMAL + "<<: {check: c}\n": "merge key '<<'",
            STARTLESS
            + "start: {<<: {command: a}, health: b, timeout_seconds: 1}\n": "merge key '<<'",
            MINIMAL + "? [a]\n: b\n": "not a scalar",
            # A !!map tag on a sequence or a scalar is not a mapping.
            STARTLESS + "start: !!map [1, 2]\n": "is not a mapping",
            "!!map foo\n": "is not a mapping",
            "- check\n": "the file",
            "check: [unclosed\n": "YAML",
        }
        for text, named in cases.items():
            with self.subTest(text=text), self.assertRaises(ContractError) as raised:
                parse_contract(text.encode())
            self.assertIn(named, str(raised.exception))


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        git(self.root, "init", "-q")

    def test_admission_reads_the_contract_at_the_pinned_base_whatever_the_branch_says(
        self,
    ):
        base = commit(
            self.root,
            {
                CONTRACT_PATH: ready_contract(
                    MINIMAL.replace("npm run check", "check-a")
                ),
                PROOF_LAUNCHER: PROOF_SCRIPT,
                SKILL: "# Verify\n",
            },
        )
        git(self.root, "switch", "-qc", "8-items")
        commit(self.root, {CONTRACT_PATH: MINIMAL.replace("npm run check", "check-b")})
        workspace = Pinned(self.root, base)
        update = admit(workspace)
        self.assertNotIn("halt", update)
        self.assertEqual(
            update["checks"],
            ChecksState(
                check=proof_command("check-a"),
                verify_skill=SKILL,
                test_report=["reports/junit.xml"],
                mutation=proof_command("npx stryker run"),
                sample_cap=20,
            ),
        )
        self.assertEqual(update["run"].base_sha, base)
        # The contract is read after the base is pinned, at that base.
        self.assertEqual(
            workspace.calls[:2], ["pin_base", ("tracked_file", base, CONTRACT_PATH)]
        )

    def test_each_missing_requirement_stops_not_ready_with_its_fix_and_keeps_ready(
        self,
    ):
        cases = {
            "missing contract": (
                {SKILL: "# Verify\n"},
                f"the contract file {CONTRACT_PATH} is not a tracked file",
            ),
            "malformed contract": (
                {CONTRACT_PATH: f"verify_skill: {SKILL}\n", SKILL: "# Verify\n"},
                "check: Field required",
            ),
            "no verify skill": (
                {CONTRACT_PATH: MINIMAL},
                f"the verify skill {SKILL} that the contract names",
            ),
        }
        for name, (files, requirement) in cases.items():
            with self.subTest(name), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                git(root, "init", "-q")
                update = admit(Pinned(root, commit(root, files)))
                self.assertEqual(
                    (update["halt"], update["stop"]), (Halt.not_ready, Halt.not_ready)
                )
                self.assertIn(requirement, update["halt_detail"])
                self.assertIn("Fix: ", update["halt_detail"])
                self.assertTrue(
                    update["halt_detail"].endswith(
                        "Then remove and add the Ready label."
                    )
                )
                self.assertNotIn("checks", update)

    def test_an_untracked_or_symlinked_skill_is_not_ready(self):
        base = commit(self.root, {CONTRACT_PATH: MINIMAL, "real.md": "# Verify\n"})
        (self.root / SKILL).parent.mkdir(parents=True)
        (self.root / SKILL).symlink_to(self.root / "real.md")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "link")
        for pinned in (base, git(self.root, "rev-parse", "HEAD")):
            with (
                self.subTest(pinned=pinned),
                self.assertRaisesRegex(NotReady, "is not a tracked regular file"),
            ):
                contract(LiveWorkspace(self.root), pinned)

    def test_the_skill_requires_a_dedicated_directory_with_regular_files(self):
        terms = ready_contract(MINIMAL)
        base = commit(
            self.root,
            {
                CONTRACT_PATH: terms.replace(SKILL, "VERIFY.md"),
                "VERIFY.md": "# Verify\n",
            },
        )
        with self.assertRaisesRegex(NotReady, "dedicated directory"):
            contract(LiveWorkspace(self.root), base)
        commit(
            self.root,
            {CONTRACT_PATH: terms, SKILL: "# Verify\n", PROOF_LAUNCHER: PROOF_SCRIPT},
        )
        helper = (self.root / SKILL).parent / "linked.md"
        helper.symlink_to(self.root / "VERIFY.md")
        base = commit(self.root, {})
        with self.assertRaisesRegex(NotReady, "linked.md, a tracked symlink"):
            contract(LiveWorkspace(self.root), base)

    def test_doctor_names_each_bad_command_path_and_accepts_quoted_literal_scripts(
        self,
    ):
        valid = {
            "check": "python './.foreman/check files.py'",
            "mutation": {"command": "sh .foreman/run.sh", "sample_cap": 1},
            "production_check": {
                "command": 'sh .foreman/run.sh "$1"',
                "not_deployed_exit": 3,
                "timeout_seconds": 60,
            },
        }
        base = commit(
            self.root,
            {
                SKILL: "# Verify\n",
                PROOF_LAUNCHER: PROOF_SCRIPT,
                "check.sh": "",
                ".foreman/check files.py": "",
                CONTRACT_PATH: yaml.safe_dump({**yaml.safe_load(MINIMAL), **valid}),
            },
        )
        self.assertEqual(contract(LiveWorkspace(self.root), base).check, valid["check"])
        (self.root / ".foreman/link").symlink_to("run.sh")
        for field, command, hint in (
            ("check", "sh .foreman/run.sh && sh ./check.sh", "./check.sh"),
            ("mutation.command", "sh .foreman/link", ".foreman/link"),
            (
                "production_check.command",
                'sh "$LAUNCHER" "$1"',
                "no literal tracked script path",
            ),
            ("check", "sh '.foreman/run.sh", "invalid shell quoting"),
        ):
            with self.subTest(field=field, command=command):
                terms = yaml.safe_load(yaml.safe_dump(valid))
                key, separator, child = field.partition(".")
                if separator:
                    terms[key][child] = command
                else:
                    terms[key] = command
                base = commit(
                    self.root,
                    {
                        CONTRACT_PATH: yaml.safe_dump(
                            {**yaml.safe_load(MINIMAL), **terms}
                        )
                    },
                )
                with self.assertRaises(NotReady) as raised:
                    contract(LiveWorkspace(self.root), base)
                self.assertIn(field, str(raised.exception))
                self.assertIn(hint, str(raised.exception))
                self.assertIn(
                    "commit the script under .foreman/", str(raised.exception)
                )

    def test_the_tracked_file_reader_returns_content_only_for_a_tracked_regular_file(
        self,
    ):
        base = commit(self.root, {"a.txt": "one\n", "dir/b.txt": "two\n"})
        (self.root / "untracked.txt").write_text("x")
        workspace = LiveWorkspace(self.root)
        self.assertEqual(workspace.tracked_file(base, "a.txt"), b"one\n")
        for path in ("dir", "untracked.txt", "../a.txt", "/a.txt", "missing.txt"):
            with self.subTest(path=path):
                self.assertIsNone(workspace.tracked_file(base, path))


class NotReadyRunTest(unittest.TestCase):
    def test_the_status_names_the_requirement_before_the_checkpoint_goes_and_a_new_ready_admits_again(
        self,
    ):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        checkpoint, thread = root / "runs.sqlite3", issue_thread("Example/Engine", 8)
        github, workspace, events = FakeGitHub(), FakeWorkspace(root), []
        del workspace.base_files[CONTRACT_PATH]
        write, delete = github.upsert_comment, SqliteSaver.delete_thread

        def recorded_write(repo, number, text, facts, *, marker):
            events.append(("status", text))
            write(repo, number, text, facts, marker=marker)

        def recorded_delete(saver, thread_id):
            events.append(("delete", thread_id, saved_workspace(checkpoint, thread_id)))
            delete(saver, thread_id)

        github.upsert_comment = recorded_write
        dispatch = MagicMock(side_effect=AssertionError("not_ready makes no paid call"))
        with unittest.mock.patch.object(SqliteSaver, "delete_thread", recorded_delete):
            result = run_live_delivery(
                repo="Example/Engine",
                issue=8,
                checkpoint=checkpoint,
                dispatcher=dispatch,
                run=LiveRun(github, workspace, skills=fixture_skills),
            )
        self.assertEqual(
            (result["halt"], result["steps"]), (Halt.not_ready, ["triage.admit"])
        )
        (kind, text), deleted = events
        self.assertEqual(kind, "status")
        self.assertIn(
            "Foreman halted with not_ready. The target repository is not ready for Foreman.",
            text,
        )
        self.assertIn(f"the contract file {CONTRACT_PATH} is not a tracked file", text)
        self.assertIn("Then remove and add the Ready label.", text)
        # The checkpoint still existed when the status was written, and is gone after.
        self.assertEqual(deleted, ("delete", thread, str(root)))
        self.assertIsNone(saved_workspace(checkpoint, thread))
        # Before admission Foreman owns no label, so the issue keeps Ready.
        self.assertEqual(github.label_calls, [])
        dispatch.assert_not_called()
        # Once the requirement is supplied, the next Ready starts a fresh admission.
        workspace.base_files.update(
            {CONTRACT_PATH: ready_contract(MINIMAL).encode(), SKILL: b"# Verify\n"}
        )
        admitted = run_live_delivery(
            repo="Example/Engine",
            issue=8,
            checkpoint=checkpoint,
            dispatcher=ScriptHandler(triage="needs_human"),
            run=LiveRun(github, workspace, skills=fixture_skills),
        )
        self.assertEqual(
            (admitted["stop"], admitted["checks"].check),
            ("needs_human", proof_command("npm run check")),
        )


def remove(github: FakeGitHub, workspace: FakeWorkspace, requirement: str) -> None:
    """Take one quick requirement away from a ready repository."""
    match QUICK.index(requirement):
        case 0:
            github.installation = "not_installed"
        case 1:
            github.variables = lambda repo: {}
        case 2:
            github.permissions["fixture-owner"] = "read"
        case 3:
            github.repository_labels = set()
        case 4:
            github.queue_rule = False
        case 5:
            del workspace.base_files[CONTRACT_PATH]
        case 6:
            del workspace.base_files[SKILL]
        case 7:
            git(workspace.root, "rm", "--", PROOF_LAUNCHER)
            commit(workspace.root, {})


class QuickCheckTest(unittest.TestCase):
    """TR4: a scratch repository with each quick requirement removed in turn."""

    MISSING = (
        (
            "the GitHub App is not installed on Example/Engine",
            "install the Foreman GitHub App on Example/Engine's account",
        ),
        (
            "the FOREMAN_HUMAN_LOGIN repository variable is not set",
            "set FOREMAN_HUMAN_LOGIN to the GitHub login",
        ),
        (
            "the FOREMAN_HUMAN_LOGIN account fixture-owner cannot write to Example/Engine",
            "give fixture-owner write access to Example/Engine",
        ),
        (
            "Example/Engine has no Ready label",
            "create the Ready label in Example/Engine",
        ),
        (
            "no single merge queue rule applies to Example/Engine's base branch main",
            "add a ruleset that targets main in Example/Engine",
        ),
        (
            f"the contract file {CONTRACT_PATH} is not a tracked file",
            f"commit {CONTRACT_PATH} to the default branch",
        ),
        (
            f"the verify skill {SKILL} that the contract names is not a tracked regular file",
            "Commit the entry point and its helpers as regular files",
        ),
        (
            "check has no literal tracked script path",
            "commit the script under .foreman/",
        ),
    )

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_each_missing_requirement_is_named_with_its_fix_and_no_run_starts(self):
        for requirement, (missing, fix) in zip(QUICK, self.MISSING, strict=True):
            with self.subTest(requirement):
                checkpoint, thread = (
                    self.root / f"{QUICK.index(requirement)}.sqlite3",
                    issue_thread("Example/Engine", 8),
                )
                github, workspace = FakeGitHub(), FakeWorkspace(self.root)
                remove(github, workspace, requirement)
                dispatch = MagicMock(
                    side_effect=AssertionError("not_ready makes no paid call")
                )
                result = run_live_delivery(
                    repo="Example/Engine",
                    issue=8,
                    checkpoint=checkpoint,
                    dispatcher=dispatch,
                    run=LiveRun(github, workspace, skills=fixture_skills),
                )
                self.assertEqual(result["halt"], Halt.not_ready)
                self.assertEqual(
                    result.get("steps", []),
                    ["triage.admit"] if requirement in QUICK[-3:] else [],
                )
                self.assertIn(f"Not ready: {missing}", result["halt_detail"])
                self.assertIn(f"Fix: {fix}", result["halt_detail"])
                self.assertIn(
                    f"Not ready: {missing}", github.status[("Example/Engine", 8)]
                )
                dispatch.assert_not_called()
                self.assertIsNone(saved_workspace(checkpoint, thread))

    def test_each_event_subscription_the_app_lacks_is_named_with_the_permission_it_needs_and_no_run_starts(
        self,
    ):
        """TR4: the App's installation without each of its six event subscriptions in turn. Doctor names each missing event and
        the App permission GitHub delivers it under, and the start writes nothing but the status."""
        for event, permission in EVENTS.items():
            with self.subTest(event):
                github, workspace = FakeGitHub(), FakeWorkspace(self.root)
                github.subscription = SUBSCRIBED.model_copy(
                    update={"events": frozenset(EVENTS) - {event}}
                )
                checkpoint = self.root / f"{event}.sqlite3"
                dispatch = MagicMock(
                    side_effect=AssertionError("not_ready makes no paid call")
                )
                result = run_live_delivery(
                    repo="Example/Engine",
                    issue=8,
                    checkpoint=checkpoint,
                    dispatcher=dispatch,
                    run=LiveRun(github, workspace, skills=fixture_skills),
                )
                self.assertEqual(result["halt"], Halt.not_ready)
                self.assertIn(
                    f"Not ready: the GitHub App's installation on Example/Engine is not subscribed to {event}. "
                    f"Fix: in the Foreman GitHub App's settings, subscribe to {event} (permission {permission})",
                    result["halt_detail"],
                )
                self.assertEqual((github.variable_reads, github.label_calls), ([], []))
                dispatch.assert_not_called()
        github = FakeGitHub()
        github.subscription = SUBSCRIBED.model_copy(
            update={"events": frozenset({"issues"})}
        )
        with self.assertRaises(NotReady) as raised:
            repository(github, "Example/Engine")
        self.assertIn(
            "not subscribed to issue_comment, pull_request, pull_request_review, check_suite, status",
            str(raised.exception),
        )

    def test_each_event_whose_permission_the_app_holds_below_read_is_named_with_that_permission_and_no_run_starts(
        self,
    ):
        """The App subscribed to every event, with the permission each is delivered under absent or none in turn. Doctor names
        the events that permission carries and the permission at read, and the start writes nothing but the status. Write
        passes, as Foreman's own writes need it."""
        for grant in {grant.key: grant for grant in EVENTS.values()}.values():
            events = [event for event, needed in EVENTS.items() if needed == grant]
            for level in (None, "none"):
                with self.subTest(grant.key, level=level):
                    github, workspace = FakeGitHub(), FakeWorkspace(self.root)
                    permissions = {
                        key: value
                        for key, value in SUBSCRIBED.permissions.items()
                        if key != grant.key
                    }
                    github.subscription = SUBSCRIBED.model_copy(
                        update={
                            "permissions": permissions
                            | ({grant.key: level} if level else {})
                        }
                    )
                    checkpoint = self.root / f"{grant.key}-{level}.sqlite3"
                    dispatch = MagicMock(
                        side_effect=AssertionError("not_ready makes no paid call")
                    )
                    result = run_live_delivery(
                        repo="Example/Engine",
                        issue=8,
                        checkpoint=checkpoint,
                        dispatcher=dispatch,
                        run=LiveRun(github, workspace, skills=fixture_skills),
                    )
                    self.assertEqual(result["halt"], Halt.not_ready)
                    self.assertIn(
                        f"Not ready: the GitHub App's installation on Example/Engine cannot read {', '.join(events)}. "
                        "Fix: in the Foreman GitHub App's settings, grant "
                        + ", ".join(
                            f"{grant.name}: read for {event}" for event in events
                        ),
                        result["halt_detail"],
                    )
                    self.assertEqual(
                        (github.variable_reads, github.label_calls), ([], [])
                    )
                    dispatch.assert_not_called()
        github = FakeGitHub()
        github.subscription = SUBSCRIBED.model_copy(
            update={"permissions": {key: "write" for key in SUBSCRIBED.permissions}}
        )
        self.assertEqual(
            repository(github, "Example/Engine").human_login, "fixture-owner"
        )

    def test_the_app_events_and_permissions_are_read_from_its_installation_on_the_repository(
        self,
    ):
        key = self.root / "app.pem"
        key.write_bytes(
            rsa.generate_private_key(
                public_exponent=65537, key_size=2048
            ).private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        key.chmod(0o600)
        urls = []

        def respond(method, path, **kwargs):
            urls.append((method, path))
            return httpx.Response(
                200,
                json={
                    "id": 2,
                    "events": ["issues", "status"],
                    "permissions": {"issues": "write", "statuses": "read"},
                },
            )

        with (
            patch.dict(
                os.environ, {"FOREMAN_APP_ID": "1", "FOREMAN_APP_KEY_PATH": str(key)}
            ),
            patch("foreman.credentials.request", side_effect=respond),
        ):
            self.assertEqual(
                LiveForge().app_subscription("Example/Engine"),
                Subscription(
                    events=frozenset({"issues", "status"}),
                    permissions={"issues": "write", "statuses": "read"},
                ),
            )
        self.assertEqual(urls, [("GET", "repos/Example/Engine/installation")])
        with (
            patch(
                "foreman.github.credentials.subscription",
                side_effect=Unanswered("no answer"),
            ),
            self.assertRaises(ForgeError),
        ):
            LiveForge().app_subscription("Example/Engine")
        with (
            patch(
                "foreman.github.credentials.subscription",
                side_effect=CredentialFailure(
                    "App credentials: permission denied.", 403
                ),
            ),
            self.assertRaises(ForgeError) as refused,
        ):
            LiveForge().app_subscription("Example/Engine")
        self.assertEqual(refused.exception.status, 403)

    def test_github_answers_the_app_installation_and_a_failure_of_the_hosts_own_key_stays_a_credential_failure(
        self,
    ):
        answers = (
            ({"return_value": None}, "unconfigured"),
            ({"side_effect": NotInstalled("not installed")}, "not_installed"),
            ({"return_value": {"GH_TOKEN": "synthetic"}}, "installed"),
        )
        for effect, installation in answers:
            with (
                self.subTest(installation),
                patch("foreman.github.credentials.token", **effect),
            ):
                self.assertEqual(
                    LiveForge().app_installation("Example/Engine"), installation
                )
        # GitHub's answer to the token request keeps its status. No answer at all is a ForgeError without one.
        with (
            patch(
                "foreman.github.credentials.token",
                side_effect=CredentialFailure(
                    "App credentials: rate limit.", 403, rate_limited=True
                ),
            ),
            self.assertRaises(ForgeError) as answered,
        ):
            LiveForge().app_installation("Example/Engine")
        self.assertEqual(
            (answered.exception.status, answered.exception.answer),
            (403, "answered HTTP 403 for its rate limit"),
        )
        with (
            patch(
                "foreman.github.credentials.token", side_effect=Unanswered("no answer")
            ),
            self.assertRaises(ForgeError) as answered,
        ):
            LiveForge().app_installation("Example/Engine")
        self.assertEqual(answered.exception.answer, "gave no answer")
        with (
            patch(
                "foreman.github.credentials.token",
                side_effect=CredentialFailure(
                    "App key must have owner-only permissions."
                ),
            ),
            self.assertRaisesRegex(CredentialFailure, "owner-only"),
        ):
            LiveForge().app_installation("Example/Engine")
        github = FakeGitHub()
        github.installation = "unconfigured"
        with self.assertRaisesRegex(
            NotReady, "Fix: set FOREMAN_APP_ID on the Foreman host"
        ) as raised:
            repository(github, "Example/Engine")
        self.assertEqual(raised.exception.requirement, QUICK[0])

    def test_a_rate_limit_answer_preserves_the_http_status(self):
        github = FakeGitHub()
        with (
            patch("foreman.github.credentials.token", return_value="synthetic"),
            patch_github(
                return_value=subprocess.CompletedProcess(
                    [], 1, "", "GraphQL: API rate limit exceeded for installation ID 1"
                )
            ),
        ):
            failed = ForgeError("unread")
            try:
                LiveForge().default_branch("Example/Engine")
            except ForgeError as exc:
                failed = exc
        with (
            patch.object(github, "default_branch", side_effect=failed),
            self.assertRaises(ReadFailed) as raised,
        ):
            repository(github, "Example/Engine")
        self.assertEqual(
            str(raised.exception),
            "The read of Example/Engine's default branch, for the requirement \"a merge queue ruleset "
            'protects the base branch", failed because GitHub answered HTTP 403 for its rate limit.',
        )

    def test_a_stop_waiting_in_a_repository_that_is_not_ready_gives_not_ready_and_a_new_ready_starts_the_run(
        self,
    ):
        checkpoint = self.root / "runs.sqlite3"
        github, workspace = FakeGitHub(), FakeWorkspace(self.root)
        github.queue_rule = False
        github.ruling("foreman stop")
        run = LiveRun(github, workspace, skills=fixture_skills)
        refused = run_live_delivery(
            repo="Example/Engine",
            issue=8,
            checkpoint=checkpoint,
            run=run,
            dispatcher=MagicMock(
                side_effect=AssertionError("not_ready makes no paid call")
            ),
        )
        # Doctor's GitHub requirements come before the stop read, so the repository's state is what the issue shows.
        self.assertEqual(
            (refused["halt"], refused["stop"]), (Halt.not_ready, Halt.not_ready)
        )
        self.assertIn(
            "no single merge queue rule applies", github.status[("Example/Engine", 8)]
        )
        # The fix, then Ready removed and added again: the older stop no longer applies and the run starts.
        github.queue_rule = True
        github.ready_events.append(github.now())
        started = run_live_delivery(
            repo="Example/Engine",
            issue=8,
            checkpoint=checkpoint,
            run=run,
            dispatcher=ScriptHandler(triage="needs_human"),
        )
        self.assertEqual((started.get("halt"), started["stop"]), (None, "needs_human"))

    def test_the_command_prints_each_requirement_and_exits_non_zero_on_the_first_missing_one(
        self,
    ):
        git(self.root, "init", "-q")
        base = commit(
            self.root,
            {
                CONTRACT_PATH: ready_contract(HOST_CONTRACT),
                PROOF_LAUNCHER: PROOF_SCRIPT,
                SKILL: "# Verify\n",
            },
        )
        store = self.root / "runs.sqlite3"
        self.enterContext(
            patch.dict(os.environ, {"FOREMAN_TEST_TOKEN": "fixture-token"})
        )

        def doctor(github):
            with (
                patch(
                    "foreman.cli.LiveWorkspace", return_value=Pinned(self.root, base)
                ),
                contextlib.redirect_stdout(io.StringIO()) as out,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                code = main(
                    ["doctor", "--repo", "Example/Engine"],
                    checkpoint=store,
                    live_run=LiveRun(github, FakeWorkspace(self.root)),
                )
            return code, out.getvalue()

        self.assertEqual(
            doctor(FakeGitHub()),
            (
                0,
                "".join(f"ok {requirement}\n" for requirement in REQUIREMENTS)
                + "Example/Engine is ready\n",
            ),
        )
        github = FakeGitHub()
        github.queue_rule = False
        code, out = doctor(github)
        self.assertEqual(code, 1)
        self.assertEqual(
            out.splitlines(),
            [f"ok {requirement}" for requirement in QUICK[:4]]
            + [
                "Not ready: no single merge queue rule applies to Example/Engine's base branch main. "
                "Fix: add a ruleset that targets main in Example/Engine with one merge queue rule and a merge method."
            ],
        )
        # A read GitHub answers with a server error names the requirement and GitHub's answer, never a missing setting.
        github = FakeGitHub()
        with (
            patch.object(
                github, "has_label", side_effect=ForgeError("gh api failed", 502)
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = main(
                ["doctor", "--repo", "Example/Engine"],
                checkpoint=store,
                live_run=LiveRun(github, FakeWorkspace(self.root)),
            )
        self.assertEqual(
            (code, err.getvalue()),
            (
                1,
                "cannot check Example/Engine: The read of Example/Engine's Ready label, for the "
                'requirement "the Ready label exists", failed because GitHub answered HTTP 502.\n',
            ),
        )


class FullCheckTest(unittest.TestCase):
    """doctor.full: the command runs the quick part, then the full part at the default branch's head, and a pass records green."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = self.root / "runs.sqlite3"
        self.enterContext(
            patch.dict(os.environ, {"FOREMAN_TEST_TOKEN": "fixture-token"})
        )
        git(self.root, "init", "-q")

    def doctor(self, text, github=None):
        text = ready_contract(text)
        base = commit(
            self.root,
            {CONTRACT_PATH: text, PROOF_LAUNCHER: PROOF_SCRIPT, SKILL: "# Verify\n"},
        )
        workspace, self.github = Pinned(self.root, base), github or FakeGitHub()
        with (
            patch("foreman.cli.LiveWorkspace", return_value=workspace),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main(
                ["doctor", "--repo", "Example/Engine"],
                checkpoint=self.store,
                live_run=LiveRun(self.github, FakeWorkspace(self.root)),
            )
        with contextlib.closing(sqlite3.connect(self.store)) as connection:
            green = GreenChecks(connection).green(
                "Example/Engine", hashlib.sha256(text.encode()).hexdigest()
            )
        return code, out.getvalue().splitlines(), green, workspace.containers

    def test_a_pass_builds_the_image_runs_setup_with_the_test_values_the_check_and_the_app_and_records_green(
        self,
    ):
        code, lines, green, containers = self.doctor(HOST_CONTRACT)
        self.assertEqual(
            (code, lines),
            (
                0,
                [f"ok {requirement}" for requirement in REQUIREMENTS]
                + ["Example/Engine is ready"],
            ),
        )
        self.assertTrue(green)
        [(name, _)] = containers.created
        self.assertEqual(
            (containers.specs[name].image, containers.specs[name].secrets),
            ("node:22", {"TOKEN": "fixture-token"}),
        )
        self.assertEqual(
            [ran.command for ran in containers.setups(name)][:3],
            [
                'printf %s "$TOKEN" > built',
                "mkdir -p reports && touch reports/junit.xml",
                proof_command(parse_contract(HOST_CONTRACT.encode()).check),
            ],
        )
        # The mutation command ran on the default branch with an empty sample.
        self.assertIn(
            "{\n" + proof_command("cat >/dev/null") + "\n} </dev/null",
            [ran.command for ran in containers.ran],
        )
        # The health command was asked until the app's start wrote its file, and the container is gone.
        self.assertGreater(
            [ran.command for ran in containers.ran].count("test -f started"), 1
        )
        self.assertEqual(containers.stopped, [name])

    def test_a_contract_that_names_no_start_skips_the_start_requirement(self):
        """A repository with no app leaves start out, so doctor starts nothing and asks no health command."""
        text = "".join(
            line
            for line in HOST_CONTRACT.splitlines(keepends=True)
            if not line.startswith("start:")
        )
        code, lines, green, containers = self.doctor(text)
        self.assertEqual(
            (code, lines, green),
            (
                0,
                [f"ok {requirement}" for requirement in REQUIREMENTS]
                + ["Example/Engine is ready"],
                True,
            ),
        )
        self.assertNotIn("test -f started", [ran.command for ran in containers.ran])

    def test_a_failing_check_prints_its_output_before_the_readiness_summary(self):
        text = HOST_CONTRACT.replace(
            'test "$(cat built)" = "$TOKEN" && echo "<testsuite/>" > reports/junit.xml',
            "echo check standard-output; echo check standard-error >&2; exit 1",
        )
        code, lines, green, _ = self.doctor(text)
        self.assertEqual((code, green), (1, False))
        self.assertEqual(lines[:2], ["check standard-output", "check standard-error"])
        self.assertTrue(lines[-1].startswith("Not ready: the check "))

    def test_each_failed_full_requirement_is_named_with_its_fix_and_records_nothing(
        self,
    ):
        broken_check = HOST_CONTRACT.replace('= "$TOKEN"', "= other")
        check = parse_contract(ready_contract(broken_check).encode()).check
        mutation = proof_command("exit 6")
        production = proof_command('test "$1" = other')
        cases = {
            SETUP: (
                HOST_CONTRACT.replace("printf %s", "exit 4; printf %s"),
                "Not ready: Setup command 'exit 4; printf %s \"$TOKEN\" > built' exited with 4",
                f"Fix: correct the setup commands in {CONTRACT_PATH}",
            ),
            CHECK: (
                broken_check,
                f"Not ready: the check {check!r} exited with 1 on the default branch",
                f"Fix: make {check!r} pass on the default branch.",
            ),
            MUTATION: (
                HOST_CONTRACT.replace("'cat >/dev/null'", "'exit 6'"),
                f"Not ready: the mutation command {mutation!r} exited with 6 on the default branch",
                f"Fix: make {mutation!r} exit 0 for an empty list on the default branch.",
            ),
            APP_START: (
                HOST_CONTRACT.replace(
                    "timeout_seconds: 30", "timeout_seconds: 1"
                ).replace("touch started", "true"),
                "Not ready: the health command 'test -f started' did not answer within 1 seconds of 'sleep 1 && true'",
                "Fix: make 'sleep 1 && true' start the app so 'test -f started' exits 0 within start.timeout_seconds.",
            ),
            PRODUCTION: (
                HOST_CONTRACT.replace('"$(git rev-parse HEAD)"', "other"),
                f"Not ready: the production check {production!r} exited with 1 against the default branch head",
                f"Fix: make {production!r} exit 0 or 3 for the default branch head.",
            ),
        }
        for requirement, (text, missing, fix) in cases.items():
            with self.subTest(requirement):
                code, lines, green, containers = self.doctor(text)
                self.assertEqual((code, green), (1, False))
                passed = REQUIREMENTS.index(requirement)
                self.assertEqual(
                    lines[:passed], [f"ok {passed}" for passed in REQUIREMENTS[:passed]]
                )
                # A setup command's output follows its exit, so the report may run over several lines.
                self.assertTrue(lines[passed].startswith(missing), lines[passed])
                self.assertIn(fix, lines[-1])
                self.assertEqual(
                    containers.stopped, [name for name, _ in containers.created]
                )


class RelatedRepositoryCheckTest(unittest.TestCase):
    """S12b: doctor's full part checks out each related repository at its default-branch head and starts its service,
    naming the one that fails."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.target, self.home = self.root / "target", self.root / "home"
        origin, seed = self.root / "api.git", self.root / "api-seed"
        git(self.root, "init", "-q", "--bare", str(origin))
        git(self.root, "init", "-qb", "main", str(seed))
        (seed / "routes.txt").write_text("deals\n")
        git(seed, "add", "routes.txt")
        git(seed, "commit", "-qm", "Api")
        git(seed, "push", "-q", str(origin), "main")
        self.api_head = git(seed, "rev-parse", "HEAD")
        # Acme/Api fetches from the local origin. Acme/Gone has no repository behind it.
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "FOREMAN_TEST_TOKEN": "fixture-token",
                    "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_0": f"url.{origin}.insteadOf",
                    "GIT_CONFIG_VALUE_0": "https://github.com/Acme/Api",
                    "GIT_CONFIG_KEY_1": f"url.{self.root / 'gone.git'}.insteadOf",
                    "GIT_CONFIG_VALUE_1": "https://github.com/Acme/Gone",
                },
            )
        )
        self.enterContext(patch("foreman.workspace.validate_remote", return_value=[]))
        git(self.root, "init", "-q", str(self.target))

    def doctor(self, related, fails=()):
        text = ready_contract(
            HOST_CONTRACT + f"related_repositories: {json.dumps(related)}\n"
        )
        base = commit(
            self.target,
            {CONTRACT_PATH: text, PROOF_LAUNCHER: PROOF_SCRIPT, SKILL: "# Verify\n"},
        )
        workspace = Pinned(
            self.target,
            base,
            clones=self.home / "clones",
            related=self.home / "related",
        )
        run = workspace.containers.run
        # A start command in fails is one the container could not launch.
        workspace.containers.run = lambda name, command, **kwargs: (
            127 if command in fails else run(name, command, **kwargs)
        )
        with (
            patch("foreman.cli.LiveWorkspace", return_value=workspace),
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = main(
                ["doctor", "--repo", "Example/Engine"],
                checkpoint=self.root / "runs.sqlite3",
                live_run=LiveRun(FakeGitHub(), FakeWorkspace(self.target)),
            )
        return code, out.getvalue().splitlines(), workspace.containers

    def test_each_related_repository_checks_out_at_its_default_branch_head_and_its_service_starts(
        self,
    ):
        code, lines, containers = self.doctor(
            [{"repository": "Acme/Api", "start": "npm start", **HEALTHY}]
        )
        self.assertEqual((code, lines[-1]), (0, "Example/Engine is ready"))
        self.assertIn(f"ok {RELATED}", lines)
        checkout = self.home / "related/acme/api"
        self.assertEqual(git(checkout, "rev-parse", "HEAD"), self.api_head)
        [(name, _)] = containers.created
        ran = [(ran.command, ran.cwd) for ran in containers.setups(name)]
        # The service's health command is asked in its checkout once the service is launched.
        self.assertEqual(
            ran[ran.index(("(npm start) >/dev/null 2>&1 &", checkout)) + 1],
            ("true", checkout),
        )

    def test_a_related_repository_that_does_not_check_out_or_whose_service_does_not_start_is_named(
        self,
    ):
        cases = {
            "checkout": (
                [
                    {"repository": "Acme/Api", "start": "npm start", **HEALTHY},
                    {"repository": "Acme/Gone", "start": "npm start", **HEALTHY},
                ],
                (),
                "Not ready: the related repository Acme/Gone did not check out at its default-branch head main",
                f"Fix: give the Foreman GitHub App's installation access to Acme/Gone, or correct related_repositories in {CONTRACT_PATH}.",
            ),
            "start": (
                [{"repository": "Acme/Api", "start": "npm run api", **HEALTHY}],
                ("(npm run api) >/dev/null 2>&1 &",),
                "Not ready: The start command 'npm run api' of the related repository Acme/Api exited with 127",
                f"Fix: make the start command of Acme/Api in {CONTRACT_PATH} start its service from its checkout, so its health "
                "command exits 0 within its timeout_seconds.",
            ),
            # A service that launches and then never answers is named, where it once passed.
            "health": (
                [
                    {
                        "repository": "Acme/Api",
                        "start": "npm start",
                        "health": "false",
                        "timeout_seconds": 1,
                    }
                ],
                (),
                "Not ready: The health command 'false' of the related repository Acme/Api did not answer within 1 seconds of 'npm start'",
                f"Fix: make the start command of Acme/Api in {CONTRACT_PATH} start its service from its checkout, so its health "
                "command exits 0 within its timeout_seconds.",
            ),
        }
        for case, (related, fails, missing, fix) in cases.items():
            with self.subTest(case):
                code, lines, containers = self.doctor(related, fails)
                self.assertEqual(code, 1)
                passed = REQUIREMENTS.index(RELATED)
                self.assertEqual(
                    lines[:passed],
                    [f"ok {requirement}" for requirement in REQUIREMENTS[:passed]],
                )
                self.assertTrue(lines[passed].startswith(missing), lines[passed])
                self.assertTrue(lines[-1].endswith(fix), lines[-1])
                self.assertEqual(
                    containers.stopped, [name for name, _ in containers.created]
                )


class FullCheckWorkspace(FakeWorkspace):
    """A checkout whose base container answers each command 0, except those that fail, and keeps each build."""

    def __init__(self, cwd, fails=()):
        super().__init__(cwd, check="npm run check")
        self.fails, self.built = set(fails), []

    def container_at(self, commit, *, base, log):
        self.built.append(commit)

        def run(command, seconds):
            return 3 if command in self.fails else 0

        return contextlib.nullcontext(
            DetachedContainer(
                run,
                lambda: CheckEvidence(
                    run(proof_command("npm run check"), 1800), {}, []
                ),
            )
        )


class AdmissionFullCheckTest(unittest.TestCase):
    """TR7: a contract file change at the base, with a passing full check and with a failing check command."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.checkpoint = self.root / "runs.sqlite3"

    def admit(self, workspace, issue, dispatcher):
        return run_live_delivery(
            repo="Example/Engine",
            issue=issue,
            checkpoint=self.checkpoint,
            dispatcher=dispatcher,
            run=LiveRun(FakeGitHub(), workspace, skills=fixture_skills),
        )

    def green(self, workspace):
        with contextlib.closing(sqlite3.connect(self.checkpoint)) as connection:
            return GreenChecks(connection).green(
                "example/engine",
                hashlib.sha256(workspace.base_files[CONTRACT_PATH]).hexdigest(),
            )

    def test_a_passing_full_check_runs_once_per_contract_digest_and_is_recorded_green_before_admitting(
        self,
    ):
        workspace = FullCheckWorkspace(self.root)
        admitted = self.admit(workspace, 8, ScriptHandler(triage="needs_human"))
        self.assertEqual(
            (admitted.get("halt"), admitted["stop"], len(workspace.built)),
            (None, "needs_human", 1),
        )
        self.assertTrue(self.green(workspace))
        # An admission whose digest already has a green record runs no container.
        self.assertEqual(
            self.admit(workspace, 9, ScriptHandler(triage="needs_human"))["stop"],
            "needs_human",
        )
        self.assertEqual(len(workspace.built), 1)
        # A change to the contract file is checked once at the next admission.
        workspace.base_files[CONTRACT_PATH] += b"check_timeout_seconds: 600\n"
        self.assertFalse(self.green(workspace))
        self.assertEqual(
            self.admit(workspace, 10, ScriptHandler(triage="needs_human"))["stop"],
            "needs_human",
        )
        self.assertEqual(len(workspace.built), 2)
        self.assertTrue(self.green(workspace))

    def test_a_failing_check_command_stops_not_ready_naming_the_check_and_no_run_or_paid_call_starts(
        self,
    ):
        workspace = FullCheckWorkspace(
            self.root, fails={proof_command("npm run check")}
        )
        dispatch = MagicMock(side_effect=AssertionError("not_ready makes no paid call"))
        result = self.admit(workspace, 8, dispatch)
        self.assertEqual(
            (result["halt"], result["steps"]), (Halt.not_ready, ["triage.admit"])
        )
        self.assertIn(
            f"Not ready: the check {proof_command('npm run check')!r} exited with 3 on the default branch",
            result["halt_detail"],
        )
        self.assertIn(
            f"Fix: make {proof_command('npm run check')!r} pass on the default branch.",
            result["halt_detail"],
        )
        dispatch.assert_not_called()
        self.assertIsNone(
            saved_workspace(self.checkpoint, issue_thread("Example/Engine", 8))
        )
        self.assertFalse(self.green(workspace))

    def test_a_green_contract_record_does_not_allow_a_script_missing_at_the_new_pin(
        self,
    ):
        workspace = FullCheckWorkspace(self.root)
        self.assertEqual(
            self.admit(workspace, 8, ScriptHandler(triage="needs_human"))["stop"],
            "needs_human",
        )
        self.assertTrue(self.green(workspace))
        git(self.root, "rm", "--", PROOF_LAUNCHER)
        commit(self.root, {})
        dispatch = MagicMock(side_effect=AssertionError("not_ready makes no paid call"))
        result = self.admit(workspace, 9, dispatch)
        self.assertEqual(result["halt"], Halt.not_ready)
        self.assertIn("check has no literal tracked script path", result["halt_detail"])
        self.assertEqual(len(workspace.built), 1)
        dispatch.assert_not_called()


class SetupPageTest(unittest.TestCase):
    """TR5: docs/target-repo-setup.md is generated from doctor's requirement list, and differs from it by no requirement."""

    PAGE = Path(__file__).parent.parent / SETUP_PAGE

    def test_the_page_lists_each_quick_and_full_requirement_with_why_and_how_as_generated(
        self,
    ):
        page = self.PAGE.read_text()
        self.assertEqual(
            page, setup_page(QUICK, FULL_CHECK), "run foreman setup-page --write"
        )
        for requirement in REQUIREMENTS:
            with self.subTest(requirement):
                self.assertIn(
                    f"{requirement.text[1:]}\n\n**Why:** {requirement.why}\n\n**How:** {requirement.how}\n",
                    page,
                )

    def test_a_list_that_differs_from_the_page_by_one_requirement_fails_the_page_test(
        self,
    ):
        page = self.PAGE.read_text()
        for index in range(len(REQUIREMENTS)):
            with self.subTest(REQUIREMENTS[index]):
                listed = REQUIREMENTS[:index] + REQUIREMENTS[index + 1 :]
                self.assertNotEqual(
                    page,
                    setup_page(
                        listed[: len(QUICK) - (index < len(QUICK))],
                        listed[len(QUICK) - (index < len(QUICK)) :],
                    ),
                )

    def test_the_command_writes_the_page(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "docs").mkdir()
        with patch("foreman.cli.Path.cwd", return_value=root):
            self.assertEqual(main(["setup-page", "--write"]), 0)
        self.assertEqual((root / SETUP_PAGE).read_text(), setup_page(QUICK, FULL_CHECK))


PERMISSIONS = json.loads(
    (Path(__file__).parent / "fixtures/github/collaborator-permission.json").read_text()
)


class LoginWriteAccessTest(unittest.TestCase):
    """TR12: FOREMAN_HUMAN_LOGIN set to a login GitHub does not know, and to an account with only read access, and a permission
    read that fails. GitHub answers each read as the recorded answers, through LiveForge with App credentials."""

    def start(self, answer: dict, login: str):
        github = FakeGitHub()
        github.settings["FOREMAN_HUMAN_LOGIN"] = login
        reads = []

        def permission(repo, read_login):
            reads.append(read_login)
            with (
                patch("foreman.github.credentials.token", return_value="synthetic"),
                patch_github(
                    return_value=subprocess.CompletedProcess(
                        [],
                        answer["exit"],
                        json.dumps(answer["stdout"]),
                        answer["stderr"],
                    )
                ),
            ):
                return LiveForge().permission(repo, read_login)

        github.permission = permission
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        dispatch = MagicMock(
            side_effect=AssertionError("a refused start makes no paid call")
        )
        result = run_live_delivery(
            repo="Example/Engine",
            issue=8,
            checkpoint=root / "runs.sqlite3",
            dispatcher=dispatch,
            run=LiveRun(github, FakeWorkspace(root), skills=fixture_skills),
        )
        self.assertEqual((reads, github.label_calls), ([login], []))
        dispatch.assert_not_called()
        return result, github.status[("Example/Engine", 8)]

    def test_an_unknown_login_and_a_read_only_account_stop_not_ready_with_their_own_fix(
        self,
    ):
        cases = {
            "unknown_login": (
                "GitHub does not know the FOREMAN_HUMAN_LOGIN login foreman-no-such-login-7f3a9c",
                "correct the spelling of FOREMAN_HUMAN_LOGIN in Example/Engine's Actions variables, or name another login",
            ),
            "outside_account_public_repo": (
                "the FOREMAN_HUMAN_LOGIN account fixture-outsider cannot write to Example/Engine, where GitHub "
                "reports its permission as read",
                "give fixture-outsider write access to Example/Engine, or set "
                "FOREMAN_HUMAN_LOGIN in Example/Engine's Actions variables to another login that has it",
            ),
            "outside_account_private_repo": (
                "the FOREMAN_HUMAN_LOGIN account fixture-outsider cannot write to Example/Engine, where GitHub "
                "reports its permission as none",
                "give fixture-outsider write access to Example/Engine, or set "
                "FOREMAN_HUMAN_LOGIN in Example/Engine's Actions variables to another login that has it",
            ),
        }
        for name, (missing, fix) in cases.items():
            with self.subTest(name):
                result, status = self.start(
                    PERMISSIONS[name], PERMISSIONS[name]["login"]
                )
                self.assertEqual(result["halt"], Halt.not_ready)
                self.assertEqual(
                    result["halt_detail"],
                    f"Not ready: {missing}. Fix: {fix}. Then remove and add the Ready label.",
                )
                self.assertIn("Foreman did not start this run (not_ready).", status)

    def test_an_account_that_can_write_passes(self):
        answer = PERMISSIONS["owner"]
        with (
            patch("foreman.github.credentials.token", return_value="synthetic"),
            patch_github(
                return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(answer["stdout"]), ""
                )
            ) as gh,
        ):
            self.assertEqual(
                LiveForge().permission("bookout-labs/foreman-smoke", "fixture-owner"),
                "admin",
            )
        self.assertEqual(
            gh.call_args.args[0],
            [
                "gh",
                "api",
                "repos/bookout-labs/foreman-smoke/collaborators/fixture-owner/permission",
            ],
        )
        github = FakeGitHub()
        for permission in ("admin", "write"):
            github.permissions["fixture-owner"] = permission
            self.assertEqual(
                repository(github, "Example/Engine").human_login, "fixture-owner"
            )

    def test_a_failed_permission_read_is_a_failed_read_that_does_not_say_to_change_the_login(
        self,
    ):
        answer = {"exit": 1, "stdout": "", "stderr": "gh: Server Error (HTTP 502)"}
        result, status = self.start(answer, "fixture-owner")
        self.assertEqual(result["halt"], Halt.git_failed)
        self.assertEqual(
            result["halt_detail"],
            f'The read of fixture-owner\'s permission on Example/Engine, for the requirement "{WRITE_ACCESS}", '
            "failed because GitHub answered HTTP 502. No setting needs to change. "
            "Remove and add the Ready label to try again.",
        )
        self.assertIn("Foreman did not start this run (git_failed).", status)
        self.assertNotIn("FOREMAN_HUMAN_LOGIN in", status)


if __name__ == "__main__":
    unittest.main()
