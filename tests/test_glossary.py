import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from foreman import glossary

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "glossary.toml").read_text(encoding="utf-8")


class GlossaryTests(unittest.TestCase):
    def test_live_glossary(self):
        self.assertEqual(glossary.load_glossary(), glossary.validate_glossary(SOURCE))
        candidate = (
            SOURCE
            + '\nidea = {meaning = "A new concept.", code_names = [], not = ["node.retired"]}'
        )
        self.assertIn("idea", glossary.validate_glossary(candidate))

    def test_invalid_glossary_mutations(self):
        for text, error in (
            (
                SOURCE.replace('"attempt_outcome.interrupted"]', "]"),
                r"missing: attempt_outcome.interrupted",
            ),
            ("broken = [\n" + SOURCE, "Invalid value"),
            (SOURCE + "\nbroken = []", "Malformed glossary row"),
            (
                SOURCE + '\nbroken = {meaning = "  ", code_names = []}',
                "meaning must be",
            ),
            (SOURCE + "\nbroken = {meaning = 3, code_names = []}", "meaning must be"),
            (
                SOURCE + '\nbroken = {meaning = "Example", code_names = false}',
                "code_names must be an array",
            ),
            (
                SOURCE + '\nbroken = {meaning = "Example", code_names = [3]}',
                "invalid code_names identifier",
            ),
            (
                SOURCE + '\nbroken = {meaning = "Example"}',
                "code_names must be an array",
            ),
            (
                SOURCE
                + '\nbroken = {meaning = "Example", code_names = [], extra = ""}',
                "unknown fields extra",
            ),
            (
                SOURCE
                + '\nbroken = {meaning = "Example", code_names = ["node.merge"]}',
                r"duplicate ownership: node.merge",
            ),
            (
                SOURCE
                + '\nbroken = {meaning = "Example", code_names = ["issue_label.ready"]}',
                r"stale: issue_label.ready",
            ),
            (
                SOURCE
                + '\nbroken = {meaning = "Example", code_names = [], not = ["node.merge"]}',
                r"forbidden: node.merge",
            ),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                glossary.validate_glossary(text)

    def test_missing_owner_data(self):
        for owner, empty in (
            ("HALTS", {}),
            ("STAGES", {}),
            ("RUN_LABELS", {}),
            ("WorkKind", str),
            ("AttemptRecord", dict),
        ):
            with self.subTest(owner=owner), patch.object(glossary, owner, empty):
                with self.assertRaisesRegex(ValueError, "Missing glossary"):
                    glossary.validate_glossary(SOURCE)

    def test_built_wheel_supplies_glossaries_to_the_review_worker(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            shutil.copytree(
                ROOT / "src",
                source / "src",
                symlinks=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"),
            )
            for name in ("pyproject.toml", "README.md", "glossary.toml"):
                shutil.copy(ROOT / name, source)
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from setuptools.build_meta import build_wheel; build_wheel('dist')",
                ],
                cwd=source,
                check=True,
                capture_output=True,
            )
            (wheel,) = (source / "dist").glob("*.whl")
            installed = Path(directory) / "installed"
            with ZipFile(wheel) as archive:
                self.assertEqual(
                    archive.read("foreman/glossary.toml"), SOURCE.encode("utf-8")
                )
                archive.extractall(installed)
            env = {
                **os.environ,
                "PYTHONPATH": os.pathsep.join(
                    map(str, (installed, ROOT, ROOT / "tests"))
                ),
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    """
from pathlib import Path
import unittest
from foreman import glossary
assert Path(glossary.__file__).is_relative_to(Path.cwd() / "installed")
unittest.main(module=None)
""",
                    "test_review_context.WorkspaceReviewContextTest.test_worker_reads_the_tools_proposal_at_the_committed_head",
                ],
                cwd=directory,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
