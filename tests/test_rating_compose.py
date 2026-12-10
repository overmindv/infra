import json
import os
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class RatingComposeTest(unittest.TestCase):
    def config(self, *files, **environment):
        command = ["docker", "compose", "--env-file", ".env.example", "-f", "docker-compose.yml"]
        for name in files:
            command.extend(["-f", name])
        command.extend(["config", "--format", "json"])
        result = subprocess.run(command, cwd=ROOT, capture_output=True, check=True, timeout=30, env={**os.environ, **environment})
        return json.loads(result.stdout)["services"]

    def test_rating_group_has_its_own_read_mapping(self):
        plan = subprocess.check_output(["sh", "scripts/kafka/topics.sh", "plan"], cwd=ROOT, text=True)
        self.assertIn("content.contribution.v1 262144 content rating rating-editorial-v1", plan.splitlines())

    def test_opt_in_launch_enables_content_publishing(self):
        command = ["make", "-n", "up", "RATING=1"]
        plan = subprocess.check_output(command, cwd=ROOT, text=True, timeout=30)
        self.assertIn("CONTENT_ACTIVITY_ENABLED=true CONTENT_CONTRIBUTION_ENABLED=true", plan)
        startup = next(line for line in plan.splitlines() if " up -d " in line)
        self.assertIn("-f docker-compose.rating.yml", startup)
        self.assertIn(" up -d --no-build --wait", startup)
        self.assertIn("RATING_URL=http://rating:8080", plan)

    def test_separate_local_overlay_waits_for_migrations_and_topics(self):
        self.assertNotIn("rating", self.config())
        services = self.config("docker-compose.rating.yml")
        rating = services["rating"]
        self.assertEqual(rating["depends_on"]["rating-migrate"]["condition"], "service_completed_successfully")
        self.assertEqual(rating["depends_on"]["kafka-topics"]["condition"], "service_completed_successfully")
        self.assertEqual(services["rating-migrate"]["depends_on"]["rating-postgres"]["condition"], "service_healthy")
        self.assertIn("@rating-postgres:5432/rating", rating["environment"]["DATABASE_URL"])
        self.assertEqual(rating["environment"]["RATING_EDITORIAL_ENABLED"], "true")
        self.assertNotIn("ports", rating)
        self.assertEqual(rating["environment"]["KAFKA_CONTENT_MATERIAL_TOPIC"], "content.material.v1")
        self.assertNotIn("ports", services["rating-postgres"])

    def test_internal_rating_reads_share_only_the_profile_token_with_users(self):
        services = self.config("docker-compose.rating.yml")
        rating = services["rating"]["environment"]
        users = services["users"]["environment"]
        self.assertTrue(rating["RATING_HTTP_TOKEN"])
        self.assertEqual(rating["RATING_USERS_URL"], "http://users:8080")
        self.assertTrue(rating["RATING_USERS_TOKEN"])
        self.assertEqual(rating["RATING_USERS_TOKEN"], users["RATING_USERS_TOKEN"])
        self.assertNotIn("RATING_HTTP_TOKEN", users)

    def test_gateway_receives_only_the_rating_http_token(self):
        env = self.config("docker-compose.rating.yml", RATING_URL="http://rating:8080")
        gateway = env["api-gateway"]["environment"]
        self.assertEqual(gateway["RATING_URL"], "http://rating:8080")
        self.assertEqual(gateway["RATING_HTTP_TOKEN"], env["rating"]["environment"]["RATING_HTTP_TOKEN"])
        self.assertNotIn("RATING_USERS_TOKEN", gateway)
        self.assertNotIn("RATING_PRIVACY_TOKEN", gateway)

    def test_privacy_stays_disabled_and_uses_a_separate_credential(self):
        services = self.config("docker-compose.rating.yml", RATING_PRIVACY_TOKEN="privacy-fixture-token")
        rating = services["rating"]["environment"]
        self.assertEqual(rating["RATING_PRIVACY_ENABLED"], "false")
        self.assertEqual(rating["RATING_PRIVACY_ERASURE_ENABLED"], "false")
        self.assertEqual(rating["RATING_PRIVACY_USERS_URL"], "http://users:8080")
        self.assertEqual(rating["RATING_PRIVACY_TOKEN"], "privacy-fixture-token")
        self.assertNotEqual(rating["RATING_PRIVACY_TOKEN"], rating["RATING_HTTP_TOKEN"])
        self.assertNotEqual(rating["RATING_PRIVACY_TOKEN"], rating["RATING_USERS_TOKEN"])
        self.assertNotIn("RATING_PRIVACY_TOKEN", services["users"]["environment"])

    def test_privacy_settings_can_be_enabled_independently_for_a_configured_users_service(self):
        services = self.config("docker-compose.rating.yml", RATING_PRIVACY_ENABLED="true",
                               RATING_PRIVACY_USERS_URL="https://users.example", RATING_PRIVACY_ERASURE_ENABLED="false")
        rating = services["rating"]["environment"]
        self.assertEqual(rating["RATING_PRIVACY_ENABLED"], "true")
        self.assertEqual(rating["RATING_PRIVACY_ERASURE_ENABLED"], "false")
        self.assertEqual(rating["RATING_PRIVACY_USERS_URL"], "https://users.example")
