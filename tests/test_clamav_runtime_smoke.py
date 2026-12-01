import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("clamav_smoke", Path(__file__).with_name("clamav_runtime_smoke.py"))
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


class ClamavSmokeTests(unittest.TestCase):
    def run_smoke(self, first):
        with patch.object(sys, "argv", [
            "clamav_runtime_smoke.py", "--image", "example.invalid/clamav@sha256:" + "a" * 64,
        ]), patch.object(smoke.subprocess, "run", side_effect=[first, subprocess.CompletedProcess([], 1)]) as run:
            try:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    smoke.main()
            finally:
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args.args[0][:4], ["docker", "stop", "--time", "1"])
            return run, json.loads(output.getvalue())

    def test_success_reports_three_scans_and_stops_only_its_container(self):
        run, result = self.run_smoke(subprocess.CompletedProcess([], 0, "ClamAV 1.4.7\n" + "Time: 0.1 sec\n" * 3))
        self.assertEqual(result["median_seconds"], 0.1)
        arguments = run.call_args_list[0].args[0]
        name = arguments[arguments.index("--name") + 1]
        self.assertRegex(name, r"^ovm-clamav-[0-9a-f]{32}$")
        self.assertEqual(run.call_args_list[1].args[0], ["docker", "stop", "--time", "1", name])
        self.assertIn("--read-only", arguments)
        self.assertIn("none", arguments)

    def test_timeout_and_nonzero_exit_still_stop_the_container(self):
        for result, error in (
            (subprocess.TimeoutExpired("docker", 120), subprocess.TimeoutExpired),
            (subprocess.CompletedProcess([], 2, "private diagnostic"), RuntimeError),
            (subprocess.CompletedProcess([], 0, "ClamAV 1.4.7\nTime: 0.1 sec\n"), RuntimeError),
        ):
            with self.subTest(error=error.__name__), self.assertRaises(error):
                self.run_smoke(result)


if __name__ == "__main__":
    unittest.main()
