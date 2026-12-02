import unittest

from docs.graph.blueprint import project_actual as projection


class BlueprintProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.target = projection.load_target()
        cls.waivers = projection.load_waivers()

    def test_compiled_graph_matches_blueprint_and_current_waivers(self):
        self.assertEqual(self.waivers, {})
        errors = projection.check(
            projection.compare(self.target, projection.project()), self.waivers
        )
        self.assertFalse(errors, "\n".join(errors))


if __name__ == "__main__":
    unittest.main()
