import json
from unittest import TestCase
from unittest.mock import Mock

from foreman.contracts import InvalidOutput
from foreman.workspace import LargePlan, Workspace


class TraceInputsTest(TestCase):
    def setUp(self):
        self.base = "a" * 40
        self.selection = LargePlan("d" * 40, "plan.yaml")
        self.files = {
            "plan.yaml": json.dumps(
                {
                    "base": self.base,
                    **dict.fromkeys(
                        (
                            "brief",
                            "glossary",
                            "decisions",
                            "keep_or_drop",
                            "slices",
                            "trace",
                        ),
                        "plan.md",
                    ),
                    "drawing": "drawing.md",
                    "projection": "checks/verification.md",
                    "fixture": "fixture.json",
                    "starting_state": "state.json",
                }
            ).encode(),
            "plan.md": b"Other indexed material",
            "drawing.md": b"Approved drawing",
            "checks/verification.md": "Vérifier le résultat".encode(),
            "fixture.json": b'{"scenario": "fixed"}',
            "state.json": b'{"state": "initial"}',
            "verification.md": b"Unindexed verification material",
        }
        self.workspace = Mock(spec=Workspace)
        self.workspace.tracked_file.side_effect = lambda commit, path: (
            self.files.get(path) if commit == self.selection.drawing else None
        )

    def test_exports_only_trace_inputs_from_the_pinned_index(self):
        self.assertEqual(
            self.selection.trace_inputs(self.workspace, self.base),
            {
                "drawing": ["drawing.md", "Approved drawing"],
                "projection": ["checks/verification.md", "Vérifier le résultat"],
                "fixture": ["fixture.json", '{"scenario": "fixed"}'],
                "starting_state": ["state.json", '{"state": "initial"}'],
            },
        )

    def test_missing_pinned_projection_does_not_fall_back_to_an_unindexed_file(self):
        del self.files["checks/verification.md"]
        with self.assertRaisesRegex(InvalidOutput, "Correct projection"):
            self.selection.trace_inputs(self.workspace, self.base)
