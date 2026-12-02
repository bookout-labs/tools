from contextlib import closing, redirect_stderr, redirect_stdout
from importlib.machinery import ModuleSpec
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import ModuleType
from typing import TypedDict
import unittest
from unittest.mock import patch

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, JsonValue

from foreman.cli import main
from foreman.graphs import load_graph
from foreman.graphs.runtime import (
    Invocation,
    SharedResult,
    SharedState,
    open_checkpoint,
)


class DummyInput(BaseModel, strict=True, extra="forbid"):
    value: str = "default"


class DummyState(SharedState):
    value: str


class DummyOutput(TypedDict):
    value: str


class DummyCommand:
    def __init__(self) -> None:
        self.publications: list[str] = []

    def run(self, raw: dict[str, JsonValue], invocation: Invocation) -> SharedResult:
        parsed = DummyInput.model_validate(raw)
        evidence: dict[str, JsonValue] = {}
        if not invocation.dry_run:

            def finish(state: DummyState) -> DummyOutput:
                if invocation.publish:
                    self.publications.append(state["run_id"])
                return {"value": state["value"]}

            graph = StateGraph(
                DummyState, input_schema=DummyState, output_schema=DummyOutput
            )
            graph.add_node("finish", finish)
            graph.add_edge(START, "finish")
            graph.add_edge("finish", END)
            with open_checkpoint(invocation) as checkpoint:
                output = checkpoint.invoke(
                    graph,
                    {"value": parsed.value, "run_id": invocation.run_id},
                    context=None,
                )
                evidence["value"] = output["value"]
        return SharedResult(
            graph=invocation.graph,
            repo=invocation.repo,
            run_id=invocation.run_id,
            status="ok",
            evidence=evidence,
        )


class SharedGraphsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.state_home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict("os.environ", {"XDG_STATE_HOME": str(self.state_home)})
        )
        self.command = DummyCommand()
        module = ModuleType("dummy_shared_graph")
        module.command = self.command
        self.find = self.enterContext(
            patch(
                "foreman.graphs.find_spec",
                side_effect=lambda name: ModuleSpec(name, None),
            )
        )
        self.load = self.enterContext(
            patch("foreman.graphs.import_module", return_value=module)
        )

    def run_cli(
        self, graph: str, *flags: str, repo: str = "Example/Engine"
    ) -> tuple[int, str, str]:
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            try:
                code = main(["run", graph, "--repo", repo, *flags])
            except SystemExit as exc:
                code = int(exc.code)
        return code, out.getvalue(), err.getvalue()

    def test_registry_loads_only_the_requested_module(self) -> None:
        self.assertIsNone(load_graph("delivery"))
        self.find.assert_not_called()
        self.load.assert_not_called()
        for name in (
            "pr-review",
            "janitor",
            "migration-guard",
            "bug-repro",
            "doc-sync",
            "dep-upgrade",
        ):
            with self.subTest(name=name):
                self.assertIs(load_graph(name), self.command)
                module = "foreman.graphs." + name.replace("-", "_")
                self.find.assert_called_once_with(module)
                self.load.assert_called_once_with(module)
                self.find.reset_mock()
                self.load.reset_mock()

    def test_unknown_graph_lists_catalog(self) -> None:
        code, _, err = self.run_cli("../unknown")
        self.assertEqual(code, 2)
        self.assertIn("unknown graph", err)
        self.assertIn(
            "bug-repro, delivery, dep-upgrade, doc-sync, janitor, migration-guard, pr-review",
            err,
        )
        self.find.assert_not_called()

    def test_uninstalled_graph_and_broken_import_report_distinct_errors(self) -> None:
        self.find.side_effect = None
        self.find.return_value = None
        code, _, err = self.run_cli("pr-review")
        self.assertEqual(code, 2)
        self.assertIn("installed Foreman release does not include", err)
        self.load.assert_not_called()
        self.find.return_value = ModuleSpec("foreman.graphs.pr_review", None)
        self.load.side_effect = ModuleNotFoundError("internal_dependency")
        code, _, err = self.run_cli("pr-review")
        self.assertEqual(code, 1)
        self.assertIn("cannot load graph 'pr-review' (ModuleNotFoundError)", err)

    def test_shared_runs_checkpoint_separately_and_publish_only_on_opt_in(self) -> None:
        path = self.state_home / "input.json"
        path.write_text('{"value":"from file"}', encoding="utf-8")
        for graph, flags, value in (
            ("pr-review", [], "default"),
            ("doc-sync", ["--input", str(path), "--publish"], "from file"),
        ):
            code, out, err = self.run_cli(graph, *flags)
            self.assertEqual((code, err), (0, ""))
            result = SharedResult.model_validate_json(out)
            self.assertEqual((result.graph, result.evidence), (graph, {"value": value}))
            db = (
                self.state_home
                / "foreman"
                / "shared"
                / graph
                / result.run_id
                / "checkpoint.sqlite3"
            )
            with closing(
                sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
            ) as connection:
                row = connection.execute(
                    "SELECT 1 FROM checkpoints WHERE thread_id = ? LIMIT 1",
                    (result.run_id,),
                ).fetchone()
                self.assertIsNotNone(row)
            with SqliteSaver.from_conn_string(str(db)) as saver:
                stored = saver.get_tuple({"configurable": {"thread_id": result.run_id}})
                self.assertIsNotNone(stored)
                self.assertEqual(stored.checkpoint["channel_values"]["value"], value)
            self.assertEqual(
                self.command.publications, [result.run_id] if flags else []
            )
        self.assertFalse((self.state_home / "foreman" / "checkpoints.sqlite3").exists())

    def test_dry_run_validates_without_checkpointing(self) -> None:
        self.assertEqual(
            self.run_cli("doc-sync", "--dry-run"),
            (0, "dry run doc-sync Example/Engine\n", ""),
        )
        path = self.state_home / "input.json"
        for data in (b'{"value": 1}', b"[]", b'{"value":NaN}', b" " * (64 * 1024 + 1)):
            with self.subTest(size=len(data)):
                path.write_bytes(data)
                self.assertEqual(
                    self.run_cli("doc-sync", "--dry-run", "--input", str(path))[0], 2
                )
        for flags in (("--dry-run", "--publish"), ("--pub",), ("--issue", "1")):
            self.assertEqual(self.run_cli("doc-sync", *flags)[0], 2)
        self.assertEqual(self.run_cli("migration-guard", "--publish")[0], 2)
        self.assertEqual(self.run_cli("doc-sync", repo="Example/..")[0], 2)
        self.assertFalse((self.state_home / "foreman").exists())

    def test_delivery_still_uses_its_dry_run_and_rejects_shared_options(self) -> None:
        code, out, err = self.run_cli("delivery", "--dry-run", "--i", "1")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("done merge_pending", out)
        for flags in (("--publish",), ("--input", "unused.json")):
            self.assertEqual(self.run_cli("delivery", *flags)[0], 2)
        self.find.assert_not_called()
        self.load.assert_not_called()
