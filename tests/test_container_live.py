"""The attempt container on the host's real docker: Git read-only, the network during setup only, the mount check and the
check's limit. The unit suite's double stands in everywhere else, so these run only where FOREMAN_DOCKER_TESTS names an image
the host has, such as python:3.12, which carries sh and git."""

import tests

import json
from itertools import product
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest

from foreman.container import ContainerUnavailable, DockerHost, TimedOut
from foreman.contract import CONTRACT_PATH
from foreman.workspace import LiveWorkspace

IMAGE = os.environ.get("FOREMAN_DOCKER_TESTS", "")
# Colima shares the home directory, so each checkout sits in this one.
ROOT = Path(__file__).resolve().parents[1]
GIT = "git -c safe.directory='*'"


@unittest.skipUnless(
    IMAGE,
    "set FOREMAN_DOCKER_TESTS to a local image with sh and git to run against docker",
)
class LiveContainerTest(unittest.TestCase):
    def checkout(
        self, contract: str, *, under: Path = ROOT
    ) -> tuple[LiveWorkspace, str]:
        root = Path(
            self.enterContext(
                TemporaryDirectory(prefix=".scratch.container-", dir=under)
            )
        ).resolve()
        (root / CONTRACT_PATH).parent.mkdir()
        (root / CONTRACT_PATH).write_text(
            f"check: 'true'\nverify_skill: SKILL.md\ntest_report: junit.xml\nimage: {IMAGE}\nsecrets: []\n"
            "start: {command: 'true', health: 'true', timeout_seconds: 60}\n"
            "production_check: {command: 'true', not_deployed_exit: 3, timeout_seconds: 60}\n"
            "mutation: {command: cat, sample_cap: 1}\n" + contract
        )
        for args in (
            ("init", "-qb", "main"),
            ("add", "--all"),
            (
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@example.test",
                "commit",
                "-qm",
                "Base",
            ),
        ):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
        workspace = LiveWorkspace(root, containers=DockerHost())
        self.addCleanup(workspace.remove_container)
        return workspace, subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip()

    def test_git_reads_work_in_the_container_and_its_writes_fail(self):
        workspace, base = self.checkout("setup: []\n")
        self.assertEqual(
            workspace.run(
                f"{GIT} rev-parse HEAD | grep -qx {base}", base=base, log=None
            ),
            0,
        )
        output = []
        self.assertNotEqual(
            workspace.run(f"{GIT} switch -qc other", base=base, log=output.append), 0
        )
        self.assertIn("Read-only file system", "".join(output))
        self.assertEqual(
            subprocess.check_output(
                ["git", "branch", "--show-current"], cwd=workspace.root, text=True
            ).strip(),
            "main",
        )

    def test_the_container_has_the_network_during_setup_only_unless_the_contract_keeps_it(
        self,
    ):
        interfaces = "ls /sys/class/net | sort | tr '\\n' ' '"
        workspace, base = self.checkout(f'setup: ["{interfaces} > during-setup"]\n')
        self.assertEqual(
            workspace.run(f'test "$({interfaces})" = "lo "', base=base, log=None), 0
        )
        self.assertNotEqual((workspace.root / "during-setup").read_text(), "lo ")
        kept, base = self.checkout("setup: []\nnetwork: run\n")
        self.assertNotEqual(
            kept.run(f'test "$({interfaces})" = "lo "', base=base, log=None), 0
        )

    def test_a_checkout_the_container_host_does_not_share_stops_with_its_path(self):
        """Colima shares only some host paths. Docker refuses a mount it cannot see, or mounts it empty, and either way the
        build stops with the checkout's path."""
        workspace, base = self.checkout("setup: []\n", under=Path("/tmp"))
        with self.assertRaisesRegex(ContainerUnavailable, workspace.root.name):
            workspace.prepare_container(base=base, log=None)

    def test_a_check_at_its_limit_is_ended_and_its_container_removed(self):
        workspace, base = self.checkout("setup: []\ncheck_timeout_seconds: 2\n")
        workspace.prepare_container(base=base, log=None)
        name = workspace.containers.leftovers(str(workspace.root))
        self.assertEqual(workspace.run("sleep 60", base=base, log=None), TimedOut(2))
        self.assertFalse(workspace.containers.running(name[0]))

    def test_interrupted_exec_reaps_the_command_before_the_next_call(self):
        def call(request_id, command):
            return (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": "tools/call",
                        "params": {"name": "exec", "arguments": {"command": command}},
                    }
                )
                + "\n"
            )

        for cancelled, background in product((False, True), repeat=2):
            with self.subTest(cancelled=cancelled, background=background):
                workspace, base = self.checkout("setup: []\n")
                name, _ = workspace.container_route(base)
                old_command = """
                    echo before interruption
                    (while [ ! -f successor ]; do sleep 0.02; done; echo leaked > late-write) &
                    echo $! > child-pid
                    echo $$ > command-pid
                """ + ("exit 0" if background else "wait")
                next_command = """
                    : > successor
                    for pidfile in command-pid child-pid; do
                        if kill -0 "$(cat "$pidfile")" 2>/dev/null; then echo "$pidfile still alive"; exit 1; fi
                    done
                    sleep 0.1
                    test ! -f late-write && echo next output
                """
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "foreman.exec_tool",
                        name,
                        str(workspace.root),
                        "10" if cancelled else "1",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                ) as server:
                    assert server.stdin is not None
                    try:
                        server.stdin.write(call(1, old_command))
                        server.stdin.flush()
                        until = time.monotonic() + 5
                        pidfile = workspace.root / "command-pid"
                        while (
                            not (pidfile.exists() and pidfile.read_text().strip())
                            and time.monotonic() < until
                        ):
                            time.sleep(0.02)
                        self.assertTrue(
                            pidfile.exists() and pidfile.read_text().strip()
                        )
                        if background:
                            subprocess.run(
                                [
                                    "docker",
                                    "exec",
                                    name,
                                    "sh",
                                    "-c",
                                    'while kill -0 "$1" 2>/dev/null; do sleep 0.02; done',
                                    "sh",
                                    pidfile.read_text().strip(),
                                ],
                                check=True,
                                timeout=5,
                            )
                        requests = call(2, next_command)
                        if cancelled:
                            requests += (
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "notifications/cancelled",
                                        "params": {"requestId": 1},
                                    }
                                )
                                + "\n"
                            )
                        output, _ = server.communicate(requests, timeout=5)
                    finally:
                        if server.poll() is None:
                            server.kill()
                self.assertEqual(server.returncode, 0)
                replies = [json.loads(line) for line in output.splitlines()]
                self.assertEqual(
                    [reply["id"] for reply in replies], [2] if cancelled else [1, 2]
                )
                if not cancelled:
                    self.assertTrue(replies[0]["result"]["isError"])
                    timed_out = replies[0]["result"]["content"][0]["text"]
                    self.assertIn("before interruption", timed_out)
                    self.assertIn("did not end within 1 seconds", timed_out)
                self.assertEqual(
                    replies[-1]["result"],
                    {
                        "isError": False,
                        "content": [
                            {
                                "type": "text",
                                "text": "next output\n\nThe command exited with 0.",
                            }
                        ],
                    },
                )
                self.assertFalse((workspace.root / "late-write").exists())
