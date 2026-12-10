import json
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
APPS = ("users", "entities", "tasks", "feed", "task-hunter", "recommendations", "content", "media")


def compose(*args, profiles=(), rating=False):
    command = ["docker", "compose", "--env-file", ".env.example", "-p", "ovm28-test", "-f", "docker-compose.yml"]
    if rating:
        command.extend(("-f", "docker-compose.rating.yml"))
    for profile in profiles:
        command.extend(("--profile", profile))
    return json.loads(subprocess.check_output([*command, *args], cwd=ROOT, text=True))


class LocalBuildComposeTest(unittest.TestCase):
    def test_application_image_is_built_once_and_used_for_migrations(self):
        services = compose("config", "--format", "json")["services"]
        for name in APPS:
            with self.subTest(service=name):
                app, migration = services[name], services[f"{name}-migrate"]
                self.assertEqual(app["image"], f"ovm28-test-{name}")
                self.assertEqual(migration["image"], app["image"])
                self.assertNotIn("build", migration)
                self.assertEqual(migration["pull_policy"], "never")
                self.assertEqual(app["depends_on"][f"{name}-migrate"]["condition"], "service_completed_successfully")

    def test_active_profiles_control_which_images_are_built(self):
        base = {"api-gateway", "frontend", "media-renderer", *APPS}
        for profiles, rating, extra in (
            ((), False, set()),
            (("sandbox",), False, {"sandbox"}),
            (("sandbox", "gojudge"), True, {"sandbox", "gojudge", "rating"}),
        ):
            with self.subTest(profiles=profiles, rating=rating):
                targets = compose("build", "--print", profiles=profiles, rating=rating)["target"]
                self.assertEqual(set(targets), base | extra)

    def test_up_builds_once_and_start_reuses_the_selected_images(self):
        for target in ("up", "start"):
            with self.subTest(target=target):
                lines = subprocess.check_output(
                    ["make", "-n", target, "SANDBOX=1", "RATING=1", "BUILD_PARALLEL=1"],
                    cwd=ROOT, text=True,
                ).splitlines()
                compose_lines = [line for line in lines if "docker compose" in line]
                expected = 2 if target == "up" else 1
                self.assertEqual(len(compose_lines), expected)
                for line in compose_lines:
                    self.assertIn("-f docker-compose.rating.yml", line)
                    self.assertIn("--profile sandbox", line)
                if target == "up":
                    self.assertTrue(compose_lines[0].endswith("--parallel 1 build"))
                self.assertIn(" up -d --no-build --wait", compose_lines[-1])
                self.assertEqual("--pull never" in compose_lines[-1], target == "start")

    def test_kafka_ui_is_only_in_the_diagnostics_profile(self):
        default = compose("config", "--format", "json")["services"]
        diagnostics = compose("config", "--format", "json", profiles=("diagnostics",))["services"]
        self.assertIn("kafka", default)
        self.assertEqual(set(diagnostics) - set(default), {"kafka-ui"})
        self.assertEqual(diagnostics["kafka-ui"]["depends_on"]["kafka"]["condition"], "service_healthy")

    def test_kafka_ui_can_be_started_and_managed_separately(self):
        launch = subprocess.check_output(["make", "-n", "kafka-ui"], cwd=ROOT, text=True)
        self.assertIn(" up -d --no-build kafka-ui", launch)
        for target in ("status", "down", "clean"):
            with self.subTest(target=target):
                management = subprocess.check_output(["make", "-n", target], cwd=ROOT, text=True)
                self.assertIn("--profile diagnostics", management)
