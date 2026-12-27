#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import production_compose as deploy


IMAGE = "python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"


class ProductionWaitSmoke(unittest.TestCase):
    def setUp(self):
        self.project = "ovm-wait-test-" + uuid.uuid4().hex
        self.run_tag = os.environ.get("OVM_WAIT_FIXTURE_RUN", uuid.uuid4().hex)
        self.directory = tempfile.TemporaryDirectory(prefix="ovm-wait-test-")
        self.addCleanup(self.directory.cleanup)
        self.environment = deploy.compose_env({})
        self.image_id = self.docker("image", "inspect", "--format", "{{.Id}}", IMAGE).strip()
        self.addCleanup(self.cleanup_containers)

    def docker(self, *arguments):
        return subprocess.check_output(["docker", *arguments], env=self.environment, text=True, timeout=30)

    def containers(self):
        ids = self.docker("ps", "-aq", "--no-trunc", "--filter",
                          "label=com.docker.compose.project=" + self.project).split()
        return json.loads(self.docker("inspect", *ids)) if ids else []

    def cleanup_containers(self):
        for container in self.containers():
            if (container["Config"]["Labels"].get("overmindv.test") != self.project
                    or container["Config"]["Labels"].get("overmindv.test.run") != self.run_tag
                    or container["Image"] != self.image_id
                    or not container["HostConfig"]["ReadonlyRootfs"]
                    or any(mount["Type"] != "tmpfs" for mount in container["Mounts"])):
                raise RuntimeError("refusing to remove an unexpected fixture container")
            self.docker("rm", "-f", container["Id"])

    def compose(self, migration_exit=0, healthy=True, retries=100):
        marker = "ready" if healthy else "never-ready"
        common = {
            "image": IMAGE, "pull_policy": "never", "user": "65532:65532",
            "read_only": True, "network_mode": "none", "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"], "cpus": 0.1,
            "mem_limit": "64m", "memswap_limit": "64m", "pids_limit": 32,
            "tmpfs": ["/tmp:rw,nosuid,nodev,noexec,size=4m,mode=1777"],
            "logging": {"driver": "none"},
            "labels": {"overmindv.test": self.project, "overmindv.test.run": self.run_tag},
        }
        fixture = {
            "name": self.project,
            "services": {
                "migration": {**common, "command": ["python", "-c", f"import time; time.sleep(.2); raise SystemExit({migration_exit})"]},
                "application": {
                    **common,
                    "command": ["python", "-c", "from pathlib import Path; import time; "
                                f"Path('/tmp/{marker}').write_text('keep'); time.sleep(120)"],
                    "depends_on": {"migration": {"condition": "service_completed_successfully"}},
                    "healthcheck": {
                        "test": ["CMD", "python", "-c", "import os; raise SystemExit(not os.path.isfile('/tmp/ready'))"],
                        "interval": "1s", "timeout": "5s", "retries": retries,
                    },
                },
            },
        }
        path = Path(self.directory.name) / "compose.json"
        path.write_text(json.dumps(fixture), encoding="utf-8")
        self.model = fixture
        return ["docker", "compose", "--project-directory", self.directory.name, "-f", str(path)]

    def report_status(self):
        try:
            containers = self.containers()
        except (OSError, subprocess.SubprocessError):
            print(json.dumps({"fixture_status": "unavailable"}), file=sys.stderr)
            return
        records = []
        for item in containers:
            state = item.get("State", {})
            health = state.get("Health", {})
            records.append({
                "service": item.get("Config", {}).get("Labels", {}).get("com.docker.compose.service"),
                "state": state.get("Status"), "exit_code": state.get("ExitCode"),
                "error": state.get("Error", "")[:160], "health": health.get("Status"),
                "health_log": [{"exit_code": entry.get("ExitCode"), "output": entry.get("Output", "")[:256]}
                               for entry in health.get("Log", [])[-3:]],
            })
        print(json.dumps({"fixture_status": records}), file=sys.stderr)

    def start_ready(self, compose):
        try:
            deploy.start_services(compose, self.environment, 15, self.model)
        except (ValueError, subprocess.SubprocessError):
            self.report_status()
            raise

    def start_rejected(self, compose, timeout):
        try:
            deploy.start_services(compose, self.environment, timeout, self.model)
        except (ValueError, subprocess.CalledProcessError):
            return
        self.report_status()
        self.fail("startup accepted an unready fixture")

    def by_service(self):
        actual = self.containers()
        for item in actual:
            host = item["HostConfig"]
            self.assertEqual(item["Config"]["User"], "65532:65532")
            self.assertEqual(host["NanoCpus"], 100_000_000)
            self.assertEqual(host["Memory"], 64 << 20)
            self.assertEqual(host["MemorySwap"], 64 << 20)
            self.assertEqual(host["PidsLimit"], 32)
            self.assertTrue(host["ReadonlyRootfs"])
            self.assertFalse(host["Privileged"])
            self.assertFalse(host.get("Binds"))
            self.assertFalse(host.get("PortBindings"))
            self.assertEqual(host["NetworkMode"], "none")
            self.assertEqual(host["CapDrop"], ["ALL"])
            self.assertIn("no-new-privileges:true", host["SecurityOpt"])
        return {item["Config"]["Labels"]["com.docker.compose.service"]: item for item in actual}

    def test_migration_finishes_before_ready_and_repeat_keeps_the_running_container(self):
        compose = self.compose()
        self.start_ready(compose)
        first = self.by_service()
        self.assertEqual(first["migration"]["State"]["ExitCode"], 0)
        self.assertEqual(first["application"]["State"]["Health"]["Status"], "healthy")
        started = datetime.fromisoformat(first["application"]["State"]["StartedAt"].replace("Z", "+00:00"))
        migrated = datetime.fromisoformat(first["migration"]["State"]["FinishedAt"].replace("Z", "+00:00"))
        self.assertGreaterEqual(started, migrated)
        self.start_ready(compose)
        repeated = self.by_service()
        self.assertEqual(repeated["application"]["Id"], first["application"]["Id"])
        self.assertEqual(self.docker("exec", repeated["application"]["Id"], "cat", "/tmp/ready"), "keep")

    def test_failed_migration_does_not_start_the_application(self):
        self.start_rejected(self.compose(migration_exit=7), 10)
        actual = self.by_service()
        self.assertEqual(actual["migration"]["State"]["ExitCode"], 7)
        self.assertEqual(actual["application"]["State"]["Status"], "created")

    def test_readiness_timeout_keeps_containers_for_inspection(self):
        self.start_rejected(self.compose(healthy=False), 2)
        actual = self.by_service()
        self.assertEqual(actual["application"]["State"]["Status"], "running")
        self.assertNotEqual(actual["application"]["State"]["Health"]["Status"], "healthy")
        self.assertEqual(self.docker("exec", actual["application"]["Id"], "cat", "/tmp/never-ready"), "keep")

    def test_unhealthy_service_is_not_accepted(self):
        self.start_rejected(self.compose(healthy=False, retries=1), 10)
        actual = self.by_service()
        self.assertEqual(actual["application"]["State"]["Status"], "running")
        self.assertEqual(actual["application"]["State"]["Health"]["Status"], "unhealthy")


if __name__ == "__main__":
    if os.environ.get("OVM_DISPOSABLE_COMPOSE") != "1":
        raise SystemExit("Set OVM_DISPOSABLE_COMPOSE=1 to run an isolated Compose fixture")
    unittest.main()
