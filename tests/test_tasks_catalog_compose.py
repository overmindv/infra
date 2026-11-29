import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ENTITIES_GATEWAY_TOKEN"
CATALOG_URL = "TASKS_ENTITIES_URL"
INTERNAL_CATALOG = "http://entities:8080"


class TasksCatalogComposeTest(unittest.TestCase):
    def test_env_wires_catalog_without_sharing_its_token_with_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            script = root / "scripts/prepare-env.sh"
            shutil.copyfile(ROOT / "scripts/prepare-env.sh", script)
            shutil.copyfile(ROOT / ".env.example", root / ".env.example")
            env_file = root / "stack.env"

            def prepare():
                subprocess.run(
                    ["sh", str(script), str(env_file)],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                return dict(
                    line.split("=", 1)
                    for line in env_file.read_text(encoding="utf-8").splitlines()
                    if line and not line.startswith("#") and "=" in line
                )

            values = prepare()
            token = values[TOKEN]
            self.assertTrue(
                re.fullmatch(r"[a-f0-9]{64}", token), "missing random catalog token"
            )
            self.assertTrue(
                token != values["CONTENT_GRPC_SERVICE_TOKEN"],
                "catalog reused the Content token",
            )
            self.assertEqual(values[CATALOG_URL], INTERNAL_CATALOG)
            self.assertTrue(
                prepare()[TOKEN] == token, "reinitialization changed the token"
            )

            env_file.write_text(
                "\n".join(
                    line
                    for line in env_file.read_text(encoding="utf-8").splitlines()
                    if not line.startswith(f"{CATALOG_URL}=")
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(prepare()[CATALOG_URL], INTERNAL_CATALOG)

            env = {
                key: value
                for key, value in os.environ.items()
                if key not in {TOKEN, CATALOG_URL}
            }
            rendered = subprocess.run(
                [
                    "docker",
                    "compose",
                    "--env-file",
                    str(env_file),
                    "--project-name",
                    "tasks-catalog-test",
                    "-f",
                    str(ROOT / "docker-compose.yml"),
                    "--profile",
                    "sandbox",
                    "config",
                    "--format",
                    "json",
                ],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            services = json.loads(rendered.stdout)["services"]
            self.assertEqual(
                services["tasks"]["environment"][CATALOG_URL], INTERNAL_CATALOG
            )
            for name, service in services.items():
                with self.subTest(service=name):
                    service_env = service.get("environment", {})
                    if name in {"api-gateway", "entities"}:
                        self.assertTrue(
                            service_env.get(TOKEN) == token,
                            "catalog peer did not get the token",
                        )
                    else:
                        self.assertFalse(
                            service_env.get(TOKEN),
                            "catalog token reached another service",
                        )


if __name__ == "__main__":
    unittest.main()
