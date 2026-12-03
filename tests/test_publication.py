import json
import os
import re
import subprocess
from contextlib import ExitStack
from dataclasses import replace
from functools import wraps
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pydantic import ValidationError

from foreman.adapters import Outcome
from foreman.config import FAMILIES, load_config
from foreman.container import ContainerSpec, DockerHost, Mount, TimedOut, stream
from foreman.contract import CONTRACT_PATH
from foreman.delivery import LiveRun
from foreman.dry_run import SCRIPTED_USAGE, ScriptHandler
from foreman.github import BOT_LOGIN, CLOSE_MARKER, ForgeError, LiveForge
from foreman.pr_explanation import (
    END,
    HEADINGS,
    START,
    drawings,
    explanation,
    managed_section,
    prose,
    replace_section,
)
from foreman.publication import COAUTHOR_EMAILS, commit_message, publish_pr
from foreman.readiness import MergeState
from foreman.redaction import redact, register_test_values
from foreman.runner import issue_thread, ready_resumes, run_live_delivery
from foreman.stage_output import Slice, merge_marker
from foreman.state import ChecksState, PlanState, ReviewState, RunState
from foreman.steps import CANCELLATION, implement
from foreman.workspace import LiveWorkspace, WorkspaceError, WorkState
from github_transport_fixture import patch_github
from publication_fixture import (
    CHECK,
    EMPTY_SLICE,
    IMAGE,
    MUTATION,
    PROOF_LAUNCHER,
    REPO,
    TOTALS,
    VERIFY_SKILL_PATH,
    PublicationFixture,
    contract_text,
    proof_command,
    resume_id,
    run_subprocess,
    slice_body,
)
from test_delivery import BaseMergeFixture
from tests import RUN_ID

BUILDER_SESSION = "00000000-0000-4000-8000-00000000b11d"


class PublicationTest(PublicationFixture):
    @patch("foreman.redaction._PUBLIC_SHAS", new_callable=set)
    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_explanation_preserves_pinned_commits_in_prose_and_drawings(
        self, _test_values, _public_shas
    ):
        original, base, head, other, test_value = [
            f"0123456789abcdef0123456789abcdef{value:08x}" for value in range(5)
        ]
        register_test_values([test_value])
        compare = f"git diff {base} {head}"
        native = f"flowchart TD\n    a[{head}]"
        workspace = Mock(spec=LiveWorkspace)
        workspace.changed_files.return_value = {"items.txt"}
        workspace.run.side_effect = lambda command, *, base, log: (
            log(json.dumps({"stages": {"implement": native}, "unknown": []})) or 0
        )
        workspace.tracked_file.return_value = (
            f"flowchart TD\n    a[{original}]".encode()
        )
        body = explanation(
            {
                "run": RunState(repo="bookout-labs/tools", base_sha=original),
                "checks": ChecksState(merged_base=base),
                "plan": PlanState(),
                "review": ReviewState(),
                "work": WorkState(head_sha=head),
                "implementation": f"### How you can check it\n\n{compare}\nOriginal base: {original}\nOther: {other}\nTest: {test_value}",
            },
            workspace,
        )
        self.assertIn(compare, body)
        self.assertIn(f"Original base: {original}", body)
        self.assertIn(f"a[{original}]", body)
        self.assertIn(f"a[{head}]", body)
        self.assertIn("Other: [redacted:Hex High Entropy String]", body)
        self.assertIn("Test: [redacted:Test Value]", body)

    def test_prose_preserves_code_blocks_inline_code_and_url_anchors(self):
        fenced = '```sh\n# verify output\ntmp=$(mktemp -d) && cp foo bar > "$tmp/out" < /dev/null\n```'
        tilde = "~~~sh\n```not a closer\ncat < in.txt > out.txt && echo #ok\n~~~~"
        outer = "````markdown\n```sh\necho a && b\n```\n````"
        inline = "`git revert <merge-commit-sha>` and ``use `a && b` <x>``"
        link = "[verification comment](https://github.com/org/repo/pull/83#issuecomment-7327087992)"
        numeric_anchor = "[step 1](https://example.com/docs/Foo_(bar)#1-setup)"
        rendered = prose(
            f"#### Details\n\n{fenced}\n\n{tilde}\n\n{outer}\n\n{inline}\n\nSee {link} and {numeric_anchor}."
        )
        self.assertIn("#### Details", rendered)
        self.assertIn(fenced, rendered)
        self.assertIn(tilde, rendered)
        self.assertIn(outer, rendered)
        self.assertIn(inline, rendered)
        self.assertIn(link, rendered)
        self.assertIn(numeric_anchor, rendered)
        self.assertNotIn("&amp;", rendered)
        self.assertNotIn("&#35;", rendered)

    def test_prose_neutralizes_references_html_and_managed_markers_round_tripping_explanation(
        self,
    ):
        source = "\n".join(
            (
                "Closes #99 and Fixes org/repo#42. <script>alert(1)</script>",
                r"Escaped \`Closes #88\` and trailing `a\` then #77.",
                "Stray ` backtick in paragraph one.",
                "",
                "Paragraph two still neutralizes #66 and has stray `.",
                START,
                END,
                "```html",
                START,
                END,
                "```",
                f"Inline `{END}` and `git revert <merge-commit-sha>` with https://github.com/org/repo/pull/83#issuecomment-123.",
                "```sh",
                "tmp=$(mktemp -d) && echo <sha>",
                "```",
            )
        )
        rendered = prose(source)
        for forbidden in ("#99", "#42", "#88", "#77", "#66", "<script>", START, END):
            self.assertNotIn(forbidden, rendered)
        self.assertIn("Closes &#35;99", rendered)
        self.assertIn("Fixes org/repo&#35;42", rendered)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", rendered)
        self.assertIn("`git revert <merge-commit-sha>`", rendered)
        self.assertIn("tmp=$(mktemp -d) && echo <sha>", rendered)
        self.assertIn("https://github.com/org/repo/pull/83#issuecomment-123", rendered)

        base, head = "a" * 40, "b" * 40
        workspace = Mock(spec=LiveWorkspace)
        section = explanation(
            {
                "run": RunState(repo="Example/Engine", base_sha=base),
                "checks": ChecksState(),
                "plan": PlanState(),
                "review": ReviewState(),
                "work": WorkState(head_sha=head),
                "implementation": f"### How you can check it\n\n{source}",
            },
            workspace,
        )
        body = replace_section("Closes #8", section)
        self.assertEqual(managed_section(body), section)
        self.assertEqual(replace_section(body, section), body)

    @patch("foreman.redaction._PUBLIC_SHAS", new_callable=set)
    @patch("foreman.redaction._TEST_VALUES", new_callable=set)
    def test_prose_redacts_secrets_and_allows_pinned_shas_inside_and_outside_code(
        self, _test_values, _public_shas
    ):
        pinned, other, secret = (
            "0123456789abcdef0123456789abcdef00000001",
            "0123456789abcdef0123456789abcdef00000002",
            "super-secret-value-575",
        )
        register_test_values([secret])
        rendered = prose(
            f"Prose {pinned} {other} {secret}\n\n"
            f"Inline `{pinned} && {other} {secret}`\n\n"
            f"```sh\n# {secret}\ngit show {pinned} && git show {other}\n```",
            allow_shas=(pinned,),
        )
        self.assertEqual(rendered.count(pinned), 3)
        self.assertNotIn(other, rendered)
        self.assertNotIn(secret, rendered)
        self.assertEqual(rendered.count("[redacted:Hex High Entropy String]"), 3)
        self.assertEqual(rendered.count("[redacted:Test Value]"), 3)
        self.assertIn(
            f"git show {pinned} && git show [redacted:Hex High Entropy String]",
            rendered,
        )

    def test_pu3_review_repairs_an_inaccurate_explanation_without_a_commit(self):
        self.check_explanation_repair(
            "The list displays each item once.", "The list displays each item twice."
        )

    def test_pass_a_blocks_an_explanation_missing_the_failure_example(self):
        self.check_explanation_repair(" Failure: two rows have the same item ID.", "")

    def check_explanation_repair(self, required, incorrect):
        examples = (
            "Success: the item appears once. Failure: two rows have the same item ID."
        )
        complete = (
            "### What changed and why\n\nThe list displays each item once.\n\n"
            "### Where it changes the drawing\n\nThe item list render step changes.\n\n"
            f"### How you can check it\n\n{examples}\n\n"
            "### How to stop or reverse it\n\nRevert the PR to restore the previous item list."
        )
        initial = complete.replace(required, incorrect)
        scripted = ScriptHandler.__call__
        read_pr = LiveForge.pull_request_for
        write_body = LiveForge.update_pull_request_body
        observed = []
        repair_heads = []

        def edit(_model, state, _instruction):
            if state["review"].findings:
                self.assertFalse(self.queued)
                self.assertEqual(self.git("status", "--porcelain"), "")
                repair_heads.append(self.git("rev-parse", "HEAD"))
                explanation = complete
            else:
                self.edit()
                explanation = initial
            return Outcome(
                "ran",
                {
                    "implementation": explanation,
                    "no_change": None,
                    "human_question": None,
                    "equivalent_mutations": [],
                },
                usage=SCRIPTED_USAGE,
            )

        def review(script, node, model, state, instruction):
            result = scripted(script, node, model, state, instruction)
            if node != "review" or "Answer pass (a) only." not in instruction:
                return result
            body = managed_section(self.pr_body)
            self.assertIn(body, instruction)
            if required not in body:
                result.output["findings"] = [
                    {
                        "id": "pr-explanation",
                        "kind": "other",
                        "ruling_id": None,
                        "weight": {
                            "path": "Pass (a) reads the incomplete explanation on the published PR.",
                            "likelihood": "some runs",
                            "cost": "wrong merge",
                        },
                        "summary": "Repair the PR explanation.",
                        "impact": "The PR may merge with incomplete or inaccurate evidence.",
                        "evidence": incorrect
                        or "The check section gives a success example and omits a failure example.",
                        "location": {"side": "head", "path": "items.txt", "line": None},
                        "demonstration": None,
                        "cites": None,
                    }
                ]
            return result

        def write(forge, repo, pull, body):
            write_body(forge, repo, pull, body)
            observed.append(("write", pull.headRefOid, body))

        def read(forge, repo, branch):
            pull = read_pr(forge, repo, branch)
            if observed:
                observed.append(("read", pull.headRefOid, pull.body))
            return pull

        with (
            patch.object(ScriptHandler, "__call__", review),
            patch.object(LiveForge, "pull_request_for", read),
            patch.object(LiveForge, "update_pull_request_body", write),
        ):
            result = self.walk(model_edit=edit, reviews=["approve", "approve"])
        self.assertEqual(result["stop"], "merged")
        [head] = self.created
        self.assertEqual(repair_heads, [head])
        self.assertEqual(self.published_heads, [head, head])
        self.assertEqual(
            (self.remote_head(), self.git("rev-list", "--count", "main..HEAD")),
            (head, "1"),
        )
        self.assertEqual(
            observed[:2], [("write", head, self.pr_body), ("read", head, self.pr_body)]
        )
        self.assertEqual(sum(action == "write" for action, _, _ in observed), 1)
        self.assertIn(examples, self.pr_body)
        if incorrect:
            self.assertNotIn(incorrect, self.pr_body)

    def test_pu3_explanation_repair_reads_back_and_preserves_other_body_text(self):
        self.queue_merges = False
        state = self.walk()
        first = managed_section(self.pr_body)
        for heading in HEADINGS:
            self.assertIn(f"### {heading}", first)
        self.assertIn("changes no Foreman stage", first)
        self.assertIn(state["work"].head_sha, first)
        calls = [call for call in self.calls if call["node"] in {"implement", "review"}]
        self.assertEqual(
            [call["node"] for call in calls],
            ["implement", "review", "review", "review"],
        )
        self.assertIn(first, calls[1]["instruction"])

        references = ["Closes #8", "Closes #101", "Closes #102"]
        notes = "### Plan check notes\n\n- Keep the existing names."
        preserved = "\n".join(references) + f"\n\n{notes}"
        self.pr_body = f"{preserved}\n\n{first}"
        workspace, forge = LiveWorkspace(self.checkout), LiveForge()
        run = SimpleNamespace(workspace=workspace, forge=forge)

        def read():
            return forge.pull_request_for(REPO, self.branch)

        repaired = {
            **state,
            "implementation": "### What changed and why\n\nShow each item only once.",
        }
        original = self.subprocess
        writes = []

        def connection_drops(command, **kwargs):
            response = original(command, **kwargs)
            if (
                command[:3] == ["gh", "api", "repos/Example/Engine/pulls/12"]
                and "PATCH" in command
            ):
                writes.append(command)
                return subprocess.CompletedProcess(
                    command, 1, "", "HTTP 504 Temporary failure"
                )
            return response

        with patch_github.transport(connection_drops):
            self.assertEqual(publish_pr(repaired, run, references, bool, read), {})
            self.assertEqual(publish_pr(repaired, run, references, bool, read), {})
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.remote_head(), state["work"].head_sha)
        self.assertTrue(self.pr_body.startswith(preserved + "\n\n"))
        self.assertIn("Show each item only once.", managed_section(self.pr_body))
        self.assertNotIn(first, self.pr_body)

    def test_pu3_unobserved_body_write_does_not_publish(self):
        self.queue_merges = False
        state = self.walk()
        run = SimpleNamespace(workspace=LiveWorkspace(self.checkout), forge=LiveForge())

        def read():
            return run.forge.pull_request_for(REPO, self.branch)

        with patch.object(run.forge, "update_pull_request_body"):
            result = publish_pr(
                {**state, "implementation": "Revised prose"},
                run,
                ["Closes #8"],
                bool,
                read,
            )
        self.assertEqual(result["stop"], "publication_unreconciled")

    def test_pu4_stage_ownership_uses_both_renamed_paths_and_reports_unknown(self):
        from docs.graph.blueprint import pr_drawings as projector

        target = projector.load_target()
        graph = projector.project
        with patch.object(
            projector,
            "project",
            side_effect=AssertionError("No stage needs projection"),
        ) as compile_graph:
            empty = projector.render_affected(
                target, target, ["docs/graph/blueprint/glossary.md"], compile_graph
            )
        self.assertEqual(empty, {"stages": {}, "unknown": []})
        for path in ("src/foreman/stages/implement.md", "src/foreman/workspace.py"):
            file = self.checkout / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(path)
        self.git("add", "src")
        self.git("commit", "-m", "Paths to change")
        base = self.git("rev-parse", "HEAD")
        self.git(
            "mv", "src/foreman/stages/implement.md", "src/foreman/stages/unknown.md"
        )
        (self.checkout / "src/foreman/workspace.py").write_text("updated")
        self.git("add", "src")
        self.git("commit", "-m", "Change shared source and rename prompt")
        head = self.git("rev-parse", "HEAD")
        workspace = LiveWorkspace(self.checkout)
        paths = sorted(workspace.changed_files(base, head))
        result = projector.render_affected(target, target, paths, graph)
        self.assertEqual(set(result["stages"]), {"implement", "spec", "verify"})
        self.assertEqual(result["unknown"], ["src/foreman/stages/unknown.md"])
        approved = "flowchart TD\n    a[Approved step]"
        with (
            patch.object(
                workspace,
                "run",
                side_effect=lambda command, *, base, log: log(json.dumps(result)) or 0,
            ),
            patch.object(
                workspace, "tracked_file", return_value=approved.encode()
            ) as read,
        ):
            body = drawings(
                workspace, "bookout-labs/tools", base, head, setup_base=base
            )
        self.assertIn(f"Implement · Approved drawing · `{base}`", body)
        self.assertIn(f"Implement · Drawing from checked code · `{head}`", body)
        self.assertIn("Approved step", body)
        self.assertIn("Mutations caught", body)
        self.assertIn(
            "could not determine which stages own src/foreman/stages/unknown.md", body
        )
        read.assert_any_call(base, "docs/graph/blueprint/views/stages/implement.mmd")

    def test_slice_heads_remain_pinnable_after_empty_slice_and_combined_repair(self):
        from foreman.slices import prefix
        from foreman.state import PlanState, ReviewState, RunState

        base = self.git("rev-parse", "HEAD")
        workspace = LiveWorkspace(self.checkout)
        workspace.create_branch(self.branch, "main", pinned=base)
        (self.checkout / "items.txt").write_text("First checked slice\n")
        workspace.commit("First slice\n\nForeman-Slice: #101")
        first = self.git("rev-parse", "HEAD")
        self.git("push", "origin", self.branch)
        workspace.commit("Already holds\n\nForeman-Slice: #102", allow_empty=True)
        second = self.git("rev-parse", "HEAD")
        self.assertEqual(workspace.tree(second), workspace.tree(first))
        (self.checkout / "items.txt").write_text("Combined review fix\n")
        workspace.commit("Review fix")
        fixed = self.git("rev-parse", "HEAD")
        self.git("push", "origin", self.branch)
        state = {
            "run": RunState(
                base_sha=base, request=f"Issue\n\nlarge plan {base} plan.yaml"
            ),
            "plan": PlanState(
                batch_issues=[101, 102], slices=[EMPTY_SLICE, EMPTY_SLICE]
            ),
            "checks": ChecksState(),
            "review": ReviewState(),
        }
        self.assertEqual(prefix(workspace, state, fixed), [(101, first), (102, second)])
        consumer = self.checkout.parent / "consumer"
        self.git("init", str(consumer))
        self.git("-C", str(consumer), "fetch", str(self.remote), first)
        self.assertEqual(
            self.git("-C", str(consumer), "rev-parse", "FETCH_HEAD"), first
        )
        self.assertEqual(
            self.git("-C", str(consumer), "show", "FETCH_HEAD:items.txt"),
            "First checked slice",
        )

    def test_new_branch_uses_origin_with_stale_missing_or_detached_local_base(self):
        for kind in ("stale", "missing", "newer", "divergent"):
            with self.subTest(kind=kind):
                self.reset_fixture()
                local = self.git("rev-parse", "main")
                tip = self.advance_origin()
                if kind != "stale":
                    detached = tip if kind == "newer" else local
                    if kind in ("newer", "divergent"):
                        detached = self.git(
                            "commit-tree",
                            "HEAD^{tree}",
                            "-p",
                            detached,
                            "-m",
                            "Detached",
                        )
                    self.git("switch", "--detach", detached)
                    if kind == "missing":
                        self.git("branch", "-d", "main")
                before = self.git("rev-parse", "HEAD")
                result = self.walk()
                self.assertEqual(result["stop"], "merged")
                self.assertEqual(result["work"].attempt_head, tip)
                self.assertEqual(self.git("rev-parse", "HEAD^"), tip)
                self.assertEqual(self.git("rev-parse", before), before)
                if kind != "missing":
                    self.assertEqual(self.git("rev-parse", "main"), local)

    def test_a_new_run_never_meets_an_earlier_runs_branch(self):
        """An earlier run of the issue left its branch a commit past the pinned base, with the checkout on it or on main. The
        new run builds on a branch of its own, so prepare's leftover-branch git_failed halts are unreachable for it."""
        for checkout in ("main", "earlier branch"):
            with self.subTest(checkout=checkout):
                self.reset_fixture()
                earlier = self.git(
                    "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Earlier run"
                )
                leftover = self.branch
                self.git("branch", leftover, earlier)
                if checkout != "main":
                    self.git("switch", "-q", leftover)
                self.branch, self.ref = (
                    "8-list-items-once-ffffffff",
                    "refs/heads/8-list-items-once-ffffffff",
                )
                with patch(
                    "foreman.delivery.uuid4", return_value=SimpleNamespace(hex="f" * 32)
                ):
                    result = self.walk()
                self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
                self.assertEqual(result["work"].branch, self.branch)
                self.assertEqual(self.git("rev-parse", leftover), earlier)

    def test_creation_uses_resolved_sha_even_if_shared_remote_ref_moves(self):
        old = self.git("rev-parse", "main")
        tip = self.advance_origin()
        original = LiveWorkspace._git

        def moving(workspace, *args, **kwargs):
            value = original(workspace, *args, **kwargs)
            if args[:2] == ("rev-parse", "--verify"):
                self.git("update-ref", "refs/remotes/origin/main", old)
            return value

        with patch.object(LiveWorkspace, "_git", moving):
            LiveWorkspace(self.checkout).create_branch(self.branch, "main")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)

    def test_prepare_crash_and_checkpoint_resume_keep_selected_parent(self):
        for checkpointed in (False, True):
            with self.subTest(checkpointed=checkpointed):
                self.reset_fixture()
                tip = self.advance_origin()
                original = (
                    LiveWorkspace.create_branch
                    if not checkpointed
                    else LiveWorkspace.commit
                )

                def crash(
                    *args, checkpointed=checkpointed, original=original, **kwargs
                ):
                    if not checkpointed:
                        original(*args, **kwargs)
                    raise SystemExit("crash")

                method = "commit" if checkpointed else "create_branch"
                with (
                    patch.object(LiveWorkspace, method, crash),
                    self.assertRaises(SystemExit),
                ):
                    self.walk(self.edit if checkpointed else self.no_worker)
                self.advance_origin()
                result = self.walk(self.no_worker if checkpointed else self.edit)
                self.assertEqual(result["stop"], "merged")
                self.assertEqual(result["work"].attempt_head, tip)
                self.assertEqual(self.git("rev-parse", "HEAD^"), tip)

    def test_incompatible_existing_branch_is_not_adopted(self):
        for kind in ("orphan", "stale", "extra"):
            with self.subTest(kind=kind):
                self.reset_fixture()
                if kind == "orphan":
                    self.git("switch", "--orphan", self.branch)
                    self.git("commit", "--allow-empty", "-m", "Unrelated")
                else:
                    self.git("switch", "-c", self.branch)
                    if kind == "extra":
                        self.git(
                            "commit", "--allow-empty", "-m", "Unrelated extra commit"
                        )
                existing = self.git("rev-parse", "HEAD")
                self.git("switch", "main")
                tip = self.advance_origin()
                before = LiveWorkspace(self.checkout).inspect()
                result = self.walk(self.no_worker)
                self.assertEqual(result["stop"], "git_failed")
                self.assertEqual(LiveWorkspace(self.checkout).inspect(), before)
                for detail in (
                    self.branch,
                    existing,
                    "origin/main",
                    tip,
                    "Checkout preserved",
                    "Switch to",
                    "delete",
                ):
                    self.assertIn(detail, result["halt_detail"])

    def test_existing_branch_at_origin_is_adopted_from_divergent_detached_head(self):
        tip = self.advance_origin()
        self.git("branch", self.branch, tip)
        detached = self.git(
            "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Divergent"
        )
        self.git("switch", "--detach", detached)
        result = self.walk()
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(result["work"].attempt_head, tip)

    def test_prepare_transport_failures_do_not_use_cached_base(self):
        for kind in ("missing", "absent", "auth", "timeout"):
            with self.subTest(kind=kind):
                self.reset_fixture()
                self.git("fetch", "origin", "main")
                before = LiveWorkspace(self.checkout).inspect()
                original = LiveWorkspace._git

                def failing(workspace, *args, kind=kind, original=original, **kwargs):
                    if args[0] == "fetch" and kind in ("auth", "timeout"):
                        raise WorkspaceError(
                            "App authentication denied"
                            if kind == "auth"
                            else "git fetch timed out"
                        )
                    return original(workspace, *args, **kwargs)

                if kind == "missing":
                    self.git(
                        "--git-dir",
                        str(self.remote),
                        "update-ref",
                        "-d",
                        "refs/heads/main",
                    )
                elif kind == "absent":
                    self.git("remote", "remove", "origin")
                with patch.object(LiveWorkspace, "_git", failing):
                    result = self.walk(self.no_worker)
                self.assertEqual(result["stop"], "git_failed")
                self.assertEqual(LiveWorkspace(self.checkout).inspect(), before)
                self.assertEqual(
                    self.git("for-each-ref", "--format=%(refname)", self.ref), ""
                )

    def test_admission_re_reads_an_unanswered_base_fetch_once(self):
        for responses, stop, waits in (
            ([502, None], "merged", 1),
            ([502, 502], "git_failed", 1),
            ([403], "git_failed", 0),
        ):
            with self.subTest(responses=responses):
                self.reset_fixture()
                base = self.advance_origin()
                fetches = []
                pin_base = LiveWorkspace.pin_base

                def run(command, *, fetches=fetches, responses=responses, **kwargs):
                    if command[0] == "git" and "--refmap=" in command:
                        status = responses[len(fetches)]
                        fetches.append(status)
                        if status is not None:
                            return subprocess.CompletedProcess(
                                command, 128, b"", f"fatal: HTTP {status}".encode()
                            )
                    return self.subprocess(command, **kwargs)

                def pin(workspace, branch, *, observe=None, pin_base=pin_base):
                    with patch("foreman.workspace.subprocess.run", side_effect=run):
                        return pin_base(workspace, branch, observe=observe)

                with patch.object(LiveWorkspace, "pin_base", pin):
                    result = self.walk()
                self.assertEqual(result["stop"], stop, result.get("halt_detail"))
                self.assertEqual(fetches, responses)
                self.assertEqual(
                    [call.args for call in self.git_wait.call_args_list],
                    [(30,)] * waits,
                )
                if stop == "merged":
                    self.assertEqual(result["run"].base_sha, base)
                else:
                    self.assertEqual(result["steps"], ["triage.admit"])
                    self.assertFalse(result.get("attempts"))
                    self.assertEqual(self.created, [])

    def test_a_file_the_worker_deletes_is_committed_and_published(self):
        (self.checkout / "obsolete.md").write_text("old\n")
        self.git("add", "obsolete.md")
        self.git("commit", "-m", "Obsolete")
        self.git("push", "origin", self.base)

        def edit():
            (self.checkout / "obsolete.md").unlink()
            self.edit()

        result = self.walk(edit)
        self.assertEqual(result["stop"], "merged")
        head = result["work"].head_sha
        self.assertEqual(
            self.git("ls-tree", "-r", "--name-only", head).split(),
            [VERIFY_SKILL_PATH, CONTRACT_PATH, PROOF_LAUNCHER, "items.txt"],
        )
        self.assertIn(head, self.git("ls-remote", "origin"))

    def test_two_review_rounds_keep_the_checked_tree_while_origin_advances(self):
        heads = []

        def edit():
            heads.append(self.git("rev-parse", "HEAD"))
            (self.checkout / "src").mkdir(exist_ok=True)
            (self.checkout / "src/items.py").write_text("one\n" * len(heads))
            self.edit()

        original = LiveWorkspace.create_branch
        prepares = []

        def prepare(workspace, branch, base, *, pinned=""):
            if prepares:
                self.advance_origin()
            prepares.append(branch)
            return original(workspace, branch, base, pinned=pinned)

        with patch.object(LiveWorkspace, "create_branch", prepare):
            result = self.walk(edit, reviews=["changes", "approve"])
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(len(heads), 2)
        self.assertEqual(result["work"].attempt_head, heads[1])
        self.assertEqual(self.git("rev-parse", "HEAD^"), heads[1])
        self.assertEqual(
            result["checks"].checked_tree, self.git("rev-parse", "HEAD^{tree}")
        )

    def test_depth_one_without_local_base_prepares_and_reconciles_at_the_pin(self):
        tip = self.advance_origin()
        shallow = self.checkout.parent / "shallow"
        self.git(
            "clone", "--depth=1", "--branch=main", self.remote.as_uri(), str(shallow)
        )
        workspace = LiveWorkspace(shallow)
        workspace._git("switch", "--detach")
        workspace._git("branch", "-d", "main")
        workspace.create_branch(self.branch, "main")
        self.assertEqual(workspace.inspect().head, tip)
        old = self.git("rev-parse", "main")
        self.git("--git-dir", str(self.remote), "update-ref", "refs/heads/main", old)
        before = workspace.inspect()
        self.assertIsNone(workspace.reconcile(tip, self.branch, tip))
        self.assertEqual(workspace.inspect(), before)

    def test_rewritten_origin_keeps_checkout_and_comparison_at_the_pin(self):
        parent = self.advance_origin()
        workspace = LiveWorkspace(self.checkout)
        workspace.create_branch(self.branch, "main")
        self.edit()
        before = workspace.inspect()
        old = self.git("rev-parse", "main")
        self.git("--git-dir", str(self.remote), "update-ref", "refs/heads/main", old)
        unrelated = self.git("commit-tree", "HEAD^{tree}", "-m", "Unrelated")
        self.git("--git-dir", str(self.remote), "fetch", str(self.checkout), unrelated)
        self.git(
            "--git-dir", str(self.remote), "update-ref", "refs/heads/main", unrelated
        )
        candidate = workspace.reconcile(parent, self.branch, parent)
        self.assertIsNotNone(candidate)
        self.assertEqual(workspace.inspect(), before)

    def test_refresh_adopts_only_the_observed_remote_repair(self):
        self.walk()
        repaired = self.checkout.parent / "repair"
        run_subprocess(
            ["git", "clone", str(self.remote), str(repaired)],
            check=True,
            capture_output=True,
        )
        run_subprocess(
            ["git", "switch", self.branch],
            cwd=repaired,
            check=True,
            capture_output=True,
        )
        (repaired / "repair.txt").write_text("external repair")
        for args in [
            ("config", "user.name", "Repair"),
            ("config", "user.email", "repair@example.com"),
            ("add", "repair.txt"),
            ("-c", "commit.gpgsign=false", "commit", "-m", "Repair"),
            ("push", "origin", self.branch),
        ]:
            run_subprocess(
                ["git", *args], cwd=repaired, check=True, capture_output=True
            )
        head = self.remote_head()
        self.advance_origin()
        workspace = LiveWorkspace(self.checkout)
        before = workspace.inspect().head
        workspace.create_branch(self.branch, "main")
        self.assertEqual(workspace.inspect().head, before)
        with self.assertRaisesRegex(WorkspaceError, "changed during fetch"):
            LiveWorkspace(self.checkout).refresh(self.branch, before)
        self.assertEqual(LiveWorkspace(self.checkout).inspect().head, before)
        LiveWorkspace(self.checkout).refresh(self.branch, head)
        self.advance_origin()
        workspace.create_branch(self.branch, "main")
        self.assertEqual(LiveWorkspace(self.checkout).inspect().head, head)
        self.assertEqual((self.checkout / "repair.txt").read_text(), "external repair")

    def test_graph_commits_and_pushes_before_opening_one_pull_request(self):
        for family, email in (
            ("gpt", "noreply@openai.com"),
            ("claude", "noreply@anthropic.com"),
            ("grok", "noreply@x.ai"),
        ):
            with self.subTest(family=family):
                self.reset_fixture()
                self.git("switch", "-c", "unrelated")
                self.git("commit", "--allow-empty", "-m", "Unrelated change")
                result = self.walk(family=family)
                self.assertEqual(result.get("merge", MergeState()).status, "merged")
                self.assertEqual(
                    self.remote_head(), result.get("work", WorkState()).head_sha
                )
                self.assertEqual(result["checks"].verified_head, self.remote_head())
                self.assertEqual(self.created, [self.remote_head()])
                self.assertEqual(
                    self.git("rev-parse", f"{self.ref}^"),
                    self.git("--git-dir", str(self.remote), "rev-parse", self.base),
                )
                self.assertEqual(
                    self.git(
                        "--git-dir", str(self.remote), "show", f"{self.ref}:items.txt"
                    ),
                    "one",
                )
                message = self.git("show", "-s", "--format=%B", "HEAD")
                self.assertLessEqual(len(message.splitlines()[0]), 72)
                self.assertTrue(
                    message.endswith(
                        f"Co-Authored-By: {result['models_used']['implement']} <{email}>"
                    )
                )

    def test_commit_message_supports_gemini_and_every_family(self):
        self.assertEqual(set(COAUTHOR_EMAILS), FAMILIES)
        state = {
            "run": RunState(issue=8, request="List items once"),
            "plan": PlanState(),
        }
        message = commit_message(state, "gemini-4-neon-high")
        self.assertEqual(
            message,
            "8: List items once\n\nCo-Authored-By: gemini-4-neon-high <noreply@google.com>",
        )

    def test_a_cancel_at_the_repair_gate_closes_the_pull_request_and_keeps_its_branch(
        self,
    ):
        """A cancellation after publication closes the run's open PR with one cancellation comment. The close leaves the branch,
        with a person's commit on it (DQ2). A PR that is no longer open is left alone."""
        for closed in (False, True):
            with self.subTest(already_closed=closed):
                self.reset_fixture()
                questions = iter((None, "Which sort order should the repair keep?"))
                paused = self.walk(
                    reviews=["changes"],
                    ask=lambda *, questions=questions: next(questions),
                )
                self.assertEqual(paused["stop"], "needs_human")
                parent = self.remote_head()
                person = self.git(
                    "commit-tree",
                    f"{parent}^{{tree}}",
                    "-p",
                    parent,
                    "-m",
                    "A person's fix",
                )
                self.git("push", "origin", f"{person}:{self.ref}")
                self.closed = closed
                marker = re.search(
                    r"foreman answer [0-9a-f-]{71}", paused["halt_detail"]
                )
                assert marker is not None
                self.comments.append(f"{marker[0]}\ncancel")
                result = self.walk(answer="cancel")
                self.assertEqual(
                    (result["stop"], result.get("halt")), ("cancelled", None)
                )
                self.assertEqual((self.closed, self.remote_head()), (True, person))
                # The PR keeps Verify's evidence comment and gains only the cancellation.
                self.assertEqual(
                    [
                        comment
                        for comment in self.pr_comments
                        if not comment.startswith("Verify evidence.")
                    ],
                    [] if closed else [f"{CANCELLATION}\n\n{CLOSE_MARKER}"],
                )

    def test_second_attempt_adds_a_commit_to_the_same_pull_request(self):
        edits = iter(("one\n", "two\n"))
        result = self.walk(
            lambda: (self.checkout / "items.txt").write_text(next(edits)),
            ["changes", "approve"],
        )
        self.assertEqual(result.get("merge", MergeState()).status, "merged")
        first, second = self.published_heads
        self.assertEqual(self.created, [first])
        self.assertEqual(second, self.remote_head())
        self.assertEqual(
            self.git("--git-dir", str(self.remote), "rev-parse", f"{self.ref}^"), first
        )
        self.assertEqual(
            self.git("--git-dir", str(self.remote), "show", f"{self.ref}:items.txt"),
            "two",
        )

    def test_pre_edit_quota_falls_over_before_checking_changes(self):
        calls = []

        def edit():
            calls.append(1)
            if len(calls) == 1:
                return Outcome("quota", usage=SCRIPTED_USAGE)
            self.edit()

        result = self.walk(edit)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(
            [a["outcome"] for a in result["attempts"] if a["stage"] == "implement"],
            ["quota", "ran"],
        )

    def test_no_change_with_evidence_on_a_first_attempt_stops_without_pushing(self):
        evidence = "items.txt already lists each item once on the pinned base."
        result = self.walk(lambda: None, no_change=lambda: evidence)
        self.assertEqual(result.get("stop"), "no_change")
        self.assertIsNone(result.get("halt"))
        self.assertEqual(result.get("halt_detail"), evidence)
        self.assertEqual(
            [a["stage"] for a in result["attempts"]],
            ["triage", "spec_check", "implement"],
        )
        self.assertEqual(self.git("ls-remote", "origin", self.ref), "")
        self.assertEqual(self.created, [])

    def answer(self, edit, no_change):
        """A builder answer in its own session, so dispatch can repair an invalid one there."""
        edit()
        return Outcome(
            "ran",
            {
                "implementation": "diff",
                "no_change": no_change,
                "human_question": None,
                "equivalent_mutations": [],
            },
            usage=SCRIPTED_USAGE,
            session_id=BUILDER_SESSION,
            totals=TOTALS,
        )

    def test_an_invalid_no_change_answer_gets_one_repair_turn_and_no_gate(self):
        # IM8: edit's own check rejects the answer, so the builder repairs it once in its session.
        def commit_edit():
            self.edit()
            self.worker_commit()

        for name, edit, claim, error in (
            (
                "clean tree without evidence",
                lambda: None,
                None,
                "no_change: the tree has no edits.",
            ),
            (
                "committed edits with evidence",
                commit_edit,
                "The acceptance already holds.",
                "no_change: the tree has edits",
            ),
        ):
            with self.subTest(name):
                self.reset_fixture()
                edits, claims, repairs = (
                    iter((edit, self.edit)),
                    iter((claim, None)),
                    [],
                )

                def build(
                    model,
                    state,
                    instruction,
                    *,
                    claims=claims,
                    edits=edits,
                    repairs=repairs,
                ):
                    plan = state["dispatch_plan"]
                    repairs.append((plan.get("repair"), resume_id(plan)))
                    return self.answer(next(edits), next(claims))

                result = self.walk(model_edit=build)
                self.assertEqual(
                    result["stop"],
                    "dirty_worktree" if edit is commit_edit else "merged",
                )
                if edit is commit_edit:
                    self.assertFalse(self.created)
                (first, opened), (repair, resumed) = repairs
                self.assertEqual((first, opened), (None, None))
                self.assertIn(error, repair)
                self.assertEqual(resumed, BUILDER_SESSION)
                self.assertEqual(
                    [a["stage"] for a in result["attempts"]].count("implement"), 2
                )
                self.assertEqual(result["plan"].human_qa, [])

    def test_a_second_invalid_no_change_answer_stops_with_invalid_output(self):
        def draft():
            (self.checkout / "draft.txt").write_text("draft\n")

        def revert():
            (self.checkout / "draft.txt").unlink()

        def nothing():
            return None

        repaired = "no_change: a repair cannot report no_change."
        for name, edits, claims, reviews, error, published in (
            (
                "clean tree without evidence",
                (nothing, nothing),
                (None, None),
                None,
                "no_change: the tree has no edits.",
                0,
            ),
            (
                "no_change on a review repair",
                (self.edit, nothing, nothing),
                (
                    None,
                    "The finding is already fixed.",
                    "The finding is already fixed.",
                ),
                ["changes"],
                repaired,
                1,
            ),
            (
                "no_change after a failed check",
                (draft, revert, nothing),
                (None, "The check already passes.", "The check already passes."),
                None,
                repaired,
                0,
            ),
        ):
            with self.subTest(name):
                self.reset_fixture()
                steps, answers = iter(edits), iter(claims)
                result = self.walk(
                    reviews=reviews,
                    model_edit=lambda model, state, instruction, *, answers=answers, steps=steps: (
                        self.answer(next(steps), next(answers))
                    ),
                )
                self.assertEqual(
                    (result["stop"], result.get("halt")),
                    ("invalid_output", "invalid_output"),
                )
                self.assertIn(error, result["halt_detail"])
                self.assertEqual(
                    [a["stage"] for a in result["attempts"]].count("implement"),
                    len(edits),
                )
                self.assertEqual(result["plan"].human_qa, [])
                self.assertEqual(len(self.created), published)
                if not published:
                    self.assertEqual(self.git("ls-remote", "origin", self.ref), "")

    def test_a_checkout_curated_to_the_attempt_parent_asks_the_builder_again(self):
        def edit():
            self.edit()
            self.worker_commit()
            (self.checkout / "extra.txt").write_text("uncommitted\n")

        rejected = self.walk(edit)
        self.assertEqual(rejected["stop"], "dirty_worktree")
        (self.checkout / "extra.txt").unlink()
        self.git("reset", "--keep", "main")
        emptied = self.walk(self.no_worker)
        self.assertEqual(emptied["stop"], "implementation_rejected")
        self.assertIn("none of the edits the builder returned", emptied["halt_detail"])
        result = self.walk(self.edit)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual([a["stage"] for a in result["attempts"]].count("implement"), 2)

    def worker_commit(self, message=None):
        self.git("add", "--all")
        self.git(
            "commit",
            "-m",
            message
            or "Worker change\n\nCo-Authored-By: gpt-6.1-sol-high <noreply@openai.com>",
        )

    def test_worker_commits_are_preserved_without_publication(self):
        for kind in ("empty", "clean descendant", "dirty descendant", "detached"):
            with self.subTest(kind=kind):
                self.reset_fixture()

                def edit(*, kind=kind):
                    if kind == "empty":
                        self.git("commit", "--allow-empty", "-m", "Out-of-band commit")
                    else:
                        self.edit()
                        self.worker_commit()
                    if kind == "dirty descendant":
                        (self.checkout / "extra.txt").write_text("uncommitted")
                    if kind == "detached":
                        self.git("switch", "--detach")

                result = self.walk(edit)
                self.assertEqual(
                    result["stop"],
                    "implementation_rejected"
                    if kind == "detached"
                    else "dirty_worktree",
                )
                before = (
                    self.git("rev-parse", "HEAD"),
                    self.git("status", "--porcelain"),
                )
                again = self.walk(self.no_worker)
                self.assertEqual(again["attempts"], result["attempts"])
                self.assertEqual(
                    (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")),
                    before,
                )
                self.assertFalse(self.created)
                self.assertEqual(self.git("ls-remote", "origin", self.ref), "")

    def scratch_policy(self):
        (self.checkout / ".gitignore").write_text("evidence/\n*.log\nnested/cache/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "Declare disposable paths")
        self.git("push", "origin", "main")

    def test_118_tree_rejects_edits_and_commits_then_resumes(self):
        paths = (
            "README.md",
            "diff-check.txt",
            "direct-unit-tests.txt",
            "evals-offline.txt",
            "evals-provider.txt",
            "evals.txt",
            "grant-green.txt",
            "grant-red.txt",
            "newline-red.txt",
            "offline-bootstrap/sitecustomize.py",
            "pyright.txt",
            "quoted-operator-red.txt",
            "run-eval-provider.py",
            "run-unit-tests.py",
            "runner-checks.txt",
            "unit-tests-final.txt",
        )
        for mode in ("staged", "tracked"):
            with self.subTest(mode=mode):
                self.reset_fixture()
                self.scratch_policy()
                if mode == "tracked":
                    (self.checkout / "evidence").mkdir()
                    (self.checkout / "evidence/README.md").write_text("previous\n")
                    self.git("add", "-f", "evidence/README.md")
                    self.git("commit", "-m", "Old scratch")
                    self.git("push", "origin", "main")

                def edit(*, mode=mode):
                    self.edit()
                    for name in paths:
                        path = self.checkout / "evidence" / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("scratch\n")
                    if mode in ("staged", "tracked"):
                        self.git("add", "-f", "evidence")

                result = self.walk(edit)
                self.assertEqual(result["stop"], "implementation_rejected")
                for name in paths:
                    self.assertIn("evidence/" + name, result["halt_detail"])
                    self.assertTrue((self.checkout / "evidence" / name).is_file())
                self.assertFalse(self.created)
                again = self.walk(self.no_worker)
                self.assertEqual(again["stop"], "implementation_rejected")
                self.assertEqual(again["attempts"], result["attempts"])
                for name in paths:
                    (self.checkout / "evidence" / name).unlink()
                if mode in ("staged", "tracked"):
                    self.git("add", "--all")
                resumed = self.walk(self.no_worker)
                self.assertEqual(resumed["stop"], "merged")
                self.assertEqual(
                    resumed["attempts"][: len(result["attempts"])], result["attempts"]
                )

    def test_ignored_runtime_and_local_files_never_enter_the_commit(self):
        self.reset_fixture()
        self.scratch_policy()
        ignore = self.checkout / ".gitignore"
        ignore.write_text(ignore.read_text() + ".venv/\n__pycache__/\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "Runtime ignores")
        self.git("push", "origin", "main")
        (self.checkout / ".git/info/exclude").write_text(".env\n.DS_Store\n")
        paths = (
            ".venv/bin/python",
            "__pycache__/m.cpython-312.pyc",
            ".env",
            ".DS_Store",
            "evidence/run.log",
        )

        def edit():
            self.edit()
            for name in paths:
                file = self.checkout / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("local")

        result = self.walk(edit)
        self.assertEqual(result["stop"], "merged")
        files = self.git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
        for name in paths:
            self.assertNotIn(name, files)
            self.assertTrue((self.checkout / name).is_file())

    def test_reconcile_uses_remote_base_when_local_base_differs(self):
        self.scratch_policy()
        self.git("switch", "-c", self.branch)
        self.git("branch", "-f", "main", "HEAD^")

        def edit():
            self.edit()
            (self.checkout / "evidence").mkdir()
            (self.checkout / "evidence/scratch").touch()
            self.git("add", "-f", "evidence/scratch")

        self.assertEqual(self.walk(edit)["stop"], "implementation_rejected")

    def test_deleting_tracked_scratch_is_allowed(self):
        self.reset_fixture()
        self.scratch_policy()
        file = self.checkout / "evidence/old.log"
        file.parent.mkdir()
        file.write_text("old scratch")
        self.git("add", "-f", "evidence/old.log")
        self.git("commit", "-m", "Old scratch")
        self.git("push", "origin", "main")

        def edit():
            self.edit()
            file.unlink()

        self.assertEqual(self.walk(edit)["stop"], "merged")
        self.assertNotIn(
            "evidence/old.log",
            self.git("ls-tree", "-r", "--name-only", "HEAD").splitlines(),
        )

    def test_nested_ignore_and_negation_ignore_local_excludes(self):
        self.scratch_policy()
        directory = self.checkout / "nested"
        directory.mkdir()
        (directory / ".gitignore").write_text("*.tmp\n!keep.tmp\n")
        self.git("add", "nested/.gitignore")
        self.git("commit", "-m", "Nested policy")
        self.git("push", "origin", "main")
        (self.checkout / ".git/info/exclude").write_text("items.txt\n")

        def edit():
            self.edit()
            (directory / "drop.tmp").write_text("scratch")
            self.git("add", "-f", "nested/drop.tmp")
            (directory / "keep.tmp").write_text("deliverable")

        rejected = self.walk(edit)
        self.assertEqual(rejected["stop"], "implementation_rejected")
        self.assertIn("nested/drop.tmp", rejected["halt_detail"])
        self.assertNotIn("keep.tmp", rejected["halt_detail"])
        self.assertNotIn("items.txt", rejected["halt_detail"])
        (directory / "drop.tmp").unlink()
        self.git("add", "--all")
        self.assertEqual(self.walk(self.no_worker)["stop"], "merged")
        self.assertNotIn(
            "items.txt", self.git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
        )

    def test_ignore_policy_comes_from_merge_base_and_handles_odd_paths(self):
        self.scratch_policy()

        def edit():
            self.edit()
            (self.checkout / ".gitignore").write_text("!evidence/\n!*.log\nitems.txt\n")
            (self.checkout / "odd\nname.log").write_text("scratch")
            (self.checkout / ":!x.log").write_text("scratch")
            self.git("add", "--all")

        result = self.walk(edit)
        self.assertEqual(result["stop"], "implementation_rejected")
        self.assertIn(repr("odd\nname.log"), result["halt_detail"])
        self.assertIn(":!x.log", result["halt_detail"])
        self.assertNotIn("'items.txt'", result["halt_detail"])

    def test_reconciled_candidate_mutation_is_rejected_before_publication(self):
        original = LiveWorkspace.reconcile

        def mutate(workspace, *args, **kwargs):
            candidate = original(workspace, *args, **kwargs)
            (self.checkout / "extra.txt").write_text("later")
            self.worker_commit()
            return candidate

        with patch.object(LiveWorkspace, "reconcile", mutate):
            result = self.walk(self.edit)
        self.assertEqual(result["stop"], "dirty_worktree")
        self.assertIn("edits changed after reconciliation", result["halt_detail"])
        self.assertFalse(self.created)

    def test_large_candidate_is_published_at_its_checked_tree(self):
        result = self.walk(
            lambda: (self.checkout / "items.txt").write_text("one\n" * 401)
        )
        self.assertEqual(result["stop"], "merged")
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.assertEqual(result["work"].candidate, {"tree": tree})
        self.assertEqual(result["checks"].checked_tree, tree)
        self.assertEqual(self.created, [result["work"].head_sha])

    def test_changed_candidate_cannot_commit_after_its_check(self):
        with patch.object(
            LiveWorkspace, "commit", side_effect=SystemExit("before commit")
        ):
            with self.assertRaises(SystemExit):
                self.walk(self.edit)
        head = self.git("rev-parse", "HEAD")
        (self.checkout / "new-deliverable.md").write_text("oversized\n" * 401)
        result = self.walk(self.no_worker)
        self.assertEqual(result["stop"], "dirty_worktree")
        self.assertIn("edits differ from the checked tree", result["halt_detail"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.created)

    def test_missing_checkpointed_edits_cannot_commit(self):
        with patch.object(
            LiveWorkspace, "commit", side_effect=SystemExit("before commit")
        ):
            with self.assertRaises(SystemExit):
                self.walk(self.edit)
        (self.checkout / "items.txt").unlink()
        head = self.git("rev-parse", "HEAD")
        result = self.walk(self.no_worker)
        self.assertEqual(result["stop"], "dirty_worktree")
        self.assertIn("edits differ from the checked tree", result["halt_detail"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse(self.created)

    def test_resumed_edits_commit_must_match_checked_tree(self):
        original = LiveWorkspace.commit

        def crash(workspace, message):
            (self.checkout / "extra.md").write_text("unmeasured\n")
            original(workspace, message)
            raise SystemExit("after commit")

        with (
            patch.object(LiveWorkspace, "commit", crash),
            self.assertRaises(SystemExit),
        ):
            self.walk(self.edit)
        result = self.walk(self.no_worker)
        self.assertEqual(
            result["work"].candidate, {"tree": result["checks"].checked_tree}
        )
        self.assertEqual(result["stop"], "dirty_worktree")
        self.assertIn("commit differs from the checked tree", result["halt_detail"])
        self.assertFalse(self.created)

    def test_check_rejects_commit_after_the_builder_returned(self):
        real, runs = LiveWorkspace._run_prepared, []

        def crash(workspace, command, seconds, log):
            # Prepare's check at the base runs first, so the process ends at the candidate's check.
            runs.append(command)
            if len(runs) == 2:
                raise SystemExit("before verification")
            return real(workspace, command, seconds, log)

        with patch.object(LiveWorkspace, "_run_prepared", crash):
            with self.assertRaises(SystemExit):
                self.walk(self.edit)
        (self.checkout / "extra.md").write_text("unmeasured\n")
        self.worker_commit()
        head = self.git("rev-parse", "HEAD")
        result = self.walk(self.no_worker)
        self.assertEqual(result["checks"].verified_head, "")
        self.assertEqual(result["stop"], "dirty_worktree")
        self.assertIn("changed after the builder returned", result["halt_detail"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.published_heads, [])

    def test_recovery_with_edits_uses_reconciled_fingerprint(self):
        def edit():
            self.edit()
            self.worker_commit("Record Python title-casing tool evidence")
            self.git("switch", "-c", "other")

        rejected = self.walk(edit)
        self.assertEqual(rejected["stop"], "implementation_rejected")
        self.git("switch", self.branch)
        self.git("reset", "--soft", self.git("rev-parse", "main"))
        recovered = self.walk(self.no_worker)
        self.assertEqual(recovered["stop"], "merged")
        self.assertEqual(
            recovered["work"].candidate, {"tree": recovered["checks"].checked_tree}
        )
        self.assertEqual(
            recovered["attempts"][: len(rejected["attempts"])], rejected["attempts"]
        )

    def test_reconcile_git_errors_remain_git_failed(self):
        for detail in ("timed out", "index.lock"):
            with self.subTest(detail=detail):
                self.check_reconcile_git_error(detail, "--diff-filter=d")

    def check_reconcile_git_error(self, detail, operation):
        self.reset_fixture()
        original = self.subprocess

        def fail(command, **kwargs):
            if (
                command[0] == "git"
                and "--no-replace-objects" in command
                and operation in command
            ):
                if detail == "timed out":
                    raise subprocess.TimeoutExpired(f"git {operation}", 10)
                return subprocess.CompletedProcess(
                    command, 128, b"", b"index.lock exists"
                )
            return original(command, **kwargs)

        with patch("foreman.workspace.subprocess.run", side_effect=fail):
            result = self.walk(self.edit)
        self.assertEqual(result["stop"], "git_failed")
        self.assertIn(detail, result["halt_detail"])
        self.assertEqual(self.walk(self.no_worker)["stop"], "merged")

    def test_rerun_retries_publication_without_rerunning_the_worker(self):
        self.create_error = True
        with patch.object(implement, "survived", wraps=implement.survived) as mutation:
            failed = self.walk()
            self.assertEqual(failed.get("stop"), "publish_failed")
            self.assertEqual(
                failed.get("work", WorkState()).head_sha, self.remote_head()
            )
            self.create_error = False
            result = self.walk(
                lambda: self.fail("The committed change should be reused")
            )
        mutation.assert_called_once()
        self.assertEqual(result.get("merge", MergeState()).status, "merged")
        self.assertEqual(self.created, [failed.get("work", WorkState()).head_sha])

    def test_publication_waits_for_a_pr_or_its_checked_head_without_opening_again(self):
        for readings, stop, waits in (
            ([None, "confirmed"], "merged", 1),
            ([None] * 5, "publication_unreconciled", 4),
            (["stale", "confirmed"], "merged", 1),
            (["stale", *([None] * 4)], "publication_unreconciled", 4),
            ([ForgeError("Missing PR", 404)], "publication_unreconciled", 0),
        ):
            with self.subTest(readings=readings):
                self.reset_fixture()
                real = LiveForge.pull_request_for
                remaining = iter(readings)

                def view(forge, repo, branch, *, real=real, remaining=remaining):
                    if not self.created:
                        return real(forge, repo, branch)
                    reading = next(remaining, "confirmed")
                    if isinstance(reading, ForgeError):
                        raise reading
                    if reading is None:
                        return None
                    pr = real(forge, repo, branch)
                    return (
                        pr.model_copy(update={"headRefOid": "a" * 40})
                        if reading == "stale"
                        else pr
                    )

                with patch.object(LiveForge, "pull_request_for", view):
                    result = self.walk()
                self.assertEqual(result["stop"], stop, result.get("halt_detail"))
                self.assertEqual(len(self.created), 1)
                self.assertEqual(
                    [call.args for call in self.lag_wait.call_args_list],
                    [(delay,) for delay in (2, 5, 15, 30)[:waits]],
                )
                self.assertEqual(list(remaining), [])

    def test_publication_distinguishes_a_remote_read_failure_from_a_refusal(self):
        for failures, stop, waits in (
            ([502], "merged", 1),
            ([502, 502], "publication_unreconciled", 1),
            ([403], "publication_unreconciled", 0),
        ):
            with self.subTest(failures=failures):
                self.reset_fixture()
                remaining = iter(failures)

                def run(command, *, remaining=remaining, **kwargs):
                    if (
                        command[:2] == ["git", "ls-remote"]
                        and "--get-url" not in command
                        and (status := next(remaining, None))
                    ):
                        return subprocess.CompletedProcess(
                            command, 128, b"", f"fatal: HTTP {status}".encode()
                        )
                    return self.subprocess(command, **kwargs)

                with patch("foreman.workspace.subprocess.run", side_effect=run):
                    result = self.walk()
                self.assertEqual(result["stop"], stop, result.get("halt_detail"))
                self.assertEqual(
                    [call.args for call in self.git_wait.call_args_list],
                    [(30,)] * waits,
                )
                self.assertEqual(list(remaining), [])

    def test_crash_windows_resume_without_duplicate_completed_work(self):
        cases = (
            ("branch created", LiveWorkspace, "create_branch", True, False),
            ("worker checkpointed", LiveWorkspace, "commit", False, True),
            ("commit completed", LiveWorkspace, "commit", True, True),
            ("push completed", LiveWorkspace, "push", True, True),
            ("PR created", LiveForge, "open_pull_request", True, True),
        )
        for label, owner, operation, completed, worker_done in cases:
            with self.subTest(window=label):
                self.reset_fixture()
                original = getattr(owner, operation)

                def crash(
                    *args, completed=completed, label=label, original=original, **kwargs
                ):
                    if completed:
                        original(*args, **kwargs)
                    raise SystemExit(label)

                with (
                    patch.object(owner, operation, crash),
                    self.assertRaises(SystemExit),
                ):
                    self.walk(self.edit if worker_done else self.no_worker)
                head = self.git("rev-parse", "HEAD")
                original_git = LiveWorkspace._git

                def resume_git(
                    workspace,
                    *args,
                    completed=completed,
                    operation=operation,
                    original_git=original_git,
                    **kwargs,
                ):
                    if operation == "commit" and completed:
                        self.assertNotEqual(args[0], "commit", "duplicate commit")
                    if operation in ("push", "open_pull_request"):
                        self.assertNotEqual(args[0], "push", "duplicate push")
                    return original_git(workspace, *args, **kwargs)

                with patch.object(LiveWorkspace, "_git", resume_git):
                    result = self.walk(self.no_worker if worker_done else self.edit)
                self.assertEqual(result.get("stop"), "merged")
                self.assertEqual(len(self.created), 1)
                if completed and worker_done:
                    self.assertEqual(self.remote_head(), head)

    def test_failed_repository_check_is_repaired_and_its_receipt_tree_is_published(
        self,
    ):
        edits = iter(
            (lambda: (self.checkout / "draft.txt").write_text("draft\n"), self.edit)
        )
        logs = []
        result = self.walk(lambda: next(edits)(), check_log=logs.append)
        self.assertEqual(result["stop"], "merged")
        self.assertEqual(result["checks"].verify_failures, 1)
        self.assertEqual([a["stage"] for a in result["attempts"]].count("implement"), 2)
        self.assertEqual(result["steps"].count("implement.edit"), 2)
        head = result["work"].head_sha
        self.assertEqual((self.remote_head(), self.created), (head, [head]))
        self.assertEqual(
            self.git("--git-dir", str(self.remote), "rev-parse", f"{head}^{{tree}}"),
            result["checks"].checked_tree,
        )
        self.assertEqual(result["checks"].verified_head, head)

    def test_check_cap_and_tree_changing_checks_never_publish(self):
        cases = (
            ("failing check", CHECK, None),
            # It leaves the clean base unchanged, so prepare's check at the base passes.
            (
                "tree-changing check",
                'test -z "$(git status --porcelain)" || echo run >> check.log',
                "changed the candidate tree",
            ),
        )
        for case, check, failure in cases:
            with self.subTest(case=case):
                self.reset_fixture(check=check)
                rounds = []

                def edit(*, rounds=rounds):
                    rounds.append(1)
                    (self.checkout / "draft.txt").write_text(f"draft {len(rounds)}\n")

                result = self.walk(edit)
                cap = load_config().max_review_rounds
                self.assertEqual(result["stop"], "failed_check_cap")
                self.assertEqual(
                    (len(rounds), result["checks"].verify_failures), (cap, cap)
                )
                self.assertEqual(result["checks"].verify, "fail")
                self.assertEqual(result["checks"].checked_tree, "")
                if failure:
                    self.assertIn(failure, result["checks"].failure_output)
                self.assertEqual(
                    self.git("rev-parse", "HEAD"), self.git("rev-parse", "main")
                )
                self.assertEqual(self.git("ls-remote", "origin", self.ref), "")
                self.assertEqual(self.created, [])
                self.assertEqual(
                    (self.checkout / "draft.txt").read_text(), f"draft {cap}\n"
                )

    def test_im14_ready_retries_a_failed_edit_on_the_owned_tree(self):
        self.reset_fixture(check=CHECK)
        edits = []

        def edit():
            path = self.checkout / "draft.txt"
            edits.append(path.read_text() if path.exists() else "")
            path.write_text(f"draft {len(edits)}\n")

        halted = self.walk(edit)
        cap = halted["checks"].verify_failures
        self.assertEqual(halted["stop"], "failed_check_cap")
        self.assertIn(
            "retry `implement.edit` with the saved failure evidence", self.status
        )
        before = self.git("rev-parse", "HEAD")
        resumed = self.walk(edit)
        self.assertEqual(
            resumed["stop"], "failed_check_cap", resumed.get("halt_detail")
        )
        self.assertEqual(resumed["start"].failed_checks_at_start, cap)
        self.assertEqual(resumed["checks"].verify_failures, cap * 2)
        self.assertEqual(edits[cap], f"draft {cap}\n")
        self.assertEqual(
            resumed["attempts"][: len(halted["attempts"])], halted["attempts"]
        )
        self.assertEqual(
            resumed["steps"][len(halted["steps"]) :][:2],
            ["implement.prepare", "implement.edit"],
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertEqual(self.git("ls-remote", "origin", self.ref), "")

    def test_im24_posted_verify_failure_resumes_prepare_without_a_duplicate_post(self):
        script = ScriptHandler.__call__
        configuration = replace(
            load_config(),
            max_review_rounds=1,
            pstack=self.pin,
            matt_skills=self.pin.model_copy(update={"directory": "skills"}),
        )

        def failed(handler, node, model, state, instruction):
            outcome = script(handler, node, model, state, instruction)
            if node == "verify":
                outcome.output["criteria"][0]["result"] = "failed"
            return outcome

        with (
            patch("foreman.runner.load_config", return_value=configuration),
            patch.object(ScriptHandler, "__call__", failed),
        ):
            halted = self.walk()
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("failed_check_cap", "implement.prepare"),
        )
        self.assertEqual(halted["checks"].verify_failures, 1)
        self.assertEqual(len(self.pr_comments), 1)
        self.assertIn(
            "Prepare reconciles the candidate before any worker call.", self.status
        )
        posted = self.pr_comments[0]
        seen = []

        def repair():
            seen.extend(self.pr_comments)
            (self.checkout / "items.txt").write_text("one, fixed\n")

        resumed = self.walk(repair)
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(seen, [posted])
        self.assertEqual(self.pr_comments.count(posted), 1)
        self.assertEqual(resumed["checks"].verify_failures, 1)
        self.assertEqual(resumed["steps"][len(halted["steps"])], "implement.prepare")
        self.assertEqual(
            resumed["attempts"][: len(halted["attempts"])], halted["attempts"]
        )

    def test_im24_ready_checks_saved_publication_model_before_any_write(self):
        from langgraph.checkpoint.sqlite import SqliteSaver

        from foreman.delivery import shape, stage_update
        from foreman.state import checkpoint_serializer

        accepted = []

        def without_builder(name, *args, **kwargs):
            update = stage_update(name, *args, **kwargs)
            if name == "implement" and update.get("models_used"):
                accepted.append(update["models_used"]["implement"])
                del update["models_used"]["implement"]
            return update

        with patch("foreman.delivery.stage_update", side_effect=without_builder):
            halted = self.walk()
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("publication_model_missing", "implement.commit"),
        )
        self.assertIn(
            "Foreman checks the saved builder model before publication without calling a worker.",
            self.status,
        )
        head = self.git("rev-parse", "HEAD")
        second = self.walk(self.no_worker)
        self.assertEqual(second["stop"], "publication_model_missing")
        self.assertEqual(second["attempts"], halted["attempts"])
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("ls-remote", "origin", self.ref), "")
        self.assertFalse(self.created)

        with SqliteSaver.from_conn_string(str(self.checkpoint)) as saver:
            saver.serde = checkpoint_serializer()
            shape(saver).update_state(
                {"configurable": {"thread_id": issue_thread(REPO, 8)}},
                {"models_used": {"implement": accepted[-1]}},
                as_node="implement",
            )
        delivered = self.walk(self.no_worker)
        self.assertEqual(delivered["stop"], "merged", delivered.get("halt_detail"))
        self.assertEqual(delivered["models_used"]["implement"], accepted[-1])
        self.assertEqual(
            [row for row in delivered["attempts"] if row["stage"] == "implement"],
            [row for row in halted["attempts"] if row["stage"] == "implement"],
        )
        self.assertNotEqual(self.git("rev-parse", "HEAD"), head)

    def test_implement_question_waits_for_a_posted_answer_or_cancel(self):
        for reply in ("Active items only.", "cancel"):
            with self.subTest(reply=reply):
                self.reset_fixture()
                questions = iter(("Should archived items be listed?", None))
                paused = self.walk(ask=lambda *, questions=questions: next(questions))
                self.assertEqual(paused["stop"], "needs_human")
                self.assertIn("Should archived items be listed?", paused["halt_detail"])
                self.assertEqual((self.checkout / "items.txt").read_text(), "one\n")
                self.assertEqual(self.git("ls-remote", "origin", self.ref), "")
                marker = re.search(
                    r"foreman answer [0-9a-f-]{71}", paused["halt_detail"]
                )
                assert marker is not None
                self.comments.append(f"{marker[0]}\n{reply}")
                result = self.walk(
                    self.edit,
                    answer=reply,
                    ask=lambda *, questions=questions: next(questions),
                )
                implements = [
                    a for a in result["attempts"] if a["stage"] == "implement"
                ]
                if reply == "cancel":
                    self.assertEqual(result["stop"], "cancelled")
                    self.assertEqual(len(implements), 1)
                    self.assertEqual((self.checkout / "items.txt").read_text(), "one\n")
                    self.assertEqual(self.git("ls-remote", "origin", self.ref), "")
                    self.assertEqual(self.created, [])
                else:
                    self.assertEqual(result["stop"], "merged")
                    self.assertEqual(len(implements), 2)
                    self.assertEqual(
                        [(qa["stage"], qa["answer"]) for qa in result["plan"].human_qa],
                        [("implement", reply)],
                    )
                    self.assertEqual(self.created, [result["work"].head_sha])

    def test_publication_crashes_replay_twice_against_each_observation(self):
        from foreman.workspace import WorktreeInspectionFailed

        windows = (
            ("commit", LiveWorkspace, "commit"),
            ("push", LiveWorkspace, "push"),
            ("create", LiveForge, "open_pull_request"),
        )
        effects_by_window = {
            "commit": ["commit"],
            "push": ["commit", "push"],
            "create": ["commit", "push", "create"],
        }
        for window, _, _ in windows:
            for observation in ("matching", "mismatched", "unreadable"):
                with self.subTest(window=window, observation=observation):
                    self.reset_fixture()
                    effects, crash = [], [window]
                    for name, cls, method in windows:
                        original = getattr(cls, method)

                        def record(
                            *args,
                            _name=name,
                            _original=original,
                            crash=crash,
                            effects=effects,
                            **kwargs,
                        ):
                            result = _original(*args, **kwargs)
                            effects.append(_name)
                            if _name in crash:
                                crash.clear()
                                raise SystemExit(f"after {_name}")
                            return result

                        self.fixture.enter_context(patch.object(cls, method, record))
                    with self.assertRaises(SystemExit):
                        self.walk(self.edit)
                    self.assertEqual(effects, effects_by_window[window])
                    head = self.git("rev-parse", "HEAD")
                    foreign = ""
                    if observation == "mismatched":
                        if window == "commit":
                            self.git("commit", "--amend", "-m", "Foreign message")
                            foreign = self.git("rev-parse", "HEAD")
                        elif window == "push":
                            foreign = self.git(
                                "commit-tree",
                                f"{head}^{{tree}}",
                                "-p",
                                head,
                                "-m",
                                "Foreign push",
                            )
                            self.git("push", "origin", f"{foreign}:{self.ref}")
                        else:
                            self.pr_body = "Closes #9"
                    unreadable = {
                        "commit": patch.object(
                            LiveWorkspace,
                            "inspect",
                            side_effect=WorktreeInspectionFailed("status unreadable"),
                        ),
                        "push": patch.object(
                            LiveWorkspace,
                            "remote_head",
                            side_effect=WorkspaceError("ls-remote unreadable"),
                        ),
                    }
                    for replay in (1, 2):
                        with ExitStack() as stack:
                            if observation == "unreadable" and replay == 1:
                                if window == "create":
                                    self.pr_view_error = "HTTP 502"
                                else:
                                    stack.enter_context(unreadable[window])
                            result = self.walk(self.no_worker)
                            self.pr_view_error = ""
                        if observation == "unreadable" and replay == 1:
                            self.assertEqual(
                                result["stop"],
                                "git_failed"
                                if window == "commit"
                                else "publication_unreconciled",
                            )
                            self.assertEqual(effects, effects_by_window[window])
                        elif observation == "mismatched":
                            stop = (
                                "dirty_worktree"
                                if window == "commit"
                                else "publish_failed"
                            )
                            self.assertEqual(result["stop"], stop)
                            self.assertEqual(effects, effects_by_window[window])
                            if window == "commit":
                                self.assertEqual(self.git("rev-parse", "HEAD"), foreign)
                            if window == "push":
                                self.assertEqual(self.remote_head(), foreign)
                        else:
                            self.assertEqual(result["stop"], "merged")
                            self.assertEqual(effects, ["commit", "push", "create"])
                            self.assertEqual(self.created, [head])
                            self.assertEqual(self.remote_head(), head)

    def test_index_lock_is_resumable(self):
        for phase, before_worker in (("prepare", True), ("commit", False)):
            with self.subTest(phase=phase):
                self.reset_fixture()
                lock = self.checkout / ".git/index.lock"

                def edit_with_lock(*, lock=lock):
                    self.edit()
                    lock.touch()

                if before_worker:
                    lock.touch()
                result = self.walk(self.no_worker if before_worker else edit_with_lock)
                self.assertEqual(result.get("stop"), "git_failed")
                self.assertIn("index.lock", result["halt_detail"])
                lock.unlink()
                self.assertEqual(
                    self.walk(self.edit if before_worker else self.no_worker).get(
                        "stop"
                    ),
                    "merged",
                )

    def test_existing_branch_at_expected_base_is_reused(self):
        self.git("branch", self.branch, "main")
        self.assertEqual(self.walk().get("stop"), "merged")

    def test_prepare_setup_failure_stops_before_creating_attempt(self):
        logs = []
        self.set_contract(setup=["echo unavailable; exit 9"])
        result = self.walk(self.no_worker, check_log=logs.append)
        self.assertEqual(result["stop"], "env_unavailable")
        self.assertIn(
            "Setup command 'echo unavailable; exit 9' exited with 9.",
            result["halt_detail"],
        )
        # Setup ran on the owned branch at the attempt parent, and the attempt was never saved.
        self.assertEqual(self.git("branch", "--show-current"), self.branch)
        self.assertFalse(result.get("work", WorkState()).attempt_head)
        self.assertEqual(
            [a["stage"] for a in result["attempts"]], ["triage", "spec_check"]
        )
        self.assertEqual(result["steps"][-2:], ["spec.check", "implement.prepare"])
        self.assertIn("unavailable", "".join(logs))

    def test_quota_resume_guards_preserve_attempt_and_partial_tree(self):
        for change in ("unchanged", "cleared", "changed", "branch", "head", "setup"):
            with self.subTest(change=change):
                self.reset_fixture()
                logs = []
                self.set_contract(setup=["echo probe; test ! -f .git/block-setup"])

                def stop():
                    (self.checkout / "items.txt").write_text("partial\n")
                    return Outcome("quota", usage=SCRIPTED_USAGE)

                paused = self.walk(stop, check_log=logs.append)
                self.assertEqual(paused["stop"], "worker_unavailable")
                work, attempts = paused["work"], paused["attempts"]
                self.assertEqual((self.checkout / "items.txt").read_text(), "partial\n")
                self.assertEqual(
                    [a["outcome"] for a in attempts], ["ran", "ran"] + ["quota"] * 4
                )
                self.assertEqual("".join(logs).count("probe"), 1)
                if change == "cleared":
                    (self.checkout / "items.txt").unlink()
                elif change == "changed":
                    (self.checkout / "items.txt").write_text("foreign edit\n")
                elif change == "branch":
                    self.git("switch", "-c", "foreign")
                elif change == "head":
                    self.git("commit", "--allow-empty", "-m", "Foreign HEAD")
                elif change == "setup":
                    (self.checkout / ".git/block-setup").touch()
                # Ready after worker_unavailable resumes implement at prepare, which keeps the attempt's owned edits and
                # rechecks branch and parent. The resumed process builds a container again, and edit builds it before
                # the builder's call, so a setup that now fails stops env_unavailable there.
                accepted = change in {"unchanged", "cleared"}

                def finish(*, change=change):
                    if change == "unchanged":
                        self.assertEqual(
                            (self.checkout / "items.txt").read_text(), "partial\n"
                        )
                    self.edit()

                resumed = self.walk(
                    finish if accepted else self.no_worker, check_log=logs.append
                )
                self.assertEqual(
                    "".join(logs).count("probe"),
                    1 if change in {"changed", "branch", "head"} else 2,
                )
                self.assertEqual(resumed["attempts"][: len(attempts)], attempts)
                self.assertEqual(resumed["work"].attempt_head, work.attempt_head)
                if accepted:
                    self.assertEqual(resumed["stop"], "merged")
                    self.assertEqual(
                        [a["stage"] for a in resumed["attempts"][len(attempts) :]],
                        ["implement", "verify", *["review"] * 3],
                    )
                elif change == "setup":
                    self.assertEqual(
                        (resumed["attempts"], resumed["stop"]),
                        (attempts, "env_unavailable"),
                    )
                else:
                    self.assertEqual(resumed["attempts"], attempts)
                    self.assertEqual(resumed["stop"], "dirty_worktree")
                    # The halt keeps the partial edits the quota call returned owned, so the foreign change stays dirty.
                    self.assertEqual(
                        resumed["work"],
                        work.model_copy(update={"owned": resumed["work"].owned}),
                    )
                    self.assertNotEqual(resumed["work"].owned, "")

    def test_dirty_initial_worktree_has_specific_detail(self):
        (self.checkout / "foreign.txt").touch()
        self.set_contract(setup=["touch setup_ran; exit 9"])
        result = self.walk(lambda: self.fail("unowned edits must halt"))
        self.assertFalse((self.checkout / "setup_ran").exists())
        self.assertEqual(result.get("stop"), "dirty_worktree")
        self.assertIn("Unowned edits", result["halt_detail"])

    def test_a_dirty_worktree_halt_resumes_on_ready_once_the_tree_is_restored(self):
        """Ready added again re-enters the halted step, which inspects the tree again (intake, glossary Halt)."""
        for restored in (True, False):
            with self.subTest(restored=restored):
                self.reset_fixture()
                (self.checkout / "foreign.txt").touch()
                halted = self.walk(self.no_worker)
                self.assertEqual(
                    (halted["stop"], halted["steps"][-1:]),
                    ("dirty_worktree", ["implement.prepare"]),
                )
                self.assertTrue(ready_resumes(self.checkpoint, issue_thread(REPO, 8)))
                if restored:
                    (self.checkout / "foreign.txt").unlink()
                resumed = self.walk(self.edit if restored else self.no_worker)
                self.assertEqual(
                    resumed["attempts"][: len(halted["attempts"])], halted["attempts"]
                )
                later = [
                    a["stage"] for a in resumed["attempts"][len(halted["attempts"]) :]
                ]
                if restored:
                    self.assertEqual(resumed["stop"], "merged")
                    self.assertEqual(later, ["implement", "verify", *["review"] * 3])
                else:
                    self.assertEqual(
                        (resumed["stop"], resumed["halt_detail"]),
                        ("dirty_worktree", halted["halt_detail"]),
                    )
                    self.assertEqual(later, [])
                    self.assertTrue((self.checkout / "foreign.txt").exists())

    def test_IM3_a_branch_move_found_at_commit_halts_dirty_worktree_and_resumes_once_restored(
        self,
    ):
        """Implement preserves the tree on a branch mismatch (target.yaml implement invariants), and Ready resumes it."""
        original = implement.commit

        @wraps(original)
        def move_then_commit(state, run):
            self.git("switch", "-q", "-c", "moved")
            return original(state, run)

        with patch.object(implement, "commit", move_then_commit):
            halted = self.walk(self.edit)
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("dirty_worktree", "implement.commit"),
            halted.get("halt_detail"),
        )
        self.assertEqual(self.git("branch", "--show-current"), "moved")
        self.assertEqual(self.git("rev-parse", "HEAD"), halted["work"].attempt_head)
        self.assertEqual((self.checkout / "items.txt").read_text(), "one\n")
        self.assertEqual((self.published_heads, self.created), ([], []))
        self.assertTrue(ready_resumes(self.checkpoint, issue_thread(REPO, 8)))
        self.git("switch", "-q", self.branch)
        resumed = self.walk(self.no_worker)
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.created, [self.remote_head()])

    def moving_check(self, move, exit_code=None):
        """The check command moves the checkout the first time it runs on the candidate, and may fail. A "switch" puts it on
        another branch; a "commit" commits the candidate on the delivery branch."""
        real, ran, seen = LiveWorkspace._run_prepared, [], []

        def run(workspace, command, seconds, log):
            code = real(workspace, command, seconds, log)
            seen.extend([command] if command == self.check else [])
            # Prepare's check at the base runs first, so the candidate's first check is the second.
            if len(seen) == 2 and command == self.check and not ran:
                ran.append(command)
                if move == "switch":
                    self.git("switch", "-q", "-c", "moved")
                else:
                    self.git("add", "--all")
                    self.git("commit", "-q", "--allow-empty", "-m", "Check commit")
                return code if exit_code is None else exit_code
            return code

        return patch.object(LiveWorkspace, "_run_prepared", run)

    def restore(self, move, attempt_head):
        """Undo the check's move: back to the delivery branch, or the committed candidate back to edits on the attempt parent."""
        if move == "switch":
            self.git("switch", "-q", self.branch)
        else:
            self.git("reset", "-q", attempt_head)

    def test_IM3_a_check_that_moves_the_checkout_and_passes_halts_commit_and_resumes_once_restored(
        self,
    ):
        """A check command owns nothing in the checkout, so commit refuses its move and Ready resumes once it is undone."""
        for move in ("switch", "commit"):
            with self.subTest(move=move):
                self.reset_fixture()
                with self.moving_check(move):
                    halted = self.walk(self.edit)
                self.assertEqual(
                    (halted["stop"], halted["steps"][-1]),
                    ("dirty_worktree", "implement.commit"),
                    halted.get("halt_detail"),
                )
                attempt_head = halted["work"].attempt_head
                checkout = LiveWorkspace(self.checkout).inspect()
                if move == "switch":
                    self.assertEqual(
                        (checkout.branch, checkout.head, checkout.clean),
                        ("moved", attempt_head, False),
                    )
                else:
                    self.assertEqual(
                        (checkout.branch, checkout.clean), (self.branch, True)
                    )
                    self.assertEqual(self.git("rev-parse", "HEAD^"), attempt_head)
                self.assertEqual((self.checkout / "items.txt").read_text(), "one\n")
                self.assertEqual((self.published_heads, self.created), ([], []))
                self.restore(move, attempt_head)
                resumed = self.walk(self.no_worker)
                self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
                self.assertEqual(self.created, [self.remote_head()])

    def test_IM3_a_failing_check_that_moves_the_checkout_halts_before_the_next_builder_call(
        self,
    ):
        """Dispatch refuses the check's move before the builder edits again, and Ready resumes after restoration."""
        for move in ("switch", "commit"):
            with self.subTest(move=move):
                self.reset_fixture()
                calls = []

                def edit(*, calls=calls):
                    calls.append(LiveWorkspace(self.checkout).inspect().branch)
                    self.edit()

                with self.moving_check(move, exit_code=1):
                    halted = self.walk(edit)
                self.assertEqual(
                    (halted["stop"], halted["steps"][-1]),
                    ("dirty_worktree", "implement.edit"),
                    halted.get("halt_detail"),
                )
                self.assertEqual(calls, [self.branch])
                attempt_head = halted["work"].attempt_head
                checkout = LiveWorkspace(self.checkout).inspect()
                if move == "switch":
                    self.assertEqual(
                        (checkout.branch, checkout.head, checkout.clean),
                        ("moved", attempt_head, False),
                    )
                else:
                    self.assertEqual(checkout.branch, self.branch)
                    self.assertNotEqual(checkout.head, attempt_head)
                self.assertEqual((self.published_heads, self.created), ([], []))
                self.restore(move, attempt_head)
                if move == "switch":
                    self.git("reset", "-q", "--soft", attempt_head)
                resumed = self.walk(edit)
                self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
                self.assertEqual(calls, [self.branch, self.branch])
                self.assertEqual(self.created, [self.remote_head()])

    def test_IM3_a_branch_move_between_commit_and_publish_halts_dirty_worktree(self):
        """Publish names a checkout off its branch dirty_worktree, not a write GitHub rejected, and Ready resumes it."""
        original = implement.publish

        @wraps(original)
        def move_then_publish(state, run):
            self.git("switch", "-q", "-c", "moved")
            return original(state, run)

        with patch.object(implement, "publish", move_then_publish):
            halted = self.walk(self.edit)
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("dirty_worktree", "implement.publish"),
            halted.get("halt_detail"),
        )
        checkout = LiveWorkspace(self.checkout).inspect()
        self.assertEqual(
            (checkout.branch, checkout.head, checkout.clean),
            ("moved", halted["work"].head_sha, True),
        )
        self.assertEqual(self.git("ls-remote", str(self.remote), self.ref), "")
        self.assertEqual((self.published_heads, self.created), ([], []))
        self.git("switch", "-q", self.branch)
        resumed = self.walk(self.no_worker)
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.created, [self.remote_head()])

    def test_a_checkout_publish_cannot_inspect_halts_git_failed_and_resumes_once_repaired(
        self,
    ):
        """Foreman's own read of the checkout failed and nothing was written, so publish names it git_failed and Ready resumes it."""
        original = implement.publish

        @wraps(original)
        def break_head_then_publish(state, run):
            self.git("symbolic-ref", "HEAD", "refs/heads/missing")
            return original(state, run)

        with patch.object(implement, "publish", break_head_then_publish):
            halted = self.walk(self.edit)
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("git_failed", "implement.publish"),
            halted.get("halt_detail"),
        )
        self.assertEqual(self.git("ls-remote", str(self.remote), self.ref), "")
        self.assertEqual((self.published_heads, self.created), ([], []))
        self.git("symbolic-ref", "HEAD", self.ref)
        resumed = self.walk(self.no_worker)
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.created, [self.remote_head()])

    def test_publication_failures(self):
        cases = (
            ("rejected push", "rejected"),
            ("missing remote", "origin"),
            ("wrong push URL", "Transport requires"),
        )
        for case, detail in cases:
            with self.subTest(case=case):
                self.reset_fixture()
                hook = self.remote / "hooks/pre-receive"
                hook.write_text("#!/bin/sh\necho 'synthetic rejection' >&2\nexit 1\n")
                hook.chmod(0o755)
                original = self.subprocess

                def remote(command, *, case=case, original=original, **kwargs):
                    if case == "missing remote" and command[:3] == [
                        "git",
                        "remote",
                        "get-url",
                    ]:
                        return subprocess.CompletedProcess(
                            command, 128, b"", b"origin is missing"
                        )
                    if (
                        case == "wrong push URL"
                        and command[:3] == ["git", "remote", "get-url"]
                        and "--push" in command
                    ):
                        return subprocess.CompletedProcess(
                            command, 0, b"https://github.com/Example/Other.git", b""
                        )
                    if case == "wrong push URL":
                        self.assertNotEqual(
                            command[:2],
                            ["git", "push"],
                            "wrong URL must fail before network",
                        )
                    return original(command, **kwargs)

                with patch("foreman.workspace.subprocess.run", side_effect=remote):
                    result = self.walk()
                self.assertEqual(
                    result.get("stop"),
                    "publish_failed" if case == "rejected push" else "git_failed",
                )
                self.assertIn(detail, result["halt_detail"])
                self.assertEqual(self.created, [])
                hook.unlink()
                if case == "rejected push":
                    self.assertEqual(self.walk(self.no_worker).get("stop"), "merged")

    def test_wrong_base_open_pr_stops_without_creation(self):
        from foreman.github import PublishedPullRequest

        wrong = PublishedPullRequest(
            number=12,
            state="OPEN",
            headRefOid="a" * 40,
            headRefName=self.branch,
            baseRefName="release",
            baseRefOid="b" * 40,
            autoMergeRequest=None,
            body="Closes #8",
        )
        with patch.object(LiveForge, "pull_request_for", return_value=wrong):
            result = self.walk()
        self.assertEqual(result["stop"], "publish_failed")
        self.assertIn(
            "does not match this run's repository, issue, branch and base",
            result["halt_detail"],
        )
        self.assertEqual(self.created, [])

    def test_git_calls_disable_prompts_and_bound_network_and_commit(self):
        from foreman.workspace import WorkspaceError

        workspace = LiveWorkspace(self.checkout)
        for operation in ("fetch", "push", "ls-remote", "commit"):
            with (
                self.subTest(operation=operation),
                patch(
                    "foreman.workspace.subprocess.run",
                    side_effect=subprocess.TimeoutExpired(operation, 30),
                ) as call,
            ):
                with self.assertRaisesRegex(
                    WorkspaceError, f"git {operation} timed out after 30 seconds"
                ):
                    workspace._git(operation)
                # The first call is the command. Only commit, which writes the index, has a second: the lookup of its lock.
                command = call.call_args_list[0]
                self.assertEqual(command.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")
                self.assertEqual(command.kwargs["timeout"], 30)

    def test_a_timed_out_read_leaves_the_index_lock_another_git_made(self):
        """Foreman removes an index lock only after a command that writes the index. A lock made while a read ran is another
        Git's, which may still be alive, so it stays."""
        from foreman.workspace import WorkspaceError

        lock = self.checkout / ".git/index.lock"
        reads = ("ls-files", "diff", "status")
        real = subprocess.run

        def another_git_locks(command, **kwargs):
            if command[1] in reads:
                lock.touch()
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return real(command, **kwargs)

        for read in reads:
            with (
                self.subTest(read=read),
                patch("foreman.workspace.subprocess.run", another_git_locks),
            ):
                with self.assertRaisesRegex(WorkspaceError, f"git {read} timed out"):
                    LiveWorkspace(self.checkout)._git(
                        read, environment={"GIT_OPTIONAL_LOCKS": "0"}
                    )
                self.assertTrue(lock.exists())
                lock.unlink()

    def test_auth_failure_under_pty_returns_without_prompting(self):
        import os
        import pty
        import sys
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread

        class RejectAuth(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="synthetic"')
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), RejectAuth)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        import errno
        import select
        import signal
        import time

        url = f"http://127.0.0.1:{server.server_port}/synthetic.git"
        code = (
            "from pathlib import Path; from foreman.workspace import LiveWorkspace; "
            f"LiveWorkspace(Path({str(self.checkout)!r}))._git('-c', 'credential.helper=', 'ls-remote', {url!r}, timeout=3)"
        )
        pid, master = pty.fork()
        if pid == 0:
            # This authentication probe only talks to the loopback server above.
            os.execve(
                sys.executable,
                [sys.executable, "-c", code],
                {**os.environ, "GIT_ALLOW_PROTOCOL": "http"},
            )
        output = bytearray()
        exited = False
        try:
            # The deadline covers the child's Python start-up as well as Git's own 3 s limit, so it holds on a loaded host.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
            done, status = os.waitpid(pid, os.WNOHANG)
            while done == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
                done, status = os.waitpid(pid, os.WNOHANG)
            exited = done == pid
            self.assertTrue(
                exited, "authentication hung under a controlling pseudo-terminal"
            )
            self.assertNotEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertIn("terminal prompts disabled", output.decode(errors="replace"))
        finally:
            if not exited:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            os.close(master)
            server.shutdown()
            server.server_close()
            thread.join()

    def test_synthetic_token_never_reaches_publication_writes(self):
        import re
        from contextlib import redirect_stdout
        from io import StringIO

        from foreman.cli import _print_run
        from foreman.delivery import run_delivery
        from foreman.github import pull_request_payload
        from foreman.runner import RunPresentation

        synthetic = "ghp_SECRETtoken123"
        for mode in ("dry", "live"):
            with self.subTest(mode=mode):
                self.reset_fixture()
                self.slice = {
                    **EMPTY_SLICE,
                    "title": f"Fix {synthetic} " + "synthetic words " * 9,
                }
                slug = (
                    re.sub(r"[^a-z0-9]+", "-", redact(self.slice["title"]).lower())
                    .strip("-")[:60]
                    .rstrip("-")
                )
                self.branch = f"8-{slug}-{RUN_ID[:8]}"
                self.ref = f"refs/heads/{self.branch}"
                if mode == "dry":
                    presentation = RunPresentation()
                    result = run_delivery(
                        ScriptHandler(),
                        repo=REPO,
                        request="synthetic fixture",
                        slice=self.slice,
                        commands=presentation.commands,
                    )
                    output = StringIO()
                    with redirect_stdout(output):
                        _print_run(result, presentation, dry_run=True)
                    self.assertNotIn(synthetic, output.getvalue())
                    self.assertNotIn(synthetic, json.dumps(presentation.commands))
                    self.assertNotIn(
                        synthetic,
                        json.dumps(
                            pull_request_payload(
                                self.branch, self.base, self.slice["title"], synthetic
                            )
                        ),
                    )
                else:
                    self.assertEqual(self.walk().get("stop"), "merged")
                    message = self.git("show", "-s", "--format=%B", "HEAD")
                    self.assertNotIn(synthetic, message)
                    self.assertNotIn(synthetic.lower(), self.branch)
                    self.assertLessEqual(len(message.splitlines()[0]), 72)
                    self.assertTrue(
                        message.splitlines()[0].endswith(("words", "synthetic"))
                    )

    def test_repository_default_branch(self):
        for base in ("main", "trunk"):
            with self.subTest(base=base):
                self.reset_fixture()
                if base != self.base:
                    self.git("branch", "-m", self.base, base)
                    self.base = base
                    self.git("push", "origin", base)
                original = self.subprocess
                with patch_github(side_effect=original) as call:
                    result = self.walk()
                self.assertEqual(result.get("work", WorkState()).base, base)
                self.assertEqual(result.get("stop"), "merged")
                self.assertEqual(
                    self.git("rev-parse", "HEAD^"), self.git("rev-parse", base)
                )
                commands = [
                    c.args[0]
                    for c in call.call_args_list
                    if c.args[0][:3] == ["gh", "repo", "view"]
                ]
                self.assertEqual(
                    commands,
                    [["gh", "repo", "view", REPO, "--json", "defaultBranchRef"]],
                )

    def test_crash_during_worker_stops_with_unknown_usage(self):
        def crash():
            (self.checkout / "items.txt").write_text("partial\n")
            raise SystemExit("synthetic crash during worker")

        with self.assertRaises(SystemExit):
            self.walk(crash)
        self.assertEqual((self.checkout / "items.txt").read_text(), "partial\n")

        def unexpected():
            self.fail("Recovery dispatched a worker with unknown usage")

        # D10: unknown usage is charged at the remaining allowance, which leaves none for another worker.
        recovered = self.walk(unexpected)
        self.assertEqual(recovered.get("stop"), "budget_exceeded")
        self.assertIn("usage_unknown", recovered["halt_detail"])
        self.assertEqual((self.checkout / "items.txt").read_text(), "partial\n")


class BaseMergeRecoveryTest(BaseMergeFixture):
    """Merge B across interrupts and the stops prepare and commit make (implement invariants)."""

    def merging(self):
        return (
            run_subprocess(
                ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                cwd=self.checkout,
                capture_output=True,
            ).returncode
            == 0
        )

    def assert_preserved(self, published):
        """The checkout is clean at the published head, with no merge in progress."""
        self.assertEqual(
            (
                self.git("status", "--porcelain"),
                self.git("rev-parse", "HEAD"),
                self.merging(),
            ),
            ("", published, False),
        )

    def test_a_base_merge_is_owned_by_the_attempt_when_ready_resumes_prepare_after_the_builder_halts(
        self,
    ):
        """Build note (#1296): the merge starts inside prepare before the attempt's fingerprint is saved. When the builder's call
        halts before it answers, Ready re-enters prepare, which owns the merge in progress instead of reading it as someone
        else's edits."""
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        exhausted = True

        def halting(model, state, instruction):
            if exhausted and state["work"].base_merge is not None:
                return Outcome("budget_exhausted", usage=SCRIPTED_USAGE)
            return edit(model, state, instruction)

        halted = self.walk(model_edit=halting, reviews=["approve", "approve"])
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("budget_exceeded", "implement.edit"),
            halted.get("halt_detail"),
        )
        # The merge is in progress in the checkout, with nothing committed.
        self.assertEqual(
            (self.git("rev-parse", "MERGE_HEAD"), self.git("rev-parse", "HEAD")),
            (seen["base"], self.published_heads[0]),
        )
        exhausted = False
        resumed = self.walk(model_edit=halting, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        # Ready re-entered prepare, which accepted the merge in progress as the attempt's, and the builder resolved it.
        self.assertEqual(
            (seen["merge"].unmerged, seen["merging"]),
            (["items.txt", "notes.txt"], seen["base"]),
        )
        self.assertEqual(self.merge_parents(), [self.published_heads[0], seen["base"]])

    def test_a_base_whose_check_fails_merges_nothing_and_ready_halts_again(self):
        self.reset_fixture(
            "git rev-parse HEAD; ! grep -qs '^<<<<<<<' items.txt notes.txt"
        )
        logs = []
        edit, seen = self.builder(
            {"items.txt": "<<<<<<< main\n"},
            lambda: self.fail("No worker runs when the base's check fails"),
        )
        halted = self.walk(
            model_edit=edit, reviews=["approve", "approve"], check_log=logs.append
        )
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("base_check_failed", "implement.prepare"),
            halted.get("halt_detail"),
        )
        self.assertIn("Nothing was merged", halted["halt_detail"])
        # The check ran at the base head: its first line is the commit it ran at.
        self.assertEqual(logs[-1].strip(), seen["base"])
        self.assert_preserved(self.published_heads[0])
        self.assertEqual(
            [attempt["stage"] for attempt in halted["attempts"]].count("implement"), 1
        )
        # Ready checks the base again and halts the same way with no paid call.
        again = self.walk(self.no_worker, check_log=logs.append)
        self.assertEqual(
            (again["stop"], again["attempts"]),
            ("base_check_failed", halted["attempts"]),
        )
        self.assertEqual(logs[-1].strip(), seen["base"])
        self.assert_preserved(self.published_heads[0])

    def test_a_base_merge_that_cannot_start_stops_git_failed_with_the_tree_preserved(
        self,
    ):
        """GitHub confirmed the conflict, then the base was rewound into the PR's history, so Git has nothing to merge."""
        pinned = self.git("--git-dir", str(self.remote), "rev-parse", self.base)
        edit, _ = self.builder(
            {"items.txt": "main\n"},
            lambda: self.fail("No worker runs when the merge cannot start"),
        )
        original = LiveWorkspace.base_head

        def rewound(workspace, base, *, observe=None):
            if self.published_heads:
                self.git(
                    "--git-dir",
                    str(self.remote),
                    "update-ref",
                    f"refs/heads/{self.base}",
                    pinned,
                )
            return original(workspace, base, observe=observe)

        with patch.object(LiveWorkspace, "base_head", rewound):
            result = self.walk(model_edit=edit, reviews=["approve", "approve"])
        self.assertEqual(
            (result["stop"], result["steps"][-1]),
            ("git_failed", "implement.prepare"),
            result.get("halt_detail"),
        )
        self.assertIn(
            f"Git could not start merging the base head {pinned}", result["halt_detail"]
        )
        self.assert_preserved(self.published_heads[0])

    def test_IM4_a_merge_commit_that_landed_before_its_checkpoint_is_adopted_once(self):
        """The merge leg of IM4: a resume adopts the clean commit whose parents are the attempt head and the base head. A commit
        of the same tree and message with only the attempt head as parent is not adopted."""
        for single_parent in (False, True):
            with self.subTest(single_parent=single_parent):
                self.reset_fixture()
                edit, seen = self.builder(
                    {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
                )
                original = LiveWorkspace.commit

                def landed(workspace, message, *, original=original):
                    merging = self.merging()
                    original(workspace, message)
                    if merging:
                        raise SystemExit("the checkpoint failed after the merge commit")

                with (
                    patch.object(LiveWorkspace, "commit", landed),
                    self.assertRaises(SystemExit),
                ):
                    self.walk(model_edit=edit, reviews=["approve", "approve"])
                first, landed_head = (
                    self.published_heads[0],
                    self.git("rev-parse", "HEAD"),
                )
                self.assertEqual(
                    self.git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:],
                    [first, seen["base"]],
                )
                if single_parent:
                    single = self.git(
                        "commit-tree",
                        "HEAD^{tree}",
                        "-p",
                        first,
                        "-m",
                        self.git("log", "-1", "--format=%B"),
                    )
                    self.git("update-ref", f"refs/heads/{self.branch}", single)
                commits = []
                original_git = LiveWorkspace._git

                def resume_git(
                    workspace,
                    *args,
                    commits=commits,
                    original_git=original_git,
                    **kwargs,
                ):
                    if args[0] == "commit":
                        commits.append(args)
                    return original_git(workspace, *args, **kwargs)

                with patch.object(LiveWorkspace, "_git", resume_git):
                    resumed = self.walk(self.no_worker, reviews=["approve"])
                self.assertEqual(commits, [])
                if single_parent:
                    self.assertEqual(
                        (resumed["stop"], resumed["steps"][-1]),
                        ("dirty_worktree", "implement.commit"),
                        resumed.get("halt_detail"),
                    )
                    self.assertEqual(self.remote_head(), first)
                else:
                    self.assertEqual(
                        resumed["stop"], "merged", resumed.get("halt_detail")
                    )
                    self.assertEqual(
                        (self.remote_head(), self.merge_parents()),
                        (landed_head, [first, seen["base"]]),
                    )

    def killed(self, edit, *, after=lambda: None):
        """The process dies inside prepare once Git has recorded the base merge as under way, before prepare saves it."""
        original = LiveWorkspace.merge

        def dies(workspace, head):
            original(workspace, head)
            after()
            raise SystemExit("killed inside the base merge")

        with patch.object(LiveWorkspace, "merge", dies), self.assertRaises(SystemExit):
            self.walk(model_edit=edit, reviews=["approve", "approve"])
        self.assertTrue(self.merging())
        self.assertTrue(ready_resumes(self.checkpoint, issue_thread(REPO, 8)))

    def assert_unrecognized(self, result, *paths):
        """Prepare preserves the checkout, and the status comment names its path and each path that differs."""
        self.assertEqual(
            (result["stop"], result["steps"][-1]),
            ("dirty_worktree", "implement.prepare"),
            result.get("halt_detail"),
        )
        assert self.status is not None
        self.assertIn(
            f"The checkout {self.checkout} is preserved", result["halt_detail"]
        )
        for words in ("is preserved", *paths):
            self.assertIn(words, self.status)
        self.assertEqual(self.remote_head(), self.published_heads[0])

    def test_IM19_a_prepare_killed_inside_its_base_merge_abandons_it_and_a_persons_edit_stops_dirty_worktree(
        self,
    ):
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        sessions = []

        def build(model, state, instruction):
            sessions.append(resume_id(state["dispatch_plan"]))
            edit(model, state, instruction)
            return Outcome(
                "ran",
                {
                    "implementation": "diff",
                    "no_change": None,
                    "human_question": None,
                    "equivalent_mutations": [],
                },
                usage=SCRIPTED_USAGE,
                session_id=BUILDER_SESSION,
                totals=TOTALS,
            )

        self.killed(build)
        killed_base = seen["base"]
        self.assertEqual(self.git("rev-parse", "MERGE_HEAD"), killed_base)
        # The base branch gains a commit while the run is down.
        newer = self.advance_base({"items.txt": "newer\n", "notes.txt": "newer\n"})
        resumed = self.walk(model_edit=build, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        # The re-entry abandoned the killed merge and merged the new head. The builder's one call came after that merge, in
        # a fresh session.
        self.assertEqual(
            (seen["merging"], resumed["work"].base_merge.head), (newer, newer)
        )
        self.assertEqual(sessions, [None, None])
        self.assertEqual(self.merge_parents(), [self.published_heads[0], newer])

        self.reset_fixture()
        edit, _ = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"},
            lambda: self.fail("No worker runs"),
        )
        self.killed(edit)
        (self.checkout / "notes.txt").write_text("a person's edit\n")
        halted = self.walk(self.no_worker)
        self.assert_unrecognized(halted, "notes.txt")
        self.assertTrue(self.merging())
        self.assertEqual((self.checkout / "notes.txt").read_text(), "a person's edit\n")

    def test_a_person_s_change_inside_an_unfinished_base_merge_stops_dirty_worktree_naming_it(
        self,
    ):
        def staged():
            (self.checkout / "other.txt").write_text("a person's edit\n")
            self.git("add", "other.txt")
            (self.checkout / "other.txt").write_text("main\n")

        def another_merge():
            mine = self.git(
                "commit-tree",
                "MERGE_HEAD^{tree}",
                "-p",
                "MERGE_HEAD",
                "-m",
                "A person's commit",
            )
            self.git("merge", "--abort")
            run_subprocess(
                ["git", "merge", "--no-commit", "--no-ff", "-q", mine],
                cwd=self.checkout,
                capture_output=True,
            )
            return mine

        for name, change, named in (
            ("staged edit", staged, "other.txt"),
            (
                "edit to a cleanly merged file",
                lambda: (self.checkout / "other.txt").write_text("edit\n"),
                "other.txt",
            ),
            (
                "untracked file",
                lambda: (self.checkout / "scratch.txt").write_text("x\n"),
                "scratch.txt",
            ),
            ("merge of another commit", another_merge, "never fetched"),
        ):
            with self.subTest(name):
                self.reset_fixture()
                edit, _ = self.builder(
                    {
                        "items.txt": "main\n",
                        "notes.txt": "main\n",
                        "other.txt": "main\n",
                    },
                    lambda: self.fail("No worker runs"),
                )
                self.killed(edit)
                change()
                self.assert_unrecognized(self.walk(self.no_worker), named)
                self.assertTrue(self.merging())

    def test_the_host_s_git_configuration_does_not_change_the_merge_the_re_entry_recognizes(
        self,
    ):
        """The host turns on rerere and diff3 conflicts between the kill and the resume."""
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        self.killed(edit)
        host = self.checkout.parent / "host.gitconfig"
        host.write_text(
            "[rerere]\n\tenabled = true\n[merge]\n\tconflictStyle = diff3\n"
        )
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(host)}):
            resumed = self.walk(model_edit=edit, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.merge_parents(), [self.published_heads[0], seen["base"]])

    def test_a_kill_that_leaves_no_merge_recorded_stops_dirty_worktree(self):
        """Git was killed while it wrote the merged files, before it recorded the merge."""
        edit, _ = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"},
            lambda: self.fail("No worker runs"),
        )

        def partial(workspace, head):
            (self.checkout / "items.txt").write_text("main\n")
            raise SystemExit("killed inside the base merge")

        with (
            patch.object(LiveWorkspace, "merge", partial),
            self.assertRaises(SystemExit),
        ):
            self.walk(model_edit=edit, reviews=["approve", "approve"])
        halted = self.walk(self.no_worker)
        self.assert_unrecognized(halted, "items.txt", "No merge is under way")

    def test_a_base_force_pushed_after_the_kill_is_still_recognized_and_merged_from_its_new_head(
        self,
    ):
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        self.killed(edit)
        killed_base = seen["base"]
        rewritten = self.git(
            "-c",
            "user.name=Base",
            "-c",
            "user.email=base@example.com",
            "--git-dir",
            str(self.remote),
            "commit-tree",
            f"{killed_base}^{{tree}}",
            "-p",
            f"{killed_base}^",
            "-m",
            "Base rewritten",
        )
        self.git(
            "--git-dir",
            str(self.remote),
            "update-ref",
            f"refs/heads/{self.base}",
            rewritten,
        )
        resumed = self.walk(model_edit=edit, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(
            (seen["merging"], self.merge_parents()),
            (rewritten, [self.published_heads[0], rewritten]),
        )

    def test_a_git_command_killed_at_its_limit_inside_the_base_merge_halts_and_ready_merges_again(
        self,
    ):
        """Foreman killed the command and saw it end, so it removes the index lock that command left. The merge itself runs
        with no limit, as the check at the base does."""
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        real = subprocess.run
        limits = []

        def at_limit(command, **kwargs):
            result = real(command, **kwargs)
            if command[:3] == ["git", "merge", "--no-commit"]:
                limits.append(kwargs["timeout"])
                (self.checkout / ".git/index.lock").touch()
                raise subprocess.TimeoutExpired(command, 10)
            return result

        with patch("foreman.workspace.subprocess.run", at_limit):
            halted = self.walk(model_edit=edit, reviews=["approve", "approve"])
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("git_failed", "implement.prepare"),
            halted.get("halt_detail"),
        )
        self.assertIn("timed out", halted["halt_detail"])
        self.assertEqual(limits, [None])
        self.assertFalse((self.checkout / ".git/index.lock").exists())
        self.assertTrue(self.merging())
        self.assertTrue(ready_resumes(self.checkpoint, issue_thread(REPO, 8)))
        resumed = self.walk(model_edit=edit, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.merge_parents(), [self.published_heads[0], seen["base"]])

    def test_a_leftover_index_lock_on_a_resume_stops_git_failed_and_ready_goes_on_once_it_is_gone(
        self,
    ):
        edit, seen = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, self.resolve
        )
        lock = self.checkout / ".git/index.lock"
        self.killed(edit, after=lock.touch)
        halted = self.walk(self.no_worker)
        self.assertEqual(
            (halted["stop"], halted["steps"][-1]),
            ("git_failed", "implement.prepare"),
            halted.get("halt_detail"),
        )
        for words in ("index.lock", str(self.checkout)):
            self.assertIn(words, halted["halt_detail"])
        self.assertTrue(lock.exists() and self.merging())
        lock.unlink()
        self.assertTrue(ready_resumes(self.checkpoint, issue_thread(REPO, 8)))
        resumed = self.walk(model_edit=edit, reviews=["approve"])
        self.assertEqual(resumed["stop"], "merged", resumed.get("halt_detail"))
        self.assertEqual(self.merge_parents(), [self.published_heads[0], seen["base"]])

    def test_a_read_killed_at_its_limit_leaves_no_index_lock_of_its_own_and_keeps_another_gits(
        self,
    ):
        """Real Git, no mock. Porcelain diff refreshes the index under its lock once it has compared a touched file. A clean
        filter that outlasts the limit while the index it reads is locked holds the abandon proof's diff in that refresh."""
        edit, _ = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"},
            lambda: self.fail("No worker runs"),
        )
        self.killed(edit)
        git_dir = self.checkout / ".git"
        (git_dir / "info").mkdir(exist_ok=True)
        (git_dir / "info/attributes").write_text("* filter=slow\n")
        self.git(
            "config",
            "filter.slow.clean",
            'test -e "${GIT_INDEX_FILE:-.git/index}.lock" && sleep 3; cat',
        )
        merged = next(
            line.split("\t", 1)[1]
            for line in self.git("ls-files", "--stage").splitlines()
            if line.split()[2] == "0"
        )
        lock = git_dir / "index.lock"
        for touched, another_git in enumerate((None, "another Git's lock\n"), start=1):
            with self.subTest(another_git=another_git):
                os.utime(self.checkout / merged, (touched, touched))
                if another_git:
                    lock.write_text(another_git)
                with (
                    patch.dict(
                        "foreman.workspace.GIT_TIMEOUTS", {"status": 1, "diff": 1}
                    ),
                    self.assertRaisesRegex(WorkspaceError, "timed out after 1 seconds"),
                ):
                    LiveWorkspace(self.checkout).abandon_merge(
                        self.branch, self.published_heads[0], self.base
                    )
                self.assertEqual(
                    lock.read_text() if lock.exists() else None, another_git
                )
                self.assertTrue(self.merging())
        lock.unlink()

    def test_worktree_git_commands_use_extended_timeout_for_large_checkouts(self):
        seen: list[float | None] = []
        real_run = subprocess.run

        def capture(*args, **kwargs):
            seen.append(kwargs.get("timeout"))
            return real_run(*args, **kwargs)

        with patch("foreman.workspace.subprocess.run", side_effect=capture):
            LiveWorkspace(self.checkout)._git("worktree", "list")
        self.assertEqual(seen, [120])

    def test_IM18_a_builder_commit_on_a_conflict_repair_stops_commit_and_publishes_nothing(
        self,
    ):
        def commit_itself():
            self.resolve()
            self.git("commit", "-qam", "The builder's own merge commit")

        edit, _ = self.builder(
            {"items.txt": "main\n", "notes.txt": "main\n"}, commit_itself
        )
        result = self.walk(model_edit=edit, reviews=["approve", "approve"])
        self.assertEqual(
            (result["stop"], result["steps"][-1]),
            ("dirty_worktree", "implement.commit"),
            result.get("halt_detail"),
        )
        self.assertEqual(self.remote_head(), self.published_heads[0])
        self.assertEqual(
            self.git("log", "-1", "--format=%s"), "The builder's own merge commit"
        )


class AttemptContainerTest(PublicationFixture):
    """Prepare builds the run's attempt container from the contract at the pinned base, and edit's check runs in it (item 3)."""

    SECRET, VALUE = "PARTNER_AUTH_SECRET", "partner-test-value-6f1c2a"

    def test_prepare_builds_the_image_runs_setup_in_order_in_the_checkout_and_the_check_runs_there(
        self,
    ):
        installs = self.checkout.parent / "setup.log"
        self.set_contract(setup=[f"echo one >> {installs}", f"echo two >> {installs}"])
        self.assertEqual(self.walk().get("stop"), "merged")
        ((name, spec),) = self.containers.specs.items()
        self.assertEqual(
            (spec.image, spec.workdir, installs.read_text()),
            (IMAGE, self.checkout, "one\ntwo\n"),
        )
        ran = [(ran.command, ran.cwd) for ran in self.containers.ran]
        # Prepare runs the check at the base, edit runs it on the candidate and mutate runs the sample there (:525, :527, :529).
        self.assertEqual(
            ran,
            [
                ("test -e .git", self.checkout),
                (f"echo one >> {installs}", self.checkout),
                (f"echo two >> {installs}", self.checkout),
                (self.check, self.checkout),
                (self.check, self.checkout),
                (
                    f"printf '%s\\n' items.txt:1 | {{\n{proof_command(MUTATION)}\n}}",
                    self.checkout,
                ),
            ],
        )
        # The network is the container's only during setup.
        self.assertEqual(self.containers.isolated, {name})

    def test_a_contract_whose_network_is_run_keeps_the_container_connected(self):
        self.set_contract(extra="network: run\n")
        self.assertEqual(self.walk().get("stop"), "merged")
        self.assertEqual(
            (list(self.containers.specs), self.containers.isolated),
            (["container-1"], set()),
        )

    def test_a_setup_that_changes_the_checkout_stops_dirty_worktree_before_the_builder(
        self,
    ):
        self.set_contract(setup=["echo installed > items.txt"])
        result = self.walk(self.no_worker)
        self.assertEqual(
            (result["stop"], result["steps"][-1]),
            ("dirty_worktree", "implement.prepare"),
        )
        self.assertIn("setup commands changed tracked files", result["halt_detail"])

    def test_each_secret_gets_its_test_value_and_no_text_foreman_writes_holds_it(self):
        # The check passes on the clean base and fails on every candidate.
        self.set_contract(
            f'echo "auth=${self.SECRET}"; test -z "$(git status --porcelain)"',
            secrets=[self.SECRET],
        )
        logged = []
        with patch.dict(os.environ, {f"FOREMAN_TEST_{self.SECRET}": self.VALUE}):
            result = self.walk(check_log=lambda line: logged.append(redact(line)))
        self.assertEqual(result["stop"], "failed_check_cap")
        ((_, spec),) = self.containers.specs.items()
        self.assertEqual(dict(spec.secrets), {self.SECRET: self.VALUE})
        # The check printed the value, and the saved failure, the run log, the status comment and the checkpoint hold none of it.
        self.assertIn("auth=[redacted:Test Value]", result["checks"].failure_output)
        self.assertIn("auth=[redacted:Test Value]\n", logged)
        assert self.status is not None
        for text in (
            result["checks"].failure_output,
            "".join(logged),
            self.status,
            result["halt_detail"],
        ):
            self.assertNotIn(self.VALUE, text)
        for store in self.checkpoint.parent.glob(f"{self.checkpoint.name}*"):
            self.assertNotIn(self.VALUE.encode(), store.read_bytes())

    def test_a_missing_or_empty_test_value_stops_env_unavailable_naming_it(self):
        self.set_contract(secrets=[self.SECRET])
        for value in (None, "  "):
            with self.subTest(value=value), patch.dict(os.environ):
                os.environ.pop(f"FOREMAN_TEST_{self.SECRET}", None)
                if value is not None:
                    os.environ[f"FOREMAN_TEST_{self.SECRET}"] = value
                result = self.walk(self.no_worker)
                self.assertEqual(
                    (result["stop"], result["steps"][-1]),
                    ("env_unavailable", "implement.prepare"),
                )
                self.assertIn(
                    f"FOREMAN_TEST_{self.SECRET} is not set on the Foreman host",
                    result["halt_detail"],
                )
                self.assertEqual(self.containers.specs, {})

    def test_a_container_lost_during_the_check_is_no_check_result(self):
        """A check whose container vanished exits non-zero, but that exit is no failed check and no Git failure."""
        run, checks = self.containers.run, []

        def lost(name, command, **kwargs):
            # Prepare's check at the base runs first, so the candidate's check is the second.
            checks.extend([command] if command == self.check else [])
            if command == self.check and len(checks) == 2:
                self.containers.live.discard(name)
            return run(name, command, **kwargs)

        with patch.object(self.containers, "run", side_effect=lost):
            result = self.walk()
        self.assertEqual(
            (result["stop"], result["steps"][-1]), ("env_unavailable", "implement.edit")
        )
        self.assertIn(
            f"The container that ran {self.check!r} is gone", result["halt_detail"]
        )
        self.assertEqual(
            (result["checks"].verify_failures, result["checks"].verify), (0, "")
        )
        # Ready added again builds a new container and runs the check there.
        self.assertEqual(self.walk(self.no_worker).get("stop"), "merged")
        self.assertEqual(list(self.containers.specs), ["container-1", "container-2"])

    def test_the_container_mounts_the_checkout_gits_directory_read_only_and_the_runs_scratch_and_nothing_else(
        self,
    ):
        scratch = self.checkout.parent / "8.scratch"
        workspace = LiveWorkspace(
            self.checkout, scratch=scratch, containers=self.containers
        )
        workspace.prepare_container(base=self.git("rev-parse", "HEAD"), log=None)
        ((_, spec),) = self.containers.specs.items()
        common = (self.checkout / ".git").resolve()
        self.assertEqual(
            spec.mounts,
            (
                Mount(self.checkout),
                Mount(common, read_only=True),
                Mount(scratch),
                Mount(scratch / "verify-skill", read_only=True),
            ),
        )
        self.assertTrue(scratch.is_dir())
        # A second use in the same process finds the container running and builds none.
        workspace.prepare_container(base=self.git("rev-parse", "HEAD"), log=None)
        self.assertEqual(len(self.containers.specs), 1)

    def test_the_docker_launch_carries_only_the_image_mounts_network_and_test_value_names(
        self,
    ):
        """No App key, gh or Git credential, SSH agent, docker socket or host HOME enters the container, and no test value is
        an argument: docker reads each from its own environment."""
        spec = ContainerSpec(
            "/runs/8",
            IMAGE,
            self.checkout,
            (Mount(self.checkout), Mount(Path("/clone/.git"), read_only=True)),
            {self.SECRET: self.VALUE},
        )
        calls = []

        def docker(args, **kwargs):
            calls.append((args, kwargs.get("env")))
            return subprocess.CompletedProcess(args, 0, "", "")

        with (
            patch("foreman.container.subprocess.run", side_effect=docker),
            patch.dict(
                os.environ,
                {"GH_TOKEN": "ghs_hosttoken", "SSH_AUTH_SOCK": "/agent.sock"},
            ),
        ):
            name = DockerHost().create(spec, 1800)
        (network, _), (launch, env) = calls
        self.assertEqual(
            network,
            [
                "docker",
                "network",
                "create",
                "--label",
                "foreman.checkout=/runs/8",
                name,
            ],
        )
        self.assertEqual(
            launch,
            [
                "docker",
                "run",
                "--detach",
                "--rm",
                "--init",
                "--name",
                name,
                "--label",
                "foreman.checkout=/runs/8",
                "--network",
                name,
                "--workdir",
                str(self.checkout),
                "--mount",
                f"type=bind,source={self.checkout},target={self.checkout}",
                "--mount",
                "type=bind,source=/clone/.git,target=/clone/.git,readonly",
                "--env",
                self.SECRET,
                IMAGE,
                "tail",
                "-f",
                "/dev/null",
            ],
        )
        self.assertNotIn(self.VALUE, " ".join(launch))
        self.assertEqual(env[self.SECRET], self.VALUE)
        self.assertIn(f"{ContainerSpec.__name__}(label='/runs/8'", repr(spec))
        self.assertNotIn(self.VALUE, repr(spec))

    def test_a_command_still_running_at_its_limit_is_ended_and_reported_at_that_limit(
        self,
    ):
        """The docker exec client a check or setup runs through is killed at the limit, and its result is the limit."""
        lines: list[str] = []
        self.assertEqual(
            stream(["sh", "-c", "echo $$; exec sleep 5"], lines.append, 0.5),
            TimedOut(0.5),
        )
        with self.assertRaises(ProcessLookupError):
            os.kill(int(lines[0]), 0)


# The weakened-check fixture's check: it writes a JUnit XML report with one test case for each cases/*.t and accept/*.t file. A
# file that says skip is skipped, and one that says needs-items fails until items.txt exists, which makes the check exit 1.
WEAKENED_CHECK = """mkdir -p reports
status=0
{
  echo '<testsuites><testsuite name="check">'
  for f in cases/*.t accept/*.t; do
    [ -e "$f" ] || continue
    case=$(dirname "$f"); name=$(basename "$f" .t)
    if grep -q skip "$f"; then
      echo "<testcase classname=\\"$case\\" name=\\"$name\\"><skipped/></testcase>"
    elif grep -q needs-items "$f" && ! test -f items.txt; then
      echo "<testcase classname=\\"$case\\" name=\\"$name\\"><failure/></testcase>"
      status=1
    else
      echo "<testcase classname=\\"$case\\" name=\\"$name\\"/>"
    fi
  done
  echo '</testsuite></testsuites>'
} > reports/junit.xml
exit $status
"""


class WeakenedChecksTest(PublicationFixture):
    """IM7: edit compares the passing candidate with the base's report, the accepted tests and the protected files (item 10)."""

    def setUp(self):
        super().setUp()
        self.script = ".foreman/check.sh"
        (self.checkout / self.script).write_text(WEAKENED_CHECK)
        (self.checkout / ".gitignore").write_text("reports/\n")
        (self.checkout / "cases").mkdir()
        for name in ("kept", "old"):
            (self.checkout / "cases" / f"{name}.t").write_text("always\n")
        self.git("add", "--", self.script, ".gitignore", "cases")
        self.git("commit", "-qm", "Check")
        self.set_contract(f"sh {self.script}")
        self.builds: list[tuple[str, int]] = []
        self.writes: list[str] = []

    def deliver(self, item, *rounds, fixtures=()):
        """Run the issue with the slice. The builder's nth call makes the nth round's edits, then the real edit."""
        self.slice, script, edits = item, ScriptHandler(), iter(rounds)
        workspace = LiveWorkspace(
            self.checkout,
            scratch=self.checkout.with_suffix(".scratch"),
            containers=self.containers,
        )

        def handler(node, model, state, instruction):
            if node == "implement_tests":
                self.writes.append(
                    ChecksState.model_validate(state["checks"]).failure_output
                )
                (self.checkout / "accept").mkdir(exist_ok=True)
                (self.checkout / "accept/once.t").write_text("needs-items\n")
                paths = ["accept/once.t"]
                for path in fixtures:
                    self.write(path)()
                    paths.append(path)
                return Outcome(
                    "ran",
                    {
                        "tests": [
                            {
                                "path": path,
                                "criterion": item["criteria"][0]["text"],
                                "test_id": None,
                            }
                            for path in paths
                        ]
                    },
                    usage=SCRIPTED_USAGE,
                )
            if node == "implement":
                # Each call records the evidence it was given and how many PRs exist, so nothing publishes before the restore.
                self.builds.append(
                    (
                        ChecksState.model_validate(state["checks"]).failure_output,
                        len(self.created),
                    )
                )
                next(edits, lambda: None)()
                self.edit()
            return script(node, model, state, instruction)

        self.doctor_passed()
        return run_live_delivery(
            repo=REPO,
            issue=8,
            checkpoint=self.checkpoint,
            run=LiveRun(LiveForge(), workspace),
            dispatcher=handler,
        )

    def write(self, path, text="changed\n"):
        def change():
            (self.checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / path).write_text(text)

        return change

    def restore(self, *paths):
        def back():
            self.git("checkout", "main", "--", *paths)

        return back

    def assert_weakened_once(self, result, *evidence):
        self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
        (first, _), (second, published) = self.builds[:2]
        self.assertEqual(first, "")
        for line in evidence:
            self.assertIn(line, second)
        # The weakened round returned to edit before anything published, and it counted toward the failed-check cap.
        self.assertEqual(published, 0)
        self.assertEqual(result["checks"].verify_failures, 1)

    def test_IM7_each_weakening_returns_its_exact_files_to_edit_before_anything_publishes(
        self,
    ):
        cases = {
            "deleted test": (
                (lambda: (self.checkout / "cases/old.t").unlink()),
                self.restore("cases/old.t"),
                [
                    '["", ["check"], "cases", "old"] is missing in the candidate\'s report'
                ],
            ),
            "added skip": (
                self.write("cases/kept.t", "skip\n"),
                self.restore("cases/kept.t"),
                [
                    '["", ["check"], "cases", "kept"] is skipped in the candidate\'s report'
                ],
            ),
            "check command": (
                self.write(CONTRACT_PATH, contract_text("true").decode()),
                self.restore(CONTRACT_PATH),
                [f"{CONTRACT_PATH} is a protected file"],
            ),
            "verify skill": (
                self.write(VERIFY_SKILL_PATH),
                self.restore(VERIFY_SKILL_PATH),
                [f"{VERIFY_SKILL_PATH} is a protected file"],
            ),
            "CI workflow": (
                self.write(".github/workflows/test.yml"),
                lambda: (self.checkout / ".github/workflows/test.yml").unlink(),
                [".github/workflows/test.yml is a protected file"],
            ),
        }
        for name, (weaken, restore, evidence) in cases.items():
            with self.subTest(name):
                self.setUp()
                self.assert_weakened_once(
                    self.deliver(EMPTY_SLICE, weaken, restore), *evidence
                )

    def test_a_passing_check_that_writes_no_report_cannot_reuse_the_bases_report(self):
        self.set_contract(f"test -f skip-report || sh {self.script}")
        result = self.deliver(
            EMPTY_SLICE,
            self.write("skip-report"),
            lambda: (self.checkout / "skip-report").unlink(),
        )
        self.assert_weakened_once(result, "is missing in the candidate's report")

    def test_partial_report_cannot_hide_a_lost_case_or_duplicate(self):
        self.set_contract("""mkdir -p reports
cat > reports/junit.xml <<'XML'
<testsuite name="check"><testcase file="a.py" classname="same" name="same"/></testsuite>
XML
if ! test -f skip-report; then
cat > reports/extra.xml <<'XML'
<testsuite name="check"><testcase file="a.py" classname="same" name="same"/><testcase file="b.py" classname="same" name="same"/></testsuite>
XML
fi
""")
        contract = self.checkout / CONTRACT_PATH
        contract.write_text(
            contract.read_text().replace(
                "test_report: reports/junit.xml",
                "test_report: [reports/junit.xml, reports/extra.xml]",
            )
        )
        self.git("add", CONTRACT_PATH)
        self.git("commit", "-qm", "Declare both check reports")
        self.git("push", "-q", "origin", self.base)
        result = self.deliver(
            EMPTY_SLICE,
            self.write("skip-report"),
            lambda: (self.checkout / "skip-report").unlink(),
        )
        self.assert_weakened_once(
            result,
            '["a.py", ["check"], "same", "same"] is missing in the candidate\'s report (expected 2 cases, found 1)',
            '["b.py", ["check"], "same", "same"] is missing in the candidate\'s report (expected 1 cases, found 0)',
        )

    def test_IM7_an_edited_accepted_test_is_weakened(self):
        tested = {
            **EMPTY_SLICE,
            "criteria": [
                {"text": "The view lists every item once.", "proof": {"kind": "test"}}
            ],
        }
        result = self.deliver(
            tested,
            self.write("accept/once.t", "always\n"),
            self.write("accept/once.t", "needs-items\n"),
        )
        self.assert_weakened_once(result, "The accepted tests changed: accept/once.t")

    def test_a_test_writer_cannot_exempt_a_protected_file_as_a_fixture(self):
        tested = {
            **EMPTY_SLICE,
            "criteria": [{"text": "List each item.", "proof": {"kind": "test"}}],
        }
        result = self.deliver(
            tested,
            lambda: None,
            self.restore(VERIFY_SKILL_PATH),
            fixtures=[VERIFY_SKILL_PATH],
        )
        self.assertIn(f"{VERIFY_SKILL_PATH} is a protected file", self.writes[1])
        self.assertEqual(self.builds, [])
        self.assertEqual(
            sum(ran.command == self.check for ran in self.containers.ran), 1
        )
        self.assertFalse(self.created)
        self.assertEqual(result["stop"], "failed_check_cap")

    def test_a_renamed_check_script_is_rejected_before_the_candidate_check(self):
        sibling = self.checkout / ".foreman-example/check.sh"
        sibling.parent.mkdir()
        check_path = self.checkout / self.script

        def restore():
            self.assertEqual(
                sum(ran.command == self.check for ran in self.containers.ran), 1
            )
            sibling.rename(check_path)
            sibling.write_text("same prefix, outside the protected directory\n")

        result = self.deliver(EMPTY_SLICE, lambda: check_path.rename(sibling), restore)
        self.assert_weakened_once(result, f"{self.script} is a protected file")
        self.assertNotIn(".foreman-example/check.sh is", self.builds[1][0])

    def test_a_protected_slice_runs_its_edited_script(self):
        item = {**EMPTY_SLICE, "kind": "protected", "files": [self.script]}
        result = self.deliver(item, self.write(self.script, "exit 42\n"))
        self.assertEqual(result["stop"], "failed_check_cap")
        self.assertEqual(result["checks"].check_exit_code, 42)
        self.assertEqual(self.created, [])

    def test_confirmation_uses_the_protected_candidates_named_script_and_merge_sha(
        self,
    ):
        path = ".foreman/confirm.sh"
        self.write(path, "exit 1\n")()
        self.git("add", path)
        self.git("commit", "-qm", "Add confirmation script")
        production = {
            "command": f'sh {path} "$1"',
            "not_deployed_exit": 3,
            "timeout_seconds": 60,
        }
        self.set_contract(production=json.dumps(production))
        item = {**EMPTY_SLICE, "kind": "protected", "files": [path]}
        result = self.deliver(item, self.write(path, f'test "$1" = {"e" * 40}\n'))
        self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
        self.assertEqual(result["merge"].production_check.exit_code, 0)

    def test_IM7_a_listed_removed_test_may_be_missing(self):
        listed = {
            **EMPTY_SLICE,
            "removed_tests": [
                {
                    "test": '["", ["check"], "cases", "old"]',
                    "reason": "The view no longer has the old mode.",
                }
            ],
        }
        result = self.deliver(listed, lambda: (self.checkout / "cases/old.t").unlink())
        self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
        self.assertEqual((len(self.builds), result["checks"].verify_failures), (1, 0))
        self.assertNotIn(
            "cases/old.t",
            self.git("ls-tree", "-r", "--name-only", result["work"].head_sha),
        )

    def test_a_protected_slice_changes_only_the_protected_files_it_names_and_never_a_workflow(
        self,
    ):
        protected = {
            **EMPTY_SLICE,
            "kind": "protected",
            "files": [VERIFY_SKILL_PATH, ".github/workflows/test.yml"],
        }
        result = self.deliver(protected, self.write(VERIFY_SKILL_PATH))
        self.assertEqual(
            (result["stop"], result["checks"].verify_failures),
            ("merged", 0),
            result.get("halt_detail"),
        )
        self.setUp()
        result = self.deliver(
            protected,
            lambda: (
                self.write(VERIFY_SKILL_PATH)(),
                self.write(".github/workflows/test.yml")(),
                self.write(CONTRACT_PATH, contract_text("true").decode())(),
            ),
            lambda: (
                (self.checkout / ".github/workflows/test.yml").unlink(),
                self.restore(CONTRACT_PATH)(),
            ),
        )
        self.assert_weakened_once(
            result,
            ".github/workflows/test.yml is a protected file",
            f"{CONTRACT_PATH} is a protected file",
        )
        self.assertNotIn(VERIFY_SKILL_PATH + " is", self.builds[1][0])

    def reverting(self):
        """The base's last commit is the merge commit a Ready revert issue undoes, which the App filed and a saved run recorded.
        The commit added the test cases/added.t and items.txt."""
        (self.checkout / "cases/added.t").write_text("always\n")
        (self.checkout / "items.txt").write_text("merged\n")
        self.git("add", "--", "cases/added.t", "items.txt")
        self.git("commit", "-qm", "Merge the items")
        self.git("push", "-q", "origin", self.base)
        sha = self.git("rev-parse", "HEAD")
        item = {**EMPTY_SLICE, "kind": "revert", "merge_commit_sha": sha}
        self.issue_view = {
            "user": {"login": BOT_LOGIN},
            "body": slice_body(item) + "\n\n" + merge_marker("revert", REPO, sha),
        }
        self.fixture.enter_context(
            patch("foreman.runner.recorded_revert", return_value=sha)
        )
        return item

    def test_IM11_a_revert_deletes_exactly_its_merge_commits_tests_samples_no_mutation_and_publishes(
        self,
    ):
        # Every sampled line survives, so a sample of the revert's lines would return it to edit.
        self.set_contract(
            f"sh {self.script}",
            mutation='sed \'s/.*/{"line": "&", "id": "&", "result": "survived"}/\'',
        )
        result = self.deliver(
            self.reverting(), lambda: (self.checkout / "cases/added.t").unlink()
        )
        self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
        # Prepare routed prepared without the acceptance test writer, edit accepted the removal and mutate sampled nothing.
        self.assertNotIn("implement.tests", result["steps"])
        self.assertIn("implement.mutate", result["steps"])
        self.assertEqual(
            (
                len(self.builds),
                result["checks"].verify_failures,
                result["checks"].acceptance_tests,
            ),
            (1, 0, []),
        )
        self.assertNotIn(
            "cases/added.t",
            self.git("ls-tree", "-r", "--name-only", result["work"].head_sha),
        )

    def test_IM11_a_revert_that_deletes_any_other_test_is_weakened(self):
        result = self.deliver(
            self.reverting(),
            lambda: [
                (self.checkout / path).unlink()
                for path in ("cases/added.t", "cases/old.t")
            ],
            self.restore("cases/old.t"),
        )
        self.assert_weakened_once(
            result,
            '["", ["check"], "cases", "old"] is missing in the candidate\'s report',
            "The revert changes files merge commit ",
            "so it may not delete tests: cases/old.t",
        )

    def test_only_merge_revert_can_produce_a_revert_slice(self):
        # The spec worker's slice schema has no revert kind, so a drafted or supplied slice cannot claim one (:431-432).
        with self.assertRaises(ValidationError):
            Slice.model_validate({**EMPTY_SLICE, "kind": "revert"})
        self.assertNotIn("revert", json.dumps(Slice.model_json_schema()))

    def test_weakened_rounds_stop_at_the_failed_check_cap_and_publish_nothing(self):
        cap = load_config().max_review_rounds
        result = self.deliver(EMPTY_SLICE, *[self.write(VERIFY_SKILL_PATH)] * cap)
        self.assertEqual(result["stop"], "failed_check_cap", result.get("halt_detail"))
        self.assertIn(f"{VERIFY_SKILL_PATH} is a protected file", result["halt_detail"])
        self.assertEqual(
            (len(self.builds), result["checks"].verify_failures, self.created),
            (cap, cap, []),
        )
