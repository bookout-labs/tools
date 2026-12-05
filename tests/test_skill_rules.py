import fcntl
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from pydantic import ValidationError

from foreman.adapters import Outcome
from foreman.config import MATT_SKILLS_PIN, PSTACK_PIN, ModelSpec, SkillPin
from foreman.dispatch import DispatchRun
from foreman.dry_run import (
    SCRIPTED_SESSION_ID,
    SCRIPTED_TOTALS,
    SCRIPTED_USAGE,
    DryRun,
    ScriptHandler,
)
from foreman.skill_rules import (
    PACKAGE_SKILLS,
    SkillMissing,
    SkillRule,
    export_skills,
    git,
    loaded_builder_methods,
    stage_methods,
)
from foreman.stages import STAGES
from foreman.state import ChecksState, PlanState, ReviewState, RunState, StartSettings
from foreman.worker import AttemptJournal, WorkerResult
from foreman.workspace import LiveWorkspace
from skill_fixture import fixture_pins, skill_fixture
from tests import unittest


class SkillRulesTest(unittest.TestCase):
    def test_implement_formal_skills_follow_slice_scope_then_changed_files(self):
        checkout = Path(self.enterContext(TemporaryDirectory()))
        workspace = LiveWorkspace(checkout, "test/repo")
        skills = {
            ".claude/skills/formal-doc/SKILL.md": (
                "Run `node --test engine/doc.test.ts`. "
                "See [the queue](../../../engine/doc-queue.ts) and `engine/doc-backup-*`."
            ),
            ".cursor/skills/formal-next/SKILL.md": "Covers `engine/next/`.",
            ".claude/skills/formal-general/SKILL.md": (
                "Run the model checker. See https://example.test/engine/next/ or /usr/bin/java."
            ),
        }
        for name, content in {
            **skills,
            **dict.fromkeys(
                (
                    "engine/doc.test.ts",
                    "engine/doc-queue.ts",
                    "engine/doc-backup-client.ts",
                    "engine/next/save.ts",
                    "engine/nextstep.ts",
                    "engine/portfolio.ts",
                ),
                "base",
            ),
        }.items():
            path = checkout / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        git(checkout, "init", "-q")
        git(checkout, "add", "--all")
        git(
            checkout,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "-qm",
            "base",
        )
        run = RunState(
            workspace=str(checkout), base_sha=git(checkout, "rev-parse", "HEAD")
        )
        doc, next_step, general = skills

        def selected(*files):
            _, methods, _ = stage_methods(
                "implement",
                {
                    "run": run,
                    "plan": PlanState(
                        slice={**ScriptHandler().slice, "files": list(files)}
                    ),
                },
                checkout,
                workspace,
            )
            return set(methods) & skills.keys()

        self.assertEqual(selected(), set(skills))
        (checkout / "engine/doc-queue.ts").write_text("changed")
        self.assertEqual(selected(), {doc, general})
        self.assertEqual(selected("engine/portfolio.ts"), {general})
        self.assertEqual(selected("engine/nextstep.ts"), {general})
        self.assertEqual(selected("engine/doc.test.ts"), {doc, general})
        self.assertEqual(selected("engine/doc-backup-new.ts"), {doc, general})
        self.assertEqual(selected("engine/next/new.ts"), {next_step, general})

    def test_stateful_is_rejected_as_a_skill_eligibility_condition(self):
        with self.assertRaises(ValidationError) as rejected:
            SkillRule.model_validate(
                {
                    "skill": {"path": "statechart/SKILL.md", "kind": "skill"},
                    "when": "stateful",
                }
            )
        self.assertEqual(
            {error["loc"][0] for error in rejected.exception.errors()}, {"when"}
        )

    def test_methods_load_whole_skill_files(self):
        """RE4: a pinned method is its whole file, with no line range."""
        with skill_fixture() as (config, scratch):
            root = export_skills(config.pstack, config.matt_skills, scratch)
            for stage, expected in (
                (
                    "research",
                    {
                        "how/SKILL.md": root / "how/SKILL.md",
                        "why/SKILL.md": root / "why/SKILL.md",
                        "engineering/diagnosing-bugs/SKILL.md": root
                        / "matt_skills/engineering/diagnosing-bugs/SKILL.md",
                    },
                ),
                (
                    "review",
                    {
                        "src/foreman/skills/review-quality.md": PACKAGE_SKILLS
                        / "review-quality.md",
                        "blast-radius/SKILL.md": root / "blast-radius/SKILL.md",
                    },
                ),
            ):
                with self.subTest(stage=stage):
                    instructions, methods, _ = stage_methods(
                        stage, {"plan": PlanState(work_kind="bug_fix")}, root, DryRun()
                    )
                    self.assertEqual(methods, list(expected))
                    self.assertEqual(
                        instructions,
                        "\n\n".join(
                            f"Read {path} in full and follow it."
                            for path in expected.values()
                        ),
                    )

    def test_builder_only_reuses_pinned_methods_from_its_confirmed_session(self):
        database = self.enterContext(closing(sqlite3.connect(":memory:")))
        journal = AttemptJournal(database)
        model = ModelSpec.parse("gpt-6.2-sol-high")
        outcome = Outcome(
            "ran",
            session_id=SCRIPTED_SESSION_ID,
            totals=SCRIPTED_TOTALS,
            usage=SCRIPTED_USAGE,
        )
        workspace = DryRun()
        root = Path("/pinned/skills")
        formal = Path("/checkout/.claude/skills/formal-items/SKILL.md")
        caller = {
            "checks": ChecksState(),
            "plan": PlanState(work_kind="feature"),
            "review": ReviewState(),
            "run": RunState(workspace="/checkout"),
        }
        prepared = {
            "models": [model.name],
            "methods": [],
            "instruction": "",
            "target": None,
            "scope": None,
        }
        sent = []

        def with_skills(plan, builder):
            loaded_methods = (
                loaded_builder_methods(
                    builder, caller.get("attempts", []), PSTACK_PIN, journal
                )
                if builder
                else ()
            )
            text, methods, roots = stage_methods(
                "implement", caller, root, workspace, loaded_methods=loaded_methods
            )
            return {
                **plan,
                "methods": methods,
                "read_roots": roots,
                "instruction": text,
            }

        def handle(node, selected, state, instruction):
            sent.append((state["dispatch_plan"], instruction))
            return outcome

        dispatch = DispatchRun(
            handle,
            workspace,
            journal,
            PSTACK_PIN.commit,
            True,
            lambda: prepared,
            lambda *_: None,
            StartSettings(human_login="ghost", max_tokens=1000, max_budget_usd="5"),
            with_skills=with_skills,
        )
        fingerprint = dispatch.fingerprint()
        reserve = {
            "id": "next",
            "model": model.name,
            "work_allowance": 500,
            "dollar_allowance": "1",
            "fingerprint": fingerprint,
        }
        session = {
            "model": model.name,
            "session": outcome.session,
            "fingerprint": fingerprint,
        }
        journal.reserve("previous")
        journal.send("previous")
        journal.finish("previous", WorkerResult(outcome, fingerprint))

        with patch("foreman.skill_rules.target_skills", return_value=[formal]):
            full = dispatch.worker_plan
            prior = {
                "stage": "implement",
                "model": model.name,
                "commit": PSTACK_PIN.commit,
                "methods": full["methods"],
                "outcome": "ran",
                "attempt_id": "previous",
            }
            for label, saved, attempt, reuse in (
                ("fresh", None, prior, False),
                ("same conversation", session, prior, True),
                (
                    "changed methods",
                    session,
                    {**prior, "methods": full["methods"][:-1]},
                    False,
                ),
                ("changed pin", session, {**prior, "commit": "f" * 40}, False),
                ("missing receipt", session, {**prior, "attempt_id": "missing"}, False),
                (
                    "different conversation",
                    {**session, "session": {**outcome.session, "id": "different"}},
                    prior,
                    False,
                ),
            ):
                with self.subTest(label=label):
                    caller["attempts"] = [attempt]
                    worker = dispatch.prepare_launch(
                        {
                            "stage": "implement",
                            "plan": full,
                            "caller": {**caller, "builder_session": saved},
                        },
                        reserve,
                        model,
                    )
                    self.assertTrue(callable(worker), worker)
                    worker()
                    received, text = sent.pop()
                    self.assertEqual(received.get("resume"), saved and saved["session"])
                    self.assertEqual(received["methods"], full["methods"])
                    self.assertEqual(received["read_roots"], full["read_roots"])
                    self.assertIn(f"Read {formal} in full", text)
                    if reuse:
                        self.assertIn("Continue applying the pinned skills", text)
                        self.assertNotIn(str(root), text)
                        self.assertLess(
                            len(text.encode()), len(full["instruction"].encode())
                        )
                    else:
                        self.assertEqual(text, full["instruction"])

    @unittest.skipUnless(
        os.environ.get("FOREMAN_PINNED_SKILL_REPO")
        and os.environ.get("FOREMAN_PINNED_MATT_SKILLS"),
        "requires local checkouts with the pstack and mattpocock/skills pins",
    )
    def test_pinned_methods_exist_and_are_not_empty(self):
        pins = [
            pin.model_copy(
                update={"repository": Path(os.environ[variable]).resolve().as_uri()}
            )
            for pin, variable in (
                (PSTACK_PIN, "FOREMAN_PINNED_SKILL_REPO"),
                (MATT_SKILLS_PIN, "FOREMAN_PINNED_MATT_SKILLS"),
            )
        ]
        with TemporaryDirectory() as scratch:
            root = export_skills(*pins, Path(scratch))
            for stage, row in STAGES.items():
                for rule in row.skills:
                    method = rule.skill
                    if method.kind == "target_skill":
                        continue  # The target repository supplies its own skill, not the pin.
                    path = method.source(root)
                    with self.subTest(stage=stage, path=path.name):
                        self.assertTrue(path.read_text(encoding="utf-8").strip())


class SkillRepoCacheTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        pstack, matt = fixture_pins(self.root / "fixture")
        self.remote = self.root / "remote.git"
        git(
            self.root, "clone", "--quiet", "--bare", pstack.repository, str(self.remote)
        )
        url = "https://skills.example.invalid/fixture"
        self.pins = (
            pstack.model_copy(update={"repository": url}),
            matt.model_copy(update={"repository": url}),
        )
        self.cache_home = self.root / "cache"
        self.cache = self.cache_home / "bookout-foreman" / "skill-repos"
        self.trace = self.root / "git.trace"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_CACHE_HOME": str(self.cache_home),
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"url.{self.remote.as_uri()}.insteadOf",
                    "GIT_CONFIG_VALUE_0": url,
                    "GIT_ALLOW_PROTOCOL": "file",
                    "GIT_TRACE": str(self.trace),
                },
            )
        )

    def export(self, name: str, pin: SkillPin | None = None) -> Path:
        scratch = self.root / name
        scratch.mkdir()
        return export_skills(pin or self.pins[0], self.pins[1], scratch)

    def assert_exported(self, root: Path):
        for method in (
            "how/SKILL.md",
            "matt_skills/engineering/diagnosing-bugs/SKILL.md",
        ):
            self.assertEqual((root / method).read_text(), "Synthetic method.\n")

    def fetches(self) -> list[str]:
        return [
            line
            for line in self.trace.read_text().splitlines()
            if "built-in: git fetch " in line
        ]

    def test_populates_bare_cache_and_exports_offline_without_a_fetch(self):
        self.assert_exported(self.export("first"))
        (mirror,) = (path for path in self.cache.iterdir() if path.is_dir())
        self.assertEqual(git(mirror, "rev-parse", "--is-bare-repository"), "true")
        self.assertEqual(git(mirror, "cat-file", "-t", self.pins[0].commit), "commit")
        self.assertEqual(len(self.fetches()), 1)

        self.remote.rename(self.remote.with_suffix(".offline"))
        self.assert_exported(self.export("offline"))
        self.assertEqual(len(self.fetches()), 1)

    def test_concurrent_exports_share_one_fetch(self):
        ready = Barrier(2, timeout=5)

        def export_together(name: str) -> Path:
            ready.wait()
            return self.export(name)

        def assert_fetch_is_locked(root: Path, *args: str, **kwargs):
            if "fetch" in args:
                with next(self.cache.glob("*.lock")).open("a") as contender:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return git(root, *args, **kwargs)

        with (
            patch("foreman.skill_rules.git", side_effect=assert_fetch_is_locked),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            for result in workers.map(export_together, ("one", "two")):
                self.assert_exported(result)
        self.assertEqual(len(self.fetches()), 1)

    def test_unavailable_remote_and_uncached_sha_fail_closed(self):
        self.assert_exported(self.export("first"))
        self.remote.rename(self.remote.with_suffix(".offline"))
        missing = self.pins[0].model_copy(update={"commit": "0" * 40})
        with self.assertRaises(SkillMissing) as stopped:
            self.export("missing", missing)
        self.assertEqual(stopped.exception.halt, "skill_missing")
        self.assertEqual(stopped.exception.reason, "pin_unavailable")
        self.assertIn(missing.commit, str(stopped.exception))

    def test_http_429_on_a_cache_miss_is_retried(self):
        rate_limited = subprocess.CalledProcessError(
            128, "git fetch", stderr="fatal: The requested URL returned error: 429"
        )
        rejected = False

        def fetch_with_rate_limit(root: Path, *args: str, **kwargs):
            nonlocal rejected
            if "fetch" in args and not rejected:
                rejected = True
                raise rate_limited
            return git(root, *args, **kwargs)

        with (
            patch("foreman.skill_rules.git", side_effect=fetch_with_rate_limit),
            patch("foreman.skill_rules.sleep") as backoff,
        ):
            self.assert_exported(self.export("retried"))
        self.assertTrue(rejected)
        backoff.assert_called_once()

    def test_fetch_timeout_clears_stale_shallow_lock_before_retry(self):
        timed_out = False

        def fetch_with_timeout(root: Path, *args: str, **kwargs):
            nonlocal timed_out
            if "fetch" in args and not timed_out:
                timed_out = True
                (root / "shallow.lock").write_text("stale\n", encoding="utf-8")
                raise subprocess.TimeoutExpired(["git", "fetch"], 30)
            return git(root, *args, **kwargs)

        with (
            patch("foreman.skill_rules.git", side_effect=fetch_with_timeout),
            patch("foreman.skill_rules.sleep") as backoff,
        ):
            self.assert_exported(self.export("timeout-retried"))
        self.assertTrue(timed_out)
        backoff.assert_called_once_with(1)
        (mirror,) = (path for path in self.cache.iterdir() if path.is_dir())
        self.assertFalse((mirror / "shallow.lock").exists())

    def test_transient_fetch_failures_stop_after_bounded_retries(self):
        disconnected = subprocess.CalledProcessError(
            128,
            "git fetch",
            stderr="fatal: Could not resolve host: skills.example.invalid",
        )

        def fail_fetch(root: Path, *args: str, **kwargs):
            if "fetch" in args:
                raise disconnected
            return git(root, *args, **kwargs)

        with (
            patch("foreman.skill_rules.git", side_effect=fail_fetch) as commands,
            patch("foreman.skill_rules.sleep") as backoff,
            self.assertRaises(SkillMissing) as stopped,
        ):
            self.export("disconnected")
        self.assertIs(stopped.exception.__cause__, disconnected)
        self.assertEqual(
            sum("fetch" in call.args for call in commands.call_args_list), 3
        )
        self.assertEqual([call.args[0] for call in backoff.call_args_list], [1, 2])

    def test_unusable_cache_fails_closed_and_does_not_affect_local_pins(self):
        self.cache_home.touch()
        with self.assertRaises(SkillMissing) as stopped:
            self.export("blocked")
        self.assertEqual(stopped.exception.reason, "pin_unavailable")

        with skill_fixture() as (config, scratch):
            local = config.pstack.model_copy(
                update={"repository": Path(config.pstack.repository).as_uri()}
            )
            self.assert_exported(export_skills(local, config.matt_skills, scratch))
