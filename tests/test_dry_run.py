import json
import re
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from langgraph.checkpoint.memory import InMemorySaver

from foreman.cli import _print_run_rows, main
from foreman.contract import ContractError, parse_contract
from foreman.delivery import compile_delivery, run_delivery
from foreman.dry_run import DRY_CONTRACT, ScriptHandler
from foreman.state import ChecksState, PlanState, ReviewState, RunState
from test_delivery import walk
from tests import unittest


def walk_contract(contract):
    return run_delivery(ScriptHandler(), repo="a/b", request="x", contract=contract)


def transcript(text):
    return re.sub(
        r"^(?:usage below is cumulative across all invocations|raw tokens|work tokens|attempt |input tokens|output tokens|cache_read tokens|cache_creation tokens).*\n",
        "",
        text,
        flags=re.M,
    )


class DryRunTests(unittest.TestCase):
    def test_graph_has_one_check_step_and_no_dry_run_branches(self):
        with patch(
            "foreman.delivery.compile_delivery", wraps=compile_delivery
        ) as compile_graph:
            result = walk(ScriptHandler())
        self.assertIsInstance(
            compile_graph.call_args.kwargs["checkpointer"], InMemorySaver
        )
        self.assertEqual(result["merge"].status, "skipped")
        self.assertIsNone(result["merge"].receipt)
        self.assertNotIn("commands", result)
        graph = compile_delivery(
            *compile_graph.call_args.args,
            **{**compile_graph.call_args.kwargs, "scratch": None},
        )
        self.assertNotIn("verify_call", graph.get_graph().nodes)
        with self.assertRaisesRegex(ValueError, "thread_id"):
            graph.invoke(
                {
                    "review": ReviewState(),
                    "run": RunState(repo="org/repo"),
                    "checks": ChecksState(check=""),
                    "steps": [],
                    "plan": PlanState(),
                }
            )

    def test_cli_dry_run_takes_its_check_from_the_parsed_contract_fixture(self):
        output = StringIO()
        with (
            redirect_stdout(output),
            patch("foreman.delivery.run_delivery", wraps=run_delivery) as dry,
        ):
            self.assertEqual(
                main(
                    [
                        "run",
                        "delivery",
                        "--dry-run",
                        "--repo",
                        "DoctorCRE/doctorcre-engine",
                        "--request",
                        "Add a field",
                    ]
                ),
                0,
            )
        self.assertNotIn("contract", dry.call_args.kwargs)
        self.assertEqual(
            parse_contract(DRY_CONTRACT).check, "<check from .foreman/contract.yaml>"
        )
        self.assertIn("check <check from .foreman/contract.yaml>\n", output.getvalue())
        with (
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
            self.assertRaises(SystemExit),
        ):
            main(
                [
                    "run",
                    "delivery",
                    "--dry-run",
                    "--repo",
                    "a/b",
                    "--request",
                    "x",
                    "--check",
                    "exit 0",
                ]
            )
        # A malformed fixture fails in the parser, as a target repository's own file would.
        with self.assertRaisesRegex(ContractError, "verify_skill"):
            walk_contract(b"check: exit 0\n")

    def test_paused_dry_transcript_keeps_tokens(self):
        output = StringIO()
        with redirect_stdout(output):
            _print_run_rows(walk(ScriptHandler(triage="needs_human")), dry_run=True)
        self.assertRegex(
            transcript(output.getvalue()),
            "^claude spend \\$0\\.0 of \\$3\ntriage.admit\ntriage.route claude-opus-5-5-high\ndone needs_human\nWhich scope should this change cover\\?\n\n"
            "Reply on the issue under the configured GitHub identity. Start with foreman answer [0-9a-f-]{71} and",
        )

    def test_transcript_records_commands_without_running_them(self):
        commands = []
        output = StringIO()
        with redirect_stdout(output):
            _print_run_rows(
                walk(ScriptHandler(), commands=commands),
                commands=commands,
                dry_run=True,
            )
        body = """Closes #<issue>

<!-- foreman:pr-explanation -->

Foreman checked revision `<sha>` against base `<sha>`. The change adds or deletes 0 text lines.

### What changed and why

diff

This work addresses the cleared issue. Board saves a move

### Where it changes the drawing

This pull request changes no Foreman stage.

### How you can check it

Foreman verified the repository checks at this revision. The builder supplied no success or failure example.

### How to stop or reverse it

Before merge, post a comment on the issue with `foreman stop` on its first line. After merge, request a revert of this pull request.

<!-- /foreman:pr-explanation -->"""
        self.assertEqual(
            transcript(output.getvalue()),
            """claude spend $0.0 of $3
dry run: git switch -c '<issue>-board-saves-a-move-0a1b2c3d' 'refs/remotes/origin/<default-branch>'
dry run: git add --all
dry run: git commit -m '<issue>: Board saves a move

Co-Authored-By: gpt-6.2-sol-high <noreply@openai.com>'
dry run: git push --no-follow-tags origin 'refs/heads/<issue>-board-saves-a-move-0a1b2c3d:refs/heads/<issue>-board-saves-a-move-0a1b2c3d'
dry run: POST /repos/DoctorCRE/doctorcre-engine/pulls '{"head": "<issue>-board-saves-a-move-0a1b2c3d", "base": "<default-branch>", "title": "Board saves a move", "body": PR_BODY}'
dry run: POST /repos/DoctorCRE/doctorcre-engine/issues/1/comments '{"body": "Verify evidence.\\n\\n- passed: A move is stored.\\n  Observed: The scripted drive used the change.\\n  Evidence: captures/scripted.txt\\n\\nTested head: <sha>.\\n\\n<!-- foreman-verify:0a1b2c3d0a1b2c3d0a1b2c3d0a1b2c3d:1:<sha>:[redacted:Hex High Entropy String] -->"}'
triage.admit
triage.route claude-opus-5-5-high
spec.validate
spec.check grok-4.7-high
implement.prepare
implement.edit gpt-6.2-sol-high
implement.mutate
implement.commit
implement.publish
verify.drive claude-opus-5-5-high
verify.post
review.inspect claude-opus-5-5-high
review.demonstrate
review.post
review.route
merge.arm
merge.observe
check npm run check
merge skipped (dry run): POST /graphql '{"query": "mutation enablePullRequestAutoMerge($id:ID!, $head:GitObjectID!) {\\n  enablePullRequestAutoMerge(input:{pullRequestId:$id, expectedHeadOid:$head}) { clientMutationId }\\n}", "variables": {"id": "<node-id>", "head": "<sha>"}}'
done merge_pending
PR #1 at <sha>: dry run, so Foreman did not arm it. Waiting for GitHub to report the merge.
""".replace("PR_BODY", json.dumps(body)),
        )
