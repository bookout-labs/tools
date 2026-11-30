from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from docs.graph.blueprint import project_actual as projection

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINT = ROOT / "docs" / "graph" / "blueprint"
GENERATED_TEXT = ("code-map.md", "files.txt", "files.yaml", "index.html", "missing-descriptions.txt")
PSTACK_REPO = os.environ.get("FOREMAN_PINNED_SKILL_REPO")
MATT_SKILLS_REPO = os.environ.get("FOREMAN_PINNED_MATT_SKILLS")


class BlueprintGenerationTest(unittest.TestCase):
    def test_builder_and_review_require_both_examples_in_the_check_section(self):
        examples = "both a visible success example and a visible failure example"
        builder = (BLUEPRINT / "prompts" / "implement.md").read_text(encoding="utf-8")
        review = (BLUEPRINT / "prompts" / "review.md").read_text(encoding="utf-8")
        self.assertIn(
            f"Under `### How you can check it`, give {examples}, each with its exact command and observed result. "
            "Say when an outcome is expected.",
            " ".join(builder.split()),
        )
        self.assertIn(f"The check section must give {examples}, each with evidence.", " ".join(review.split()))

    def test_spec_draft_statechart_is_always_in_the_drawing_runtime_and_review_index(self):
        target = projection.load_target()["stages"]["spec"]
        runtime = projection.project()["procedures"]["spec"]
        self.assertIn("draft", target["steps"])
        self.assertEqual(runtime["step"], "spec.draft")
        for surface, spec in (("approved blueprint", target), ("runtime projection", runtime)):
            with self.subTest(surface=surface):
                self.assertEqual([skill["when"] for skill in spec["skills"] if skill["ref"] == "statechart/SKILL.md"],
                                 ["always"])

        index = (BLUEPRINT / "index.html").read_text(encoding="utf-8")
        _, _, draft = index.partition('<a href="prompts/spec.md">Target prompt</a>')
        self.assertIn("Describe state transitions and invariants. Applied always.", draft.partition("</section>")[0])

    @unittest.skipUnless(PSTACK_REPO and MATT_SKILLS_REPO, "requires local checkouts with the pstack and mattpocock/skills pins")
    def test_generated_text_matches_blueprint(self):
        expected = {Path(name) for name in GENERATED_TEXT}
        expected.update(path.relative_to(BLUEPRINT) for path in (BLUEPRINT / "views").rglob("*.mmd"))

        with TemporaryDirectory() as scratch:
            output = Path(scratch) / "output"
            subprocess.run(
                [sys.executable, str(BLUEPRINT / "gen.py"), "--pstack", str(PSTACK_REPO),
                 "--matt-skills", str(MATT_SKILLS_REPO), "--output", str(output), "--no-svg"],
                check=True,
            )
            actual = {path.relative_to(output) for path in output.rglob("*") if path.is_file()}
            self.assertEqual(actual, expected)
            for path in sorted(expected):
                with self.subTest(path=path):
                    self.assertEqual((output / path).read_bytes(), (BLUEPRINT / path).read_bytes())

    def test_published_diagrams_match_render_checksums(self):
        views = BLUEPRINT / "views"
        sources = set(views.rglob("*.mmd"))
        renders = set(views.rglob("*.svg"))
        self.assertEqual(renders, {path.with_suffix(".svg") for path in sources})
        checksums = [
            f"{sha256(path.read_bytes()).hexdigest()}  {path.relative_to(views).as_posix()}"
            for path in sorted(sources | renders, key=lambda path: path.as_posix())
        ]
        self.assertEqual((views / "SHA256SUMS").read_text().splitlines(), checksums)
