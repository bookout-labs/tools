from pathlib import Path
from time import monotonic
from unittest.mock import patch

from foreman.container import ContainerSpec, stream
from foreman.exec_tool import run
from tests import unittest
from tests.container_double import HostContainers


class LocalHost(HostContainers):
    def run(self, name, command, *, cwd, log, timeout, idle_timeout=None, cancel=None):
        return stream(["sh", "-c", command], log, timeout, idle_timeout=idle_timeout)


class ExecToolTest(unittest.TestCase):
    def test_exec_stops_a_silent_subprocess_with_the_configured_idle_timeout(self):
        start = monotonic()
        with patch.dict("os.environ", {"FOREMAN_EXEC_IDLE_TIMEOUT_SECONDS": "0.3"}):
            text, error = run(LocalHost(), "fixture", Path.cwd(), 10.0, (), "sleep 5")

        self.assertTrue(error)
        self.assertLess(monotonic() - start, 2.0)
        self.assertIn("produced no output for 0.3 seconds and was stopped", text)

    def test_default_idle_timeout_and_wall_cap(self):
        path = Path.cwd()
        host = HostContainers(hangs={"sleep 5"})
        container = host.create(ContainerSpec("fixture", "fixture", path, ()), 10.0)
        with patch.dict("os.environ", {"FOREMAN_EXEC_IDLE_TIMEOUT_SECONDS": "0"}):
            text, error = run(host, container, path, 1800.0, (), "sleep 5")
            self.assertTrue(error)
            self.assertIn("produced no output for 180 seconds and was stopped", text)
        with patch.dict("os.environ", {"FOREMAN_EXEC_IDLE_TIMEOUT_SECONDS": "42"}):
            text, error = run(host, container, path, 5.0, (), "sleep 5")
            self.assertTrue(error)
            self.assertIn("did not end within 5 seconds", text)
