"""Managed checkouts: one shared clone per repository and one worktree per admitted run, against real Git."""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from foreman.stage_output import spec_digest
from foreman.workspace import LiveWorkspace, lock_file

REPO = "Acme/Widgets"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class ManagedCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        origin, seed = home / "origin.git", home / "seed"
        git(home, "init", "--quiet", "--bare", str(origin))
        git(home, "init", "--quiet", "-b", "main", str(seed))
        (seed / "README.md").write_text("widgets\n")
        git(seed, "add", "README.md")
        git(
            seed,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--quiet",
            "-m",
            "seed",
        )
        git(seed, "push", "--quiet", str(origin), "main")
        self.base = git(seed, "rev-parse", "HEAD")
        # GitHub's URL resolves to the local origin, and the origin check is the credentials module's own concern.
        environment = {
            "XDG_RUNTIME_DIR": str(home / "run"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{origin}.insteadOf",
            "GIT_CONFIG_VALUE_0": f"https://github.com/{REPO}",
        }
        for patcher in (
            patch.dict(os.environ, environment),
            patch("foreman.workspace.validate_remote", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.workspace = LiveWorkspace.for_run(home / "state", REPO, 7)

    def admit(self) -> str:
        self.workspace.validate_origin(REPO)
        return self.workspace.pin_base("main")

    def test_admission_allocates_the_run_worktree_at_the_pinned_base(self):
        state = Path(self.temp.name, "state").resolve()
        self.assertEqual(
            (self.workspace.root.parent, self.workspace.clone),
            (
                state / "foreman/runs/acme/widgets",
                state / "foreman/checkouts/acme/widgets",
            ),
        )
        self.assertFalse(self.workspace.root.exists())
        self.assertEqual(self.admit(), self.base)
        assert self.workspace.clone is not None
        self.assertEqual(
            git(self.workspace.clone, "config", "remote.origin.url"),
            f"https://github.com/{REPO}",
        )
        observed = self.workspace.inspect()
        self.assertEqual(
            (observed.head, observed.clean, observed.branch), (self.base, True, None)
        )

    def test_a_crash_before_the_admission_checkpoint_reuses_the_worktree(self):
        self.admit()
        resumed = LiveWorkspace.for_run(
            Path(self.temp.name, "state"), REPO, 7, saved=str(self.workspace.root)
        )
        self.assertEqual(resumed.pin_base("main"), self.base)
        self.assertEqual(resumed.root, self.workspace.root)
        self.assertEqual(self.workspace.inspect().head, self.base)

    def test_a_saved_issue_only_checkout_keeps_its_managed_paths(self):
        legacy = self.workspace.root.with_name("7")
        resumed = LiveWorkspace.for_run(
            Path(self.temp.name, "state"), REPO, 7, saved=str(legacy)
        )
        self.assertEqual((resumed.root, resumed.clone), (legacy, self.workspace.clone))
        self.assertEqual(
            (resumed.related, resumed.scratch),
            (legacy.with_suffix(".related"), legacy.with_suffix(".scratch")),
        )

    def test_an_unregistered_empty_directory_becomes_the_worktree(self):
        # A crash between creating the directory and registering the worktree leaves an empty directory.
        self.workspace.root.mkdir(parents=True)
        self.assertEqual(self.admit(), self.base)
        self.assertEqual(self.workspace.inspect().head, self.base)

    def test_a_deleted_worktree_directory_is_added_again(self):
        self.admit()
        shutil.rmtree(self.workspace.root)
        self.assertEqual(self.admit(), self.base)
        self.assertEqual(self.workspace.inspect().head, self.base)

    def test_release_removes_only_a_clean_worktree_at_a_recorded_head(self):
        self.admit()
        assert self.workspace.scratch is not None
        # The attempt container mounts the run's scratch directory, and a command run there may leave files in it.
        self.workspace.scratch.mkdir()
        (self.workspace.scratch / "capture.txt").write_text("capture\n")
        antigravity = self.workspace.scratch.with_suffix(".scratch.antigravity")
        sessions = antigravity / "sessions"
        sessions.mkdir(parents=True)
        (sessions / "conversation.db").write_text("conversation\n")
        (self.workspace.root / "scratch.txt").write_text("evidence\n")
        self.assertFalse(self.workspace.release({self.base}))
        (self.workspace.root / "scratch.txt").unlink()
        self.assertFalse(self.workspace.release({"0" * 40}))
        self.assertTrue(self.workspace.scratch.exists())
        self.assertTrue(sessions.exists())
        self.assertTrue(self.workspace.release({self.base}))
        self.assertFalse(self.workspace.root.exists())
        self.assertFalse(self.workspace.scratch.exists())
        self.assertFalse(antigravity.exists())
        assert self.workspace.clone is not None
        self.assertEqual(
            git(self.workspace.clone, "worktree", "list", "--porcelain").count(
                "worktree "
            ),
            1,
        )
        # A finished run's readback still validates its origin, through the shared clone.
        self.workspace.validate_origin(REPO)

    def related_origin(self) -> tuple[Path, Path, str]:
        home = Path(self.temp.name)
        origin, seed = home / "api.git", home / "api-seed"
        git(home, "init", "--quiet", "--bare", str(origin))
        git(home, "init", "--quiet", "-b", "main", str(seed))
        (seed / "routes.py").write_text("ROUTES = ['deals']\n")
        git(seed, "add", "routes.py")
        git(
            seed,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--quiet",
            "-m",
            "api",
        )
        git(seed, "push", "--quiet", str(origin), "main")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "GIT_CONFIG_COUNT": "2",
                    "GIT_CONFIG_KEY_1": f"url.{origin}.insteadOf",
                    "GIT_CONFIG_VALUE_1": "https://github.com/Acme/Api",
                },
            )
        )
        return origin, seed, git(seed, "rev-parse", "HEAD")

    def test_a_related_repository_is_checked_out_read_only_at_its_default_branch_head(
        self,
    ):
        """The run's checkout of a related repository is a detached worktree of that repository's shared clone, beside the
        run's own worktree, at the head the default branch had when the run was admitted."""
        origin, seed, pinned = self.related_origin()
        self.admit()
        related = self.workspace.check_out_related("Acme/Api", "main")
        state = Path(self.temp.name, "state").resolve()
        checkout = self.workspace.root.with_suffix(".related") / "acme/api"
        self.assertEqual(
            (related.repository, related.commit, related.checkout),
            ("Acme/Api", pinned, str(checkout)),
        )
        self.assertEqual(
            git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"),
            str(state / "foreman/checkouts/acme/api/.git"),
        )
        self.assertEqual(
            git(checkout, "status", "--porcelain", "--branch"), "## HEAD (no branch)"
        )
        self.assertEqual((checkout / "routes.py").read_text(), "ROUTES = ['deals']\n")
        # The related branch moves after admission. The run's checkout stays at its pin, and the issue's worktree is untouched.
        (seed / "routes.py").write_text("ROUTES = ['deals', 'moves']\n")
        git(
            seed,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "--quiet",
            "-am",
            "moves",
        )
        git(seed, "push", "--quiet", str(origin), "main")
        self.assertEqual(
            (git(checkout, "rev-parse", "HEAD"), (checkout / "routes.py").read_text()),
            (pinned, "ROUTES = ['deals']\n"),
        )
        self.assertEqual(self.workspace.inspect().head, self.base)

    def test_a_run_from_a_source_checkout_keeps_its_related_checkouts_in_the_directories_it_names(
        self,
    ):
        """A run in a person's own checkout writes nothing beside it. Its related clone and checkout live where the run says."""
        _, _, pinned = self.related_origin()
        home = Path(self.temp.name).resolve()
        source = home / "work" / "widgets"
        git(home, "clone", "--quiet", f"https://github.com/{REPO}", str(source))
        state = home / "state"
        workspace = LiveWorkspace(
            source,
            REPO,
            clones=state / "checkouts",
            related=state / "runs" / "7.related",
        )
        related = workspace.check_out_related("Acme/Api", "main")
        self.assertEqual(
            (related.commit, related.checkout),
            (pinned, str(state / "runs/7.related/acme/api")),
        )
        self.assertEqual(
            git(
                Path(related.checkout),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ),
            str(state / "checkouts/acme/api/.git"),
        )
        self.assertEqual(
            sorted(path.name for path in source.parent.iterdir()), ["widgets"]
        )

    def test_issue_lock_files_keep_their_names(self):
        self.assertEqual(
            lock_file("acme/widgets#7").name, spec_digest(["acme/widgets#7"])
        )


if __name__ == "__main__":
    unittest.main()
