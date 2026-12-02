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
GENERATED_TEXT = (
    "code-map.md",
    "files.txt",
    "files.yaml",
    "index.html",
    "missing-descriptions.txt",
)
PSTACK_REPO = os.environ.get("FOREMAN_PINNED_SKILL_REPO")
MATT_SKILLS_REPO = os.environ.get("FOREMAN_PINNED_MATT_SKILLS")


class BlueprintGenerationTest(unittest.TestCase):
    def test_builder_puts_both_examples_in_the_check_section(self):
        examples = "both a visible success example and a visible failure example"
        builder = (BLUEPRINT / "prompts" / "implement.md").read_text(encoding="utf-8")
        self.assertIn(
            f"Under `### How you can check it`, give {examples}, each with its exact command and observed result. "
            "Say when an outcome is expected.",
            " ".join(builder.split()),
        )

    def test_builder_writes_the_explanation_for_the_published_pull_request(self):
        builder = (BLUEPRINT / "prompts" / "implement.md").read_text(encoding="utf-8")
        self.assertEqual(
            builder,
            (ROOT / "src/foreman/stages/implement.md").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "Write the explanation as it will appear on the published pull request, treating publication and the checks you ran as complete.",
            builder,
        )

    def test_builder_uses_current_results_instead_of_prior_verify_links(self):
        builder = (BLUEPRINT / "prompts" / "implement.md").read_text(encoding="utf-8")
        check_section = builder.partition("Under `### How you can check it`")[
            2
        ].partition("\nWrite the explanation")[0]
        instruction = " ".join(check_section.split())
        self.assertIn(
            "Report the commands you ran and the results you observed on this revision.",
            instruction,
        )
        self.assertIn(
            "Describe the accepted red/green test evidence when available.", instruction
        )
        self.assertIn(
            "Omit prior Verify comment links from the explanation. Verify posts fresh evidence after publication.",
            instruction,
        )

    def test_spec_requires_pre_merge_proof_at_the_candidate_revision(self):
        spec = (BLUEPRINT / "prompts" / "spec.md").read_text(encoding="utf-8")
        self.assertEqual(
            spec, (ROOT / "src/foreman/stages/spec.md").read_text(encoding="utf-8")
        )
        self.assertIn(
            "Every slice acceptance criterion must be provable before merge at the candidate revision. "
            "Keep the post-merge `production_check` out of slice acceptance criteria. "
            "Foreman runs the contract's `production_check` itself after merge.",
            " ".join(spec.split()),
        )

    def test_spec_check_flags_drive_criteria_that_require_merge(self):
        spec_check = (BLUEPRINT / "prompts" / "spec_check.md").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            spec_check,
            (ROOT / "src/foreman/stages/spec_check.md").read_text(encoding="utf-8"),
        )
        question_three = spec_check.partition("\n3. ")[2].partition("\n\n")[0]
        self.assertIn(
            "Verify runs before merge. Flag any drivable criterion that requires the pull request "
            "to already be merged, such as running the contract's post-merge `production_check`. "
            "Foreman runs that check itself after merge.",
            " ".join(question_three.split()),
        )

    def test_spec_draft_statechart_is_always_in_the_drawing_runtime_and_review_index(
        self,
    ):
        target = projection.load_target()["stages"]["spec"]
        runtime = projection.project()["procedures"]["spec"]
        self.assertIn("draft", target["steps"])
        self.assertEqual(runtime["step"], "spec.draft")
        for surface, spec in (
            ("approved blueprint", target),
            ("runtime projection", runtime),
        ):
            with self.subTest(surface=surface):
                self.assertEqual(
                    [
                        skill["when"]
                        for skill in spec["skills"]
                        if skill["ref"] == "statechart/SKILL.md"
                    ],
                    ["always"],
                )

        index = (BLUEPRINT / "index.html").read_text(encoding="utf-8")
        _, _, draft = index.partition('<a href="prompts/spec.md">Target prompt</a>')
        self.assertIn(
            "Describe state transitions and invariants. Applied always.",
            draft.partition("</section>")[0],
        )

    @unittest.skipUnless(
        PSTACK_REPO and MATT_SKILLS_REPO,
        "requires local checkouts with the pstack and mattpocock/skills pins",
    )
    def test_generated_text_matches_blueprint(self):
        expected = {Path(name) for name in GENERATED_TEXT}
        expected.update(
            path.relative_to(BLUEPRINT) for path in (BLUEPRINT / "views").rglob("*.mmd")
        )

        with TemporaryDirectory() as scratch:
            output = Path(scratch) / "output"
            subprocess.run(
                [
                    sys.executable,
                    str(BLUEPRINT / "gen.py"),
                    "--pstack",
                    str(PSTACK_REPO),
                    "--matt-skills",
                    str(MATT_SKILLS_REPO),
                    "--output",
                    str(output),
                    "--no-svg",
                ],
                check=True,
            )
            actual = {
                path.relative_to(output) for path in output.rglob("*") if path.is_file()
            }
            self.assertEqual(actual, expected)
            for path in sorted(expected):
                with self.subTest(path=path):
                    self.assertEqual(
                        (output / path).read_bytes(), (BLUEPRINT / path).read_bytes()
                    )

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
