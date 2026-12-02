"""Parallel slice workspaces and replay against real Git worktrees and a bare remote."""

import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from container_double import HostContainers
from publication_fixture import TEST_REPORT, contract_text, write_proof_launcher
from test_checkouts import REPO, git

from foreman.adapters import Outcome
from foreman.contract import CONTRACT_PATH
from foreman.lane_workspace import (
    LaneWorkspace,
    NoChangeProof,
    lane_start,
    slice_edit_problem,
    visible_tests,
)
from foreman.lanes import BuildLane, LaneSlice
from foreman.outcomes import Halt
from foreman.stage_output import ImplementOutput
from foreman.state import ChecksState
from foreman.worker import AttemptJournal, WorkerResult
from foreman.workspace import (
    ImplementationRejected,
    LiveWorkspace,
    UnrecognizedCheckout,
    WorkspaceError,
    WorkState,
)

PARENT_BRANCH = "7-parallel-build-abcd1234"


class LaneWorkspaceTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.origin = root / "origin.git"
        seed = root / "seed"
        git(root, "init", "--bare", str(self.origin))
        git(root, "init", "-b", "main", str(seed))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "XDG_RUNTIME_DIR": str(root / "runtime"),
                    "GIT_AUTHOR_NAME": "Foreman test",
                    "GIT_AUTHOR_EMAIL": "foreman@example.test",
                    "GIT_COMMITTER_NAME": "Foreman test",
                    "GIT_COMMITTER_EMAIL": "foreman@example.test",
                    "GIT_CONFIG_COUNT": "3",
                    "GIT_CONFIG_KEY_0": f"url.{self.origin}.insteadOf",
                    "GIT_CONFIG_VALUE_0": f"https://github.com/{REPO}",
                    "GIT_CONFIG_KEY_1": "core.fileMode",
                    "GIT_CONFIG_VALUE_1": "true",
                    "GIT_CONFIG_KEY_2": "diff.renames",
                    "GIT_CONFIG_VALUE_2": "true",
                },
            )
        )
        self.enterContext(patch("foreman.workspace.validate_remote", return_value=[]))
        for name in ("outside.txt", "other.txt"):
            (seed / name).write_text(name)
        write_proof_launcher(seed)
        command = f'mkdir -p reports && printf "%s" \'<testsuite><testcase name="check"/></testsuite>\' > {TEST_REPORT}'
        (seed / CONTRACT_PATH).write_bytes(contract_text(command))
        (seed / ".gitignore").write_text("reports/\n")
        git(seed, "add", "--all")
        git(seed, "commit", "-m", "base")
        git(seed, "push", str(self.origin), "main")
        self.host = HostContainers()
        self.parent = LiveWorkspace.for_run(root / "state", REPO, 7)
        self.parent.containers = self.host
        self.parent.validate_origin(REPO)
        self.base = self.parent.pin_base("main")
        self.parent.create_branch(PARENT_BRANCH, "main", pinned=self.base)

    def open(self, lane_id, parent=None, parent_branch=PARENT_BRANCH):
        lane = LaneWorkspace(self.parent, parent_branch, lane_id)
        lane.open(parent or self.base)
        return lane

    def commit(self, lane, item, name, *, confirmed=None):
        parent = lane.inspect().head
        (lane.root / name).write_text(name)
        work = WorkState(
            branch=lane.branch, attempt_head=parent, published_head=confirmed
        )
        checks = ChecksState(checked_tree=lane.tree(None))
        head = lane.commit_slice(work, item, checks, "Implement slice", ())
        return work.model_copy(update={"head_sha": head}), checks.model_copy(
            update={"verified_head": head}
        )

    def remote(self, lane):
        return (
            git(
                self.origin,
                "for-each-ref",
                "--format=%(objectname)",
                f"refs/heads/{lane.branch}",
            )
            or None
        )

    def test_exact_prerequisite_pins_exclude_the_later_remote_tip(self):
        upstream = self.open("upstream")
        early = LaneSlice("early", ("early.txt",), 11)
        late = LaneSlice("late", ("late.txt",), 12)
        first, first_checks = self.commit(upstream, early, "early.txt")
        first = upstream.publish_slice(first, early, first_checks)["work"]
        second, second_checks = self.commit(
            upstream, late, "late.txt", confirmed=first.published_head
        )
        second = upstream.publish_slice(second, late, second_checks)["work"]
        pin = lane_start(self.parent, self.base, (self.base, first.head_sha))
        downstream = self.open("downstream", pin)
        self.assertEqual(self.remote(upstream), second.head_sha)
        self.assertEqual(downstream.inspect().head, first.head_sha)
        self.assertTrue((downstream.root / "early.txt").is_file())
        self.assertFalse((downstream.root / "late.txt").exists())
        self.assertEqual(
            downstream.confirmed_prefix(
                BuildLane("downstream", (), (early,)), pin, pin
            ),
            {},
        )
        self.assertEqual(
            upstream.confirmed_prefix(
                BuildLane("upstream", (early, late), ()), self.base, first.head_sha
            ),
            {11: first.head_sha},
        )
        with self.assertRaisesRegex(
            ImplementationRejected, "does not descend from the admitted base"
        ):
            lane_start(self.parent, first.head_sha, (self.base,))

    def test_the_multi_pin_assembler_receives_only_maximal_pins_in_order(self):
        left = self.open("left")
        right = self.open("right")
        one, _ = self.commit(left, LaneSlice("left", ("left.txt",), 11), "left.txt")
        two, _ = self.commit(right, LaneSlice("right", ("right.txt",), 12), "right.txt")
        pins = (two.head_sha, self.base, one.head_sha)
        with self.assertRaisesRegex(ImplementationRejected, "Incomparable"):
            lane_start(self.parent, self.base, pins)
        merge = git(
            self.parent.root,
            "commit-tree",
            self.parent.tree(self.base),
            "-p",
            two.head_sha,
            "-p",
            one.head_sha,
            "-m",
            "merge",
        )
        with patch.object(self.parent, "remote_head") as remote:
            assembler = Mock(return_value=merge)
            self.assertEqual(
                lane_start(self.parent, self.base, pins, assemble=assembler), merge
            )
            assembler.assert_called_once_with((two.head_sha, one.head_sha))
            remote.assert_not_called()

    def test_visible_tests_protect_accepted_prerequisites_and_exclude_other_receipts(
        self,
    ):
        upstream, sibling = self.open("upstream"), self.open("sibling")
        early = LaneSlice("early", ("test_early.py",), 11)
        late = LaneSlice("late", ("test_late.py",), 12)
        other = LaneSlice("other", ("test_other.py",), 13)
        first, _ = self.commit(upstream, early, "test_early.py")
        second, _ = self.commit(
            upstream, late, "test_late.py", confirmed=first.head_sha
        )
        third, _ = self.commit(sibling, other, "test_other.py")
        confirmed = {
            **upstream.confirmed_prefix(
                BuildLane("upstream", (early, late), ()), self.base, second.head_sha
            ),
            **sibling.confirmed_prefix(
                BuildLane("sibling", (other,), ()), self.base, third.head_sha
            ),
        }
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        journal = AttemptJournal(connection)
        for attempt, child, path in (
            ("accepted", 11, "test_early.py"),
            ("rejected", 11, "test_rejected.py"),
            ("later", 12, "test_late.py"),
            ("sibling", 13, "test_other.py"),
        ):
            output = {
                "tests": [
                    {
                        "test_id": path,
                        "criterion": f"#{child} criterion 1",
                        "path": path,
                    }
                ]
            }
            journal.reserve(attempt)
            journal.send(attempt)
            journal.finish(attempt, WorkerResult(Outcome("ran", output), None))
        consumer = self.open("consumer", first.head_sha)
        proof = visible_tests(
            consumer,
            first.head_sha,
            confirmed,
            {11: "accepted", 12: "later", 13: "sibling"},
            journal,
        )
        self.assertEqual(proof.paths, {"test_early.py"})
        self.assertEqual(proof.declarations, {"test_early.py": "#11 criterion 1"})
        with self.assertRaisesRegex(
            ImplementationRejected, "receipt sibling does not prove visible slice #11"
        ):
            visible_tests(consumer, first.head_sha, confirmed, {11: "sibling"}, journal)
        with self.assertRaisesRegex(
            ImplementationRejected,
            "receipt missing for visible slice #11 is unavailable",
        ):
            visible_tests(consumer, first.head_sha, confirmed, {11: "missing"}, journal)
        (consumer.root / "test_early.py").write_text("rewritten")
        item = LaneSlice("consumer", ("test_early.py",), 14)
        checks = ChecksState(checked_tree=consumer.tree(None))
        work = WorkState(branch=consumer.branch, attempt_head=first.head_sha)
        self.assertIn(
            "Earlier accepted tests changed: test_early.py",
            slice_edit_problem(
                consumer, item, first.head_sha, checks.checked_tree, checks, proof.paths
            ),
        )
        with self.assertRaisesRegex(
            ImplementationRejected, "Earlier accepted tests changed: test_early.py"
        ):
            consumer.commit_slice(work, item, checks, "Implement slice", proof.paths)

    def test_empty_slice_needs_no_change_at_its_parent_and_is_adopted_once(self):
        lane = self.open("empty")
        item = LaneSlice("empty", (), 11)
        work = WorkState(branch=lane.branch, attempt_head=self.base)
        checks = ChecksState(checked_tree=lane.tree(self.base))
        output = ImplementOutput(
            implementation="Already works",
            no_change="Check passed",
            equivalent_mutations=[],
            human_question=None,
        )
        for proof in (None, NoChangeProof("0" * 40, output)):
            with self.assertRaisesRegex(
                ImplementationRejected, "needs accepted no_change"
            ):
                lane.commit_slice(work, item, checks, "Empty slice", (), proof=proof)
        proof = NoChangeProof(self.base, output)
        head = lane.commit_slice(
            work,
            item,
            checks,
            "Empty slice\n\nCo-Authored-By: Test <test@example.test>",
            (),
            proof=proof,
        )
        reopened = self.open("empty")
        self.assertEqual(
            reopened.commit_slice(work, item, checks, "Re-enter", (), proof=proof), head
        )
        self.assertEqual(
            git(lane.root, "rev-list", "--count", f"{self.base}..HEAD"), "1"
        )
        self.assertEqual(
            git(lane.root, "log", "-1", "--format=%(trailers:only)"),
            "Co-Authored-By: Test <test@example.test>\nForeman-Slice: #11",
        )

    def test_commit_reentry_rejects_mismatched_parent_tree_and_trailer(self):
        item = LaneSlice("checked", ("owned.txt",), 11)
        for case in ("parent", "tree", "trailer", "duplicate", "merge"):
            with self.subTest(case=case):
                lane = self.open(case)
                (lane.root / "owned.txt").write_text("checked")
                checks = ChecksState(checked_tree=lane.tree(None))
                side = git(
                    lane.root,
                    "commit-tree",
                    lane.tree(self.base),
                    "-p",
                    self.base,
                    "-m",
                    "side",
                )
                parent = side if case == "parent" else self.base
                parents = (
                    ("-p", parent, "-p", side) if case == "merge" else ("-p", parent)
                )
                trailer = (
                    "Foreman-Slice: #12" if case == "trailer" else "Foreman-Slice: #11"
                )
                if case == "duplicate":
                    trailer = f"{trailer}\n{trailer}"
                tree = lane.tree(self.base) if case == "tree" else checks.checked_tree
                unexpected = git(
                    lane.root,
                    "commit-tree",
                    tree,
                    *parents,
                    "-m",
                    "Slice",
                    "-m",
                    trailer,
                )
                (lane.root / "owned.txt").unlink()
                git(lane.root, "reset", "--keep", unexpected)
                work = WorkState(branch=lane.branch, attempt_head=self.base)
                with self.assertRaises(UnrecognizedCheckout):
                    lane.commit_slice(work, item, checks, "Expected slice", ())
                self.assertEqual(lane.inspect().head, unexpected)
                self.assertIsNone(self.remote(lane))

    def test_outside_additions_deletions_modes_and_rename_sources_are_rejected(self):
        item = LaneSlice("owned", ("owned.txt",), 11)
        for kind in ("add", "delete", "mode", "rename"):
            with self.subTest(kind=kind):
                lane = self.open(kind)
                outside = lane.root / "outside.txt"
                if kind == "add":
                    outside = lane.root / "new.txt"
                    outside.write_text("unowned")
                elif kind == "delete":
                    outside.unlink()
                elif kind == "mode":
                    outside.chmod(0o755)
                else:
                    outside.rename(lane.root / "owned.txt")
                checks = ChecksState(checked_tree=lane.tree(None))
                work = WorkState(branch=lane.branch, attempt_head=self.base)
                self.assertIn(
                    f"Files outside the slice's write set: {outside.name}",
                    slice_edit_problem(
                        lane, item, self.base, checks.checked_tree, checks, ()
                    ),
                )
                with self.assertRaisesRegex(ImplementationRejected, outside.name):
                    lane.commit_slice(work, item, checks, "Implement slice", ())
                self.assertEqual(lane.inspect().head, self.base)
                self.assertIsNone(self.remote(lane))

    def test_publication_adopts_exact_remote_and_halts_on_other_or_unreadable_refs(
        self,
    ):
        lane = self.open("publish")
        item = LaneSlice("publish", ("owned.txt",), 11)
        work, checks = self.commit(lane, item, "owned.txt")
        branch_ref = f"refs/heads/{lane.branch}"
        git(lane.root, "push", str(self.origin), f"{work.head_sha}:{branch_ref}")
        with patch.object(lane, "push", wraps=lane.push) as push:
            replay = lane.publish_slice(work, item, checks)
            self.assertEqual(replay["work"].published_head, work.head_sha)
            self.assertEqual(lane.publish_slice(replay["work"], item, checks), replay)
            moved = git(
                lane.root,
                "commit-tree",
                checks.checked_tree,
                "-p",
                work.head_sha,
                "-m",
                "unexpected",
            )
            git(lane.root, "push", str(self.origin), f"{moved}:{branch_ref}")
            self.assertEqual(
                lane.publish_slice(work, item, checks)["halt"],
                Halt.publication_unreconciled,
            )
            self.assertEqual(self.remote(lane), moved)
            with patch.object(
                lane, "remote_head", side_effect=WorkspaceError("unreadable remote")
            ):
                self.assertEqual(
                    lane.publish_slice(work, item, checks)["halt"],
                    Halt.publication_unreconciled,
                )
            push.assert_not_called()

    def test_publication_reads_back_a_push_that_lost_its_response(self):
        lane = self.open("lost")
        item = LaneSlice("lost", ("owned.txt",), 11)
        work, checks = self.commit(lane, item, "owned.txt")
        alias = f"refs/heads/foreign/refs/heads/{lane.branch}"
        git(lane.root, "push", str(self.origin), f"{self.base}:{alias}")
        push = lane.push

        def lose_response(*args, **kwargs):
            push(*args, **kwargs)
            raise WorkspaceError("push response lost")

        with patch.object(lane, "push", side_effect=lose_response) as sent:
            self.assertEqual(
                lane.publish_slice(work, item, checks)["work"].published_head,
                work.head_sha,
            )
            self.assertEqual(
                lane.publish_slice(work, item, checks)["work"].published_head,
                work.head_sha,
            )
            sent.assert_called_once()
        self.assertEqual(self.remote(lane), work.head_sha)
        self.assertEqual(
            git(self.origin, "for-each-ref", "--format=%(refname)"),
            f"{alias}\nrefs/heads/{lane.branch}\nrefs/heads/main",
        )

    def test_lane_resources_are_isolated_and_release_preserves_dirty_and_remote_work(
        self,
    ):
        left, right = self.open("left"), self.open("right")
        separate = self.open("left", parent_branch="7-new-admission-56789abc")
        item = LaneSlice("left", ("owned.txt",), 11)
        work, checks = self.commit(left, item, "owned.txt")
        self.assertEqual(
            left.publish_slice(work, item, checks)["work"].published_head, work.head_sha
        )
        for lane in (left, right):
            self.assertFalse(lane.check(base=self.base, log=None).exit)
            self.assertTrue((lane.root / TEST_REPORT).is_file())
        self.assertEqual(
            {spec.label for spec in self.host.specs.values()},
            {str(left.root), str(right.root)},
        )
        self.assertNotEqual(left.branch, separate.branch)
        self.assertEqual(
            len({self.parent.root, left.root, right.root, separate.root}), 4
        )
        self.assertEqual(
            len({self.parent.scratch, left.scratch, right.scratch, separate.scratch}), 4
        )
        (right.root / "unrecognized.txt").write_text("keep")
        self.assertFalse(right.release({self.base}))
        self.assertEqual((right.root / "unrecognized.txt").read_text(), "keep")
        self.assertEqual(len(self.host.live), 1)
        self.assertTrue(left.release({work.head_sha}))
        self.assertFalse(left.root.exists())
        self.assertFalse(left.scratch.exists())
        self.assertEqual(self.remote(left), work.head_sha)
        self.assertFalse(self.host.live)
        self.assertEqual(separate.inspect().head, self.base)
