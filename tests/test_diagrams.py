from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from foreman.cli import main
from foreman.delivery import diagram


ROOT = Path(__file__).resolve().parents[1]


class DiagramTests(unittest.TestCase):
    def test_committed_delivery_diagram_matches_compiled_graph(self):
        drawing = diagram()
        self.assertEqual(
            (ROOT / "docs/graph/delivery.mmd").read_bytes(), drawing.encode()
        )
        readme = (ROOT / "README.md").read_text()
        embedded = readme.split("<!-- graph:start -->\n", 1)[1].split(
            "\n<!-- graph:end -->", 1
        )[0]
        self.assertEqual(embedded, f"### Today's code\n\n```mermaid\n{drawing}```")

    def test_write_embeds_compiled_delivery_diagram(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            graph = root / "docs/graph"
            graph.mkdir(parents=True)
            readme = root / "README.md"
            readme.write_text(
                "before\n<!-- graph:start -->\nold\n<!-- graph:end -->\nafter\n"
            )

            with patch("foreman.cli.Path.cwd", return_value=root):
                self.assertEqual(main(["diagram", "--write"]), 0)

            drawing = diagram()
            self.assertEqual((graph / "delivery.mmd").read_text(), drawing)
            self.assertEqual(
                readme.read_text(),
                f"before\n<!-- graph:start -->\n### Today's code\n\n```mermaid\n{drawing}"
                "```\n<!-- graph:end -->\nafter\n",
            )

    def test_write_rejects_missing_directory_or_markers_without_writes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            graph = root / "docs/graph"
            readme = root / "README.md"
            for text in (
                None,
                "missing markers",
                "<!-- graph:end --><!-- graph:start -->",
            ):
                if text is not None:
                    graph.mkdir(parents=True, exist_ok=True)
                    readme.write_text(text)
                error = StringIO()
                with (
                    patch("foreman.cli.Path.cwd", return_value=root),
                    redirect_stderr(error),
                ):
                    self.assertEqual(main(["diagram", "--write"]), 2)
                self.assertIn("cannot write diagrams:", error.getvalue())
                self.assertFalse((graph / "delivery.mmd").exists())
                if text is not None:
                    self.assertEqual(readme.read_text(), text)
