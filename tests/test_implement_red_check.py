"""The red command proves acceptance tests while the full check gates the build."""

from foreman.adapters import Outcome
from foreman.contract import CONTRACT_PATH, ContractError, parse_contract
from foreman.delivery import LiveRun
from foreman.dry_run import SCRIPTED_USAGE, ScriptHandler
from foreman.github import LiveForge
from foreman.runner import run_live_delivery
from foreman.workspace import LiveWorkspace
from publication_fixture import PublicationFixture, contract_text, proof_command
from test_acceptance_tests import CHECK_SCRIPT, TESTED
from tests import unittest


class RedCheckContractTests(unittest.TestCase):
    def test_red_command_is_optional_and_uses_command_validation(self):
        self.assertIsNone(parse_contract(contract_text()).red_check)
        for value in ("42", '""', '"   "'):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ContractError, "red_check"),
            ):
                parse_contract(contract_text(extra=f"red_check: {value}\n"))


class RedCheckDeliveryTests(PublicationFixture):
    def test_targeted_red_and_full_green_check_use_their_own_commands(self):
        self.slice = TESTED
        full, red = "sh .foreman/check.sh", "sh .foreman/red.sh"
        (self.checkout / ".foreman/check.sh").write_text(CHECK_SCRIPT)
        (self.checkout / ".foreman/red.sh").write_text(
            CHECK_SCRIPT.replace("accept/*.t accept/*.bytes", "accept/once.t").replace(
                """  echo '<testcase classname="base" name="kept"/>'\n""", ""
            )
        )
        (self.checkout / ".gitignore").write_text("reports/\n")
        (self.checkout / CONTRACT_PATH).write_bytes(
            contract_text(full, extra=f"red_check: {red}\n")
        )
        self.git("add", "--all")
        self.git("commit", "-qm", "Configure a targeted red check")
        self.git("push", "-q", "origin", self.base)
        workspace = LiveWorkspace(
            self.checkout,
            scratch=self.checkout.with_suffix(".scratch"),
            containers=self.containers,
        )
        script = ScriptHandler()

        def handler(node, model, state, instruction):
            if node == "implement_tests":
                acceptance = self.checkout / "accept" / "once.t"
                acceptance.parent.mkdir(exist_ok=True)
                acceptance.write_text("needs-items\n")
                return Outcome(
                    "ran",
                    {
                        "tests": [
                            {
                                "path": "accept/once.t",
                                "criterion": TESTED["criteria"][0]["text"],
                                "test_id": None,
                            }
                        ]
                    },
                    usage=SCRIPTED_USAGE,
                )
            if node == "implement":
                self.edit()
            return script(node, model, state, instruction)

        self.doctor_passed()
        result = run_live_delivery(
            repo="Example/Engine",
            issue=8,
            checkpoint=self.checkpoint,
            run=LiveRun(LiveForge(), workspace),
            dispatcher=handler,
        )
        self.assertEqual(result["stop"], "merged", result.get("halt_detail"))
        commands = [
            run.command
            for run in self.containers.ran
            if run.command in {proof_command(full), red}
        ]
        self.assertEqual(commands, [proof_command(full), red, proof_command(full)])
