import sys
from time import monotonic

from foreman.container import TimedOut, ended, stream
from tests import unittest


class StreamTest(unittest.TestCase):
    def test_silent_command_stops_at_the_idle_deadline(self):
        start = monotonic()
        result = stream(["sh", "-c", "sleep 5 & wait"], None, 10.0, idle_timeout=0.3)

        self.assertEqual(result, TimedOut(0.3, idle=True))
        self.assertLess(monotonic() - start, 2.0)
        self.assertEqual(
            ended(result), "produced no output for 0.3 seconds and was stopped"
        )

    def test_partial_lines_on_stdout_and_stderr_keep_the_command_alive(self):
        output: list[str] = []
        command = """
import os
import time

for index in range(6):
    os.write(1 + index % 2, b'.')
    time.sleep(0.1)
os.write(1, b'\\r\\ndone\\n')
"""
        self.assertEqual(
            stream(
                [sys.executable, "-c", command], output.append, 5.0, idle_timeout=0.3
            ),
            0,
        )
        self.assertEqual(output, ["......\n", "done\n"])

    def test_chatty_command_stops_at_the_wall_deadline(self):
        output: list[str] = []
        start = monotonic()
        result = stream(
            ["sh", "-c", "while :; do echo progress; sleep 0.1; done"],
            output.append,
            0.6,
            idle_timeout=0.3,
        )

        self.assertEqual(result, TimedOut(0.6))
        self.assertLess(monotonic() - start, 2.0)
        self.assertGreaterEqual(len(output), 2)
