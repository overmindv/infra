import contextlib
import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import production_compose as deploy
import production_wait_smoke as wait_fixture


MODERATION_TOKEN = "CONTENT_GRPC_MODERATION_TOKEN"
SNAPSHOT_TOKEN = "ENTITIES_SNAPSHOT_TOKEN"


def fixture_release(sql):
    ref = "fixture.invalid/{name}@sha256:" + "a" * 64
    return {
        "images": {name: ref.format(name=name) for name in (*deploy.APPS, "gojudge", "media-renderer")},
        "plan": {
            "version": 1,
            "platform": "linux/amd64",
            "upstream": {
                name: ref.format(name=name) for name in ("postgres", "kafka", "minio", "clamav")
            },
            "metadata": {"sandbox": {"migrations": [{
                "path": deploy.MIGRATION,
                "sha256": hashlib.sha256(sql).hexdigest(),
            }]}},
        },
    }


class ManifestImageTest(unittest.TestCase):
    def candidate(self):
        manifest = fixture_release(b"SELECT 1;")
        manifest["plan"]["registry"] = deploy.CANDIDATE_REGISTRY
        manifest["plan"]["upstream"].pop("clamav")
        manifest["images"]["clamav"] = f"{deploy.CANDIDATE_REGISTRY}/clamav@sha256:" + "b" * 64
        return manifest

    def test_published_clamav_selects_its_candidate_digest(self):
        manifest = self.candidate()
        images = deploy.image_env(manifest, "app")
        self.assertEqual(images["clamav"], manifest["images"]["clamav"])
        self.assertEqual(images["minio"], manifest["plan"]["upstream"]["minio"])
        self.assertEqual(deploy.image_env(manifest, "runner"), {"gojudge": manifest["images"]["gojudge"]})

    def test_upstream_clamav_remains_supported(self):
        manifest = fixture_release(b"SELECT 1;")
        self.assertEqual(deploy.image_env(manifest, "app")["clamav"], manifest["plan"]["upstream"]["clamav"])

    def test_clamav_cannot_have_two_sources(self):
        manifest = self.candidate()
        manifest["plan"]["upstream"]["clamav"] = "fixture.invalid/clamav@sha256:" + "a" * 64
        with self.assertRaisesRegex(ValueError, "single private candidate"):
            deploy.image_env(manifest, "app")

    def test_published_clamav_requires_the_expected_registry_role_and_digest(self):
        for registry, ref in [
            ("ghcr.io/overmindv", f"{deploy.CANDIDATE_REGISTRY}/clamav@sha256:" + "b" * 64),
            (deploy.CANDIDATE_REGISTRY, "example.invalid/clamav@sha256:" + "b" * 64),
            (deploy.CANDIDATE_REGISTRY, f"{deploy.CANDIDATE_REGISTRY}/kafka@sha256:" + "b" * 64),
            (deploy.CANDIDATE_REGISTRY, f"{deploy.CANDIDATE_REGISTRY}/clamav:latest"),
            (deploy.CANDIDATE_REGISTRY, f"{deploy.CANDIDATE_REGISTRY}/clamav@sha256:short"),
        ]:
            with self.subTest(registry=registry, ref=ref):
                manifest = self.candidate()
                manifest["plan"]["registry"] = registry
                manifest["images"]["clamav"] = ref
                with self.assertRaises(ValueError):
                    deploy.image_env(manifest, "app")


class ProductionWaitTest(unittest.TestCase):
    def setUp(self):
        self.model = {"services": {"application": {"healthcheck": {"test": ["CMD", "true"]}}}}

    def test_timeout_bounds(self):
        for value in ("1", "600", "1800"):
            self.assertEqual(deploy.startup_timeout(value), int(value))
        for value in ("0", "-1", "1801", "1.5", "forever", "2; echo unsafe"):
            with self.subTest(value=value), self.assertRaises(deploy.argparse.ArgumentTypeError):
                deploy.startup_timeout(value)

    def test_wait_is_opt_in(self):
        compose = ["docker", "compose", "-f", "fixture.json"]
        environment = {"PATH": "fixture"}
        with patch.object(deploy.subprocess, "run") as run:
            deploy.start_services(compose, environment)
        run.assert_called_once_with([*compose, "up", "-d", "--no-build"],
                                    check=True, cwd=deploy.ROOT, env=environment)
        self.assertEqual(compose, ["docker", "compose", "-f", "fixture.json"])

    def test_wait_has_a_client_deadline_and_never_interpolates_shell(self):
        compose = ["docker", "compose", "--env-file", "/private/env with spaces"]
        environment = {"PATH": "fixture"}
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "service": "application", "state": "running", "health": "healthy", "exit_code": 0}))
        with patch.object(deploy.subprocess, "run", return_value=result) as run, \
                patch.object(deploy.time, "monotonic", side_effect=[100, 102]):
            deploy.start_services(compose, environment, 600, self.model)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0],
                         [*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", "600"])
        self.assertEqual(run.call_args_list[0].kwargs,
                         {"check": True, "cwd": deploy.ROOT, "env": environment, "timeout": 660})
        self.assertEqual(run.call_args.args[0][len(compose):-1], ["ps", "--all", "--orphans=false", "--format"])
        self.assertEqual(run.call_args.args[0][:len(compose)], compose)
        self.assertNotIn("Command", run.call_args.args[0][-1])
        self.assertEqual(run.call_args.kwargs,
                         {"check": True, "cwd": deploy.ROOT, "env": environment, "timeout": 658,
                          "capture_output": True, "encoding": "utf-8"})

    def test_failed_migration_or_unhealthy_does_not_retry_or_remove_containers(self):
        failure = subprocess.CalledProcessError(1, ["docker", "compose"])
        with patch.object(deploy.subprocess, "run", side_effect=failure) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                deploy.start_services(["docker", "compose"], {}, 2, self.model)
        self.assertEqual(run.call_count, 1)

    def test_client_deadline_reports_failure_without_exposing_command(self):
        failure = subprocess.TimeoutExpired(["docker", "compose", "/private/path"], 62)
        with patch.object(deploy.subprocess, "run", side_effect=failure) as run:
            with self.assertRaisesRegex(ValueError, "startup deadline exceeded") as caught:
                deploy.start_services(["docker", "compose"], {}, 2, self.model)
        self.assertNotIn("/private/path", str(caught.exception))
        self.assertEqual(run.call_count, 1)

    def test_wait_requires_a_model_before_starting_anything(self):
        with patch.object(deploy.subprocess, "run") as run, self.assertRaisesRegex(ValueError, "validated Compose model"):
            deploy.start_services(["docker", "compose"], {}, 2)
        run.assert_not_called()

    def test_zero_exit_with_starting_health_is_rejected(self):
        result = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "service": "application", "state": "running", "health": "starting", "exit_code": 0}))
        with patch.object(deploy.subprocess, "run", return_value=result) as run, \
                self.assertRaisesRegex(ValueError, "not ready"):
            deploy.start_services(["docker", "compose"], {}, 2, self.model)
        self.assertEqual(run.call_count, 2)

    def test_status_query_cannot_extend_the_original_client_deadline(self):
        for elapsed in (62, 63):
            with self.subTest(elapsed=elapsed), patch.object(deploy.subprocess, "run") as run, \
                    patch.object(deploy.time, "monotonic", side_effect=[100, 100 + elapsed]), \
                    self.assertRaisesRegex(ValueError, "startup deadline exceeded"):
                deploy.start_services(["docker", "compose"], {}, 2, self.model)
            self.assertEqual(run.call_count, 1)

    def test_status_query_failure_and_timeout_do_not_expose_output_or_retry(self):
        failures = [subprocess.CalledProcessError(1, ["docker"], output="private-status", stderr="private-stderr"),
                    subprocess.TimeoutExpired(["docker", "/private/path"], 10)]
        for failure in failures:
            with self.subTest(error=type(failure).__name__), \
                    patch.object(deploy.subprocess, "run", side_effect=[None, failure]) as run, \
                    self.assertRaises(ValueError) as caught:
                deploy.start_services(["docker", "compose"], {}, 2, self.model)
            self.assertEqual(run.call_count, 2)
            self.assertNotIn("private", str(caught.exception))

    def run_main(self, arguments):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "release.json"
            manifest.write_text(json.dumps(fixture_release(b"SELECT 1;")), encoding="utf-8")
            with patch.object(sys, "argv", ["production_compose.py", *arguments, "--manifest", str(manifest)]):
                deploy.main()

    def test_cli_wait_checks_the_model_and_host_before_start(self):
        model, environment = {"fixture": "model"}, {"PATH": "fixture"}
        output = io.StringIO()
        with patch.object(deploy, "compose_env", return_value=environment), \
                patch.object(deploy, "check_compose", return_value=model), \
                patch.object(deploy, "check_model") as check, \
                patch.object(deploy, "check_host") as host, \
                patch.object(deploy, "start_services") as start, contextlib.redirect_stdout(output):
            self.run_main(["runner", "up", "--wait-timeout", "30"])
        check.assert_called_once()
        self.assertIs(check.call_args.args[0], model)
        host.assert_called_once_with("runner", environment)
        self.assertEqual(start.call_args.args[2], 30)
        self.assertIs(start.call_args.args[3], model)
        self.assertIn("production services ready", output.getvalue())

    def test_wait_cannot_bypass_private_env_checks(self):
        with patch.object(deploy, "check_private_env", side_effect=ValueError("fixture ownership refusal")) as check, \
                patch.object(deploy, "start_services") as start, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                self.run_main(["app", "up", "--wait-timeout", "30", "--env-file", "app.env",
                               "--sandbox-migration", "migration.sql", "--runner-tls-dir", "tls"])
        self.assertEqual(caught.exception.code, 1)
        check.assert_called_once()
        start.assert_not_called()

    def test_failed_wait_never_prints_ready(self):
        output = io.StringIO()
        with patch.object(deploy, "check_compose"), patch.object(deploy, "check_model"), \
                patch.object(deploy, "check_host"), \
                patch.object(deploy, "start_services", side_effect=subprocess.CalledProcessError(1, ["docker"])), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                self.run_main(["runner", "up", "--wait-timeout", "30"])
        self.assertEqual(caught.exception.code, 1)
        self.assertNotIn("services ready", output.getvalue())

    def test_check_rejects_wait_before_opening_manifest(self):
        with patch.object(deploy, "check_compose") as compose, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                self.run_main(["runner", "check", "--wait-timeout", "30"])
        self.assertEqual(caught.exception.code, 2)
        compose.assert_not_called()


class StartedServicesTest(unittest.TestCase):
    def setUp(self):
        self.model = {"services": {
            "migration": {},
            "application": {"depends_on": {"migration": {"condition": "service_completed_successfully"}},
                            "healthcheck": {"test": ["CMD", "true"]}},
        }}
        self.records = [
            {"service": "migration", "state": "exited", "health": "", "exit_code": 0},
            {"service": "application", "state": "running", "health": "healthy", "exit_code": 0},
        ]

    def check(self, records=None):
        data = self.records if records is None else records
        deploy.check_started_services(self.model, "\n".join(json.dumps(record) for record in data))

    def test_successful_jobs_and_healthy_services_are_ready(self):
        self.check()

    def test_missing_extra_or_duplicate_containers_are_rejected(self):
        for records in ([], self.records[:1], self.records[1:], self.records * 2,
                        [*self.records, {"service": "other"}]):
            with self.subTest(records=records), self.assertRaises(ValueError):
                self.check(records)

    def test_startup_jobs_must_be_exited_with_integer_zero(self):
        for field, value in (("state", "running"), ("state", "created"), ("state", "dead"),
                             ("exit_code", 1), ("exit_code", None), ("exit_code", "0"), ("exit_code", False)):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "job has not completed"):
                records = copy.deepcopy(self.records)
                records[0][field] = value
                self.check(records)

    def test_runtime_state_and_health_cannot_be_missing_or_unready(self):
        for field, value in (("state", "exited"), ("state", "restarting"), ("state", None),
                             ("health", "starting"), ("health", "unhealthy"), ("health", ""), ("health", None)):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "not ready"):
                records = copy.deepcopy(self.records)
                records[1][field] = value
                self.check(records)

    def test_running_without_healthcheck_is_ready_but_inherited_unhealthy_is_not(self):
        del self.model["services"]["application"]["healthcheck"]
        self.records[1]["health"] = ""
        self.check()
        self.records[1]["health"] = "unhealthy"
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.check()

    def test_disabled_healthcheck_does_not_require_health(self):
        for healthcheck in ({"disable": True}, {"test": ["NONE"]}):
            with self.subTest(healthcheck=healthcheck):
                self.model["services"]["application"]["healthcheck"] = healthcheck
                self.records[1]["health"] = ""
                self.check()

    def test_all_requested_replicas_must_be_ready(self):
        for count in ({"scale": 2}, {"deploy": {"replicas": 2}}):
            with self.subTest(count=count):
                model = copy.deepcopy(self.model)
                model["services"]["application"].update(count)
                with self.assertRaises(ValueError):
                    deploy.check_started_services(model, "\n".join(map(json.dumps, self.records)))
                deploy.check_started_services(model, "\n".join(map(json.dumps, [*self.records, self.records[1]])))

    def test_invalid_status_data_is_rejected_without_printing_it(self):
        for output in ("private-invalid-json", "null", "[]", '{"service":[]}', '{"service": "private-unexpected"}'):
            with self.subTest(output=output), self.assertRaises(ValueError) as caught:
                deploy.check_started_services(self.model, output)
            self.assertNotIn("private", str(caught.exception))


class WaitFixtureDiagnosticsTest(unittest.TestCase):
    def fixture(self):
        case = wait_fixture.ProductionWaitSmoke(
            "test_migration_finishes_before_ready_and_repeat_keeps_the_running_container")
        case.environment = {}
        case.model = {"services": {"application": {}}}
        return case

    def test_diagnostics_are_bounded_and_exclude_environment(self):
        case = self.fixture()
        container = {
            "Config": {"Labels": {"com.docker.compose.service": "application"},
                       "Env": ["DO_NOT_LOG=unrelated-env-field"]},
            "State": {"Status": "running", "ExitCode": 0, "Error": "e" * 400,
                      "Health": {"Status": "starting", "Log": [{"ExitCode": -1, "Output": "x" * 1024}] * 8}},
        }
        output = io.StringIO()
        with patch.object(case, "containers", return_value=[container]), contextlib.redirect_stderr(output):
            case.report_status()
        records = json.loads(output.getvalue())["fixture_status"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["health"], "starting")
        self.assertEqual(len(records[0]["error"]), 160)
        self.assertEqual(len(records[0]["health_log"]), 3)
        self.assertTrue(all(len(item["output"]) == 256 for item in records[0]["health_log"]))
        self.assertNotIn("unrelated-env-field", output.getvalue())

    def test_unavailable_diagnostics_preserve_the_original_start_error(self):
        case = self.fixture()
        failure = subprocess.CalledProcessError(1, ["docker", "compose"])
        output = io.StringIO()
        with patch.object(deploy, "start_services", side_effect=failure) as start, \
                patch.object(case, "containers", side_effect=subprocess.TimeoutExpired(["docker"], 30)), \
                contextlib.redirect_stderr(output):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                case.start_ready(["docker", "compose"])
        self.assertIs(caught.exception, failure)
        start.assert_called_once_with(["docker", "compose"], {}, 15, case.model)
        self.assertEqual(json.loads(output.getvalue()), {"fixture_status": "unavailable"})


class MaterialActivityComposeTest(unittest.TestCase):
    def test_cards_require_the_publisher_and_the_public_subscription(self):
        content = {
            "CONTENT_ACTIVITY_ENABLED": "true",
            "KAFKA_ENABLED": "true",
            "KAFKA_CONTENT_MATERIAL_TOPIC": "content.material.v1",
            "KAFKA_CONTENT_LEARNING_TOPIC": "content.learning.v1",
            "KAFKA_CONTENT_CONTRIBUTION_TOPIC": "content.contribution.v1",
            "KAFKA_TOPIC": "content.content-item-events",
        }
        feed = {"KAFKA_CONTENT_MATERIAL_TOPIC": "content.material.v1", "FEED_MATERIAL_CARDS_ENABLED": "true"}
        services = {"content": {"environment": content}, "feed": {"environment": feed}}
        deploy.check_material_activity(services)
        content["CONTENT_ACTIVITY_ENABLED"] = "false"
        with self.assertRaisesRegex(ValueError, "cards require"):
            deploy.check_material_activity(services)
        feed["FEED_MATERIAL_CARDS_ENABLED"] = "false"
        deploy.check_material_activity(services)
        for private in ["content.learning.v1", "content.contribution.v1", "content.content-item-events"]:
            with self.subTest(topic=private), self.assertRaisesRegex(ValueError, "public Content material"):
                feed["KAFKA_CONTENT_MATERIAL_TOPIC"] = private
                content["KAFKA_CONTENT_MATERIAL_TOPIC"] = private
                deploy.check_material_activity(services)

    def test_editorial_activity_requires_a_separate_provisioned_topic(self):
        key = "KAFKA_CONTENT_CONTRIBUTION_TOPIC"
        content = {
            "CONTENT_ACTIVITY_ENABLED": "true",
            "CONTENT_CONTRIBUTION_ENABLED": "true",
            "KAFKA_ENABLED": "true",
            "KAFKA_CONTENT_MATERIAL_TOPIC": "content.material.v1",
            "KAFKA_CONTENT_LEARNING_TOPIC": "content.learning.v1",
            key: "content.contribution.v1",
        }
        feed = {"KAFKA_TASK_ACTIVITY_TOPIC": "task.activity.v1"}
        plan = {key: content[key]}
        services = {"content": {"environment": content}, "feed": {"environment": feed}, "kafka-topics": {"environment": plan}}
        deploy.check_material_activity(services)
        content["CONTENT_ACTIVITY_ENABLED"] = "false"
        with self.assertRaisesRegex(ValueError, "requires Content material publishing"):
            deploy.check_material_activity(services)
        content["CONTENT_ACTIVITY_ENABLED"] = "true"
        plan[key] = "not-provisioned"
        with self.assertRaisesRegex(ValueError, "separate topic in the Kafka plan"):
            deploy.check_material_activity(services)
        for shared in ("content_material.v1", "task.activity.v1", "content.learning.v1"):
            with self.subTest(topic=shared), self.assertRaisesRegex(ValueError, "separate topic in the Kafka plan"):
                content[key] = plan[key] = shared
                deploy.check_material_activity(services)


class ProductionComposeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        cls.runner_tls = root / "worker-tls"
        cls.runner_tls.mkdir()
        for name in deploy.RUNNER_TLS_FILES.values():
            (cls.runner_tls / name).write_bytes(b"unused-fixture\n")
        cls.content_tls = root / "content-tls"
        cls.content_tls.mkdir()
        for name in deploy.CONTENT_TLS_FILES:
            (cls.content_tls / name).write_bytes(b"unused-fixture\n")
        cls.catalog_tls = root / "catalog-kafka-tls"
        cls.catalog_tls.mkdir()
        for name in deploy.CATALOG_KAFKA_FILES:
            (cls.catalog_tls / name).write_bytes(b"unused-fixture\n")
        cls.sandbox_kafka_dir = root / "sandbox-kafka"
        cls.sandbox_kafka_dir.mkdir()
        (cls.sandbox_kafka_dir / "username").write_bytes(b"sandbox\n")
        cls.sandbox_kafka_password = f"{851:064x}"
        (cls.sandbox_kafka_dir / "password").write_bytes(cls.sandbox_kafka_password.encode("ascii") + b"\n")
        cls.migration = root / "001_init_runs.sql"
        sql = b"SELECT 1;\n"
        cls.migration.write_bytes(sql)
        cls.release = fixture_release(sql)
        fixture = root / "app.env"
        cls.app_env = fixture
        passwords = [
            f"{name.upper().replace('-', '_')}_POSTGRES_{role}={index * 3 + offset + 1:032x}"
            for index, name in enumerate(deploy.DATABASES)
            for offset, role in enumerate(("PASSWORD", "ADMIN_PASSWORD", "MIGRATOR_PASSWORD"))
        ]
        fixture.write_text("\n".join([
            *passwords,
            *(f"{name}={index + 100:064x}" for index, name in enumerate(deploy.SERVICE_TOKENS)),
            *(f"{name}={index + 800:064x}" for index, name in enumerate(deploy.CATALOG_KAFKA_CREDENTIALS)),
            f"{deploy.FEED_KAFKA_CREDENTIAL}={850:064x}",
            f"{deploy.CONTENT_KAFKA_CREDENTIAL}={852:064x}",
            f"{deploy.TASKS_KAFKA_CREDENTIAL}={853:064x}",
            f"{deploy.RECOMMENDATIONS_KAFKA_CREDENTIAL}={854:064x}",
            "BOOTSTRAP_SUPERUSER_EMAIL=operator@example.org",
            "BOOTSTRAP_SUPERUSER_PASSWORD=unused-fixture",
            "MEDIA_INTERNAL_TOKEN=",
            "MEDIA_ENABLE_UPLOAD_CLEANUP=true",
            "MEDIA_MAX_MULTIPART_SESSIONS=6",
            "MINIO_ROOT_USER=fixture-root",
            f"MINIO_ROOT_PASSWORD={101:040x}",
            "MEDIA_S3_ACCESS_KEY=ovm-media-00000001",
            f"MEDIA_S3_SECRET_KEY={102:040x}",
            f"CONTENT_GRPC_SERVICE_TOKEN={700:064x}",
            f"MEDIA_CONTENT_TOKEN={701:064x}",
            f"MEDIA_ENTITIES_TOKEN={709:064x}",
            "MEDIA_S3_PUBLIC_ENDPOINT=https://s3.fixture.example.org",
            "MEDIA_PUBLIC_BASE_URL=https://s3.fixture.example.org/media",
            "CORS_ORIGINS=https://app.fixture.example.org",
            "SANDBOX_WORKER_ID=fixture-worker",
            "SANDBOX_GOJUDGE_BASE_URL=https://runner.fixture.invalid:8443",
            "SANDBOX_GOJUDGE_COMPILER_URL=https://runner.fixture.invalid:8444",
            "SANDBOX_TESTS_ACCESS_KEY_ID=ovm-tests-00000001",
            f"SANDBOX_TESTS_SECRET_ACCESS_KEY={103:040x}",
            "TASKS_SUITE_S3_ACCESS_KEY_ID=ovm-suites-00000001",
            f"TASKS_SUITE_S3_SECRET_ACCESS_KEY={105:040x}",
            "SANDBOX_ARTIFACTS_ACCESS_KEY_ID=ovm-art-00000001",
            f"SANDBOX_ARTIFACTS_SECRET_ACCESS_KEY={104:040x}",
        ]) + "\n", encoding="utf-8")
        cls.images = {}
        cls.model = {}
        for target in ("app", "runner"):
            cls.images[target] = deploy.image_env(cls.release, target)
            env = deploy.compose_env(cls.images[target], cls.migration, cls.runner_tls) if target == "app" else (
                deploy.compose_env(cls.images[target])
            )
            cls.model[target] = deploy.check_compose(deploy.compose_args(target, fixture), env)
        cls.logo_token = f"{710:064x}"
        env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls)
        env["MEDIA_ENTITIES_PRODUCTION_TOKEN"] = cls.logo_token
        cls.logo_model = deploy.check_compose(deploy.compose_args("app", fixture), env)
        env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, cls.content_tls)
        cls.tls_model = deploy.check_compose(deploy.compose_args("app", fixture, cls.content_tls), env)
        cls.snapshot_token = f"{703:064x}"
        env[SNAPSHOT_TOKEN] = cls.snapshot_token
        cls.snapshot_model = deploy.check_compose(deploy.compose_args("app", fixture, cls.content_tls), env)
        env.pop(SNAPSHOT_TOKEN)
        env["RECOMMENDATIONS_RESOURCE_PROJECTION_ENABLED"] = "true"
        env["CONTENT_GRPC_CATALOG_TOKEN"] = f"{704:064x}"
        cls.resource_model = deploy.check_compose(deploy.compose_args("app", fixture, cls.content_tls), env)
        env.pop("RECOMMENDATIONS_RESOURCE_PROJECTION_ENABLED")
        env.pop("CONTENT_GRPC_CATALOG_TOKEN")
        env.update({MODERATION_TOKEN: f"{902:064x}", "CONTENT_ACTIVITY_ENABLED": "true"})
        cls.moderation_model = deploy.check_compose(deploy.compose_args("app", fixture, cls.content_tls), env)
        cls.moderation_without_tls = deploy.check_compose(deploy.compose_args("app", fixture), env)
        env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, catalog_kafka_tls=cls.catalog_tls)
        cls.catalog_model = deploy.check_compose(
            deploy.compose_args("app", fixture, catalog_kafka_tls=cls.catalog_tls), env
        )
        cls.feed_kafka = {}
        for mode in ("tls", "rollback"):
            cls.feed_kafka[mode] = deploy.check_compose(
                deploy.compose_args("app", fixture, catalog_kafka_tls=cls.catalog_tls, feed_kafka=mode), env
            )
        cls.sandbox_kafka = {}
        for feed in (None, "tls"):
            env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, catalog_kafka_tls=cls.catalog_tls,
                                     sandbox_kafka_dir=cls.sandbox_kafka_dir)
            cls.sandbox_kafka[feed] = deploy.check_compose(
                deploy.compose_args("app", fixture, catalog_kafka_tls=cls.catalog_tls, feed_kafka=feed,
                                    sandbox_kafka_dir=cls.sandbox_kafka_dir), env
            )
        env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, catalog_kafka_tls=cls.catalog_tls)
        cls.sandbox_rollback = deploy.check_compose(
            deploy.compose_args("app", fixture, catalog_kafka_tls=cls.catalog_tls, feed_kafka="tls",
                                sandbox_kafka_rollback=True), env
        )
        cls.content_kafka = {}
        for mode in ("tls", "rollback"):
            cls.content_kafka[mode] = deploy.check_compose(
                deploy.compose_args("app", fixture, content_tls=cls.content_tls, catalog_kafka_tls=cls.catalog_tls,
                                    feed_kafka="tls", content_kafka=mode),
                deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, content_tls=cls.content_tls,
                                   catalog_kafka_tls=cls.catalog_tls),
            )
        cls.tasks_kafka_options = {
            "content_tls": cls.content_tls, "catalog_kafka_tls": cls.catalog_tls,
            "feed_kafka": "tls", "sandbox_kafka_dir": cls.sandbox_kafka_dir, "content_kafka": "tls",
        }
        env = deploy.compose_env(cls.images["app"], cls.migration, cls.runner_tls, cls.content_tls,
                                 cls.catalog_tls, cls.sandbox_kafka_dir)
        cls.tasks_kafka = {
            mode: deploy.check_compose(
                deploy.compose_args("app", fixture, tasks_kafka=mode, **cls.tasks_kafka_options), env,
            )
            for mode in (None, "tls", "rollback")
        }
        cls.recommendations_kafka = {
            mode: deploy.check_compose(
                deploy.compose_args("app", fixture, tasks_kafka="tls", recommendations_kafka=mode,
                                    **cls.tasks_kafka_options), env,
            )
            for mode in ("tls", "rollback")
        }
        cls.final_kafka_options = {
            **cls.tasks_kafka_options, "tasks_kafka": "tls", "recommendations_kafka": "tls",
            "kafka_finalized": True,
        }
        cls.final_kafka = deploy.check_compose(deploy.compose_args("app", fixture, **cls.final_kafka_options), env)

    def check_app(self, model):
        deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls)

    def test_private_postgres_is_shared_by_databases_and_psql_jobs(self):
        manifest = copy.deepcopy(self.release)
        plan = manifest["plan"]
        plan["registry"] = deploy.CANDIDATE_REGISTRY
        ref = f"{deploy.CANDIDATE_REGISTRY}/postgres@sha256:" + "b" * 64
        manifest["images"]["postgres"] = ref
        with self.assertRaisesRegex(ValueError, "single private candidate"):
            deploy.image_env(manifest, "app")
        old = plan["upstream"].pop("postgres")
        images = deploy.image_env(manifest, "app")
        env = deploy.compose_env(images, self.migration, self.runner_tls)
        model = deploy.check_compose(deploy.compose_args("app", self.app_env), env)
        names = {f"{name}-{role}" for name in deploy.DATABASES for role in ("postgres", "grants")}
        names.update({"sandbox-migrate", "users-no-demo"})
        for name in names:
            with self.subTest(service=name):
                self.assertEqual(model["services"][name]["image"], ref)
                self.assertEqual(self.model["app"]["services"][name]["image"], old)
        plan["registry"] = "ghcr.io/overmindv"
        with self.assertRaisesRegex(ValueError, "single private candidate"):
            deploy.image_env(manifest, "app")

    def test_private_kafka_is_shared_by_the_broker_and_topics_job(self):
        manifest = copy.deepcopy(self.release)
        plan = manifest["plan"]
        plan["registry"] = deploy.CANDIDATE_REGISTRY
        ref = f"{deploy.CANDIDATE_REGISTRY}/kafka@sha256:" + "c" * 64
        manifest["images"]["kafka"] = ref
        with self.assertRaisesRegex(ValueError, "single private candidate"):
            deploy.image_env(manifest, "app")
        old = plan["upstream"].pop("kafka")
        images = deploy.image_env(manifest, "app")
        self.assertEqual(images["postgres"], plan["upstream"]["postgres"])
        env = deploy.compose_env(images, self.migration, self.runner_tls)
        model = deploy.check_compose(deploy.compose_args("app", self.app_env), env)
        for name in ("kafka", "kafka-topics"):
            self.assertEqual(model["services"][name]["image"], ref)
            self.assertEqual(self.model["app"]["services"][name]["image"], old)
        manifest["images"]["kafka"] = ref.replace("/rc/", "/")
        with self.assertRaisesRegex(ValueError, "single private candidate"):
            deploy.image_env(manifest, "app")

    def test_private_clamav_reaches_the_runtime_without_changing_other_images(self):
        manifest = copy.deepcopy(self.release)
        manifest["plan"]["registry"] = deploy.CANDIDATE_REGISTRY
        manifest["plan"]["upstream"].pop("clamav")
        ref = f"{deploy.CANDIDATE_REGISTRY}/clamav@sha256:" + "d" * 64
        manifest["images"]["clamav"] = ref
        images = deploy.image_env(manifest, "app")
        env = deploy.compose_env(images, self.migration, self.runner_tls)
        model = deploy.check_compose(deploy.compose_args("app", self.app_env), env)
        for name, service in model["services"].items():
            expected = ref if name == "clamav" else self.model["app"]["services"][name]["image"]
            with self.subTest(service=name):
                self.assertEqual(service["image"], expected)

    def test_app_and_runner_are_separate(self):
        deploy.check_migration(self.release, self.migration)
        deploy.check_runner_tls_files(self.runner_tls)
        self.check_app(self.model["app"])
        deploy.check_model(self.model["runner"], "runner", self.images["runner"])
        self.assertNotEqual(self.model["app"]["networks"], self.model["runner"]["networks"])
        self.assertEqual(self.model["runner"]["services"].keys(), deploy.RUNNER_IMAGES.keys())
        self.assertTrue(self.model["runner"]["services"].keys().isdisjoint(self.model["app"]["services"]))

    def test_app_and_migrations_can_pull_release_images(self):
        services = self.model["app"]["services"]
        for app in deploy.DATABASES:
            if app == "sandbox":
                continue
            for name in (app, f"{app}-migrate"):
                with self.subTest(service=name):
                    self.assertIn(services[name].get("pull_policy", "missing"), {"missing", "always"})
                    self.assertEqual(services[name]["image"], self.images["app"][app])

    def test_catalog_bootstrap_is_local_only(self):
        service = "catalog-bootstrap"
        volume = "catalog-bootstrap-state"
        local = deploy.check_compose([
            "docker", "compose", "--project-directory", str(deploy.ROOT),
            "--env-file", str(deploy.ROOT / ".env.example"), "-f", "docker-compose.yml",
        ], deploy.compose_env({}))
        self.assertIn(service, local["services"])
        self.assertIn(volume, local["volumes"])
        self.assertNotIn(service, self.model["app"]["services"])
        self.assertNotIn(volume, self.model["app"]["volumes"])

    def test_gateway_optional_services_do_not_gate_startup(self):
        gateway = self.model["app"]["services"]["api-gateway"]
        dependencies = gateway["depends_on"]
        for name in ("users", "tasks", "entities"):
            self.assertEqual(dependencies[name]["condition"], "service_healthy")
        for name in ("task-hunter", "feed"):
            self.assertNotIn(name, dependencies)

    def test_learner_goals_use_the_internal_topic_catalog(self):
        services = self.model["app"]["services"]
        recommendations = services["recommendations"]
        entities = services["entities"]
        self.assertEqual(recommendations["environment"]["ENTITIES_URL"], "http://entities:8080")
        self.assertTrue(recommendations["networks"].keys() & entities["networks"].keys())
        self.assertFalse(recommendations.get("ports"))
        self.assertFalse(entities.get("ports"))

    def test_catalog_kafka_tls_is_opt_in_and_confines_credentials(self):
        deploy.check_catalog_kafka_files(self.catalog_tls)
        self.assertNotIn("KAFKA_TLS_ENABLED", self.model["app"]["services"]["entities"]["environment"])
        deploy.check_model(self.catalog_model, "app", self.images["app"], self.migration, self.runner_tls,
                           catalog_kafka_tls=self.catalog_tls)
        for peer in ("tasks", "feed", "sandbox", "recommendations"):
            self.assertEqual(self.catalog_model["services"][peer], self.model["app"]["services"][peer])

    def test_catalog_kafka_tls_rejects_insecure_or_misrouted_configuration(self):
        for service, key, value in (
            ("entities", "KAFKA_TLS_ENABLED", "false"),
            ("entities", "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
            ("kafka", "KAFKA_SUPER_USERS", "User:ANONYMOUS"),
            ("feed", "KAFKA_CATALOG_ACTIVITY_TOPIC", "other"),
            ("sandbox", "OVM_KAFKA_CATALOG_BROKER_PASSWORD", "unexpected"),
            ("kafka", "OVM_KAFKA_CATALOG_ADMIN_PASSWORD", 'unsafe"'),
        ):
            with self.subTest(service=service, key=key), self.assertRaisesRegex(ValueError, "Kafka|Entities"):
                model = copy.deepcopy(self.catalog_model)
                model["services"][service]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   catalog_kafka_tls=self.catalog_tls)

    def test_feed_kafka_tls_and_rollback_keep_the_other_clients(self):
        for mode, model in self.feed_kafka.items():
            with self.subTest(mode=mode):
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   catalog_kafka_tls=self.catalog_tls, feed_kafka=mode)
                for peer in ("tasks", "content", "sandbox", "recommendations", "entities"):
                    self.assertEqual(model["services"][peer], self.catalog_model["services"][peer])
                self.assertEqual(model["services"]["feed"]["environment"]["FEED_CONSUMER_GROUP"],
                                 self.catalog_model["services"]["feed"]["environment"]["FEED_CONSUMER_GROUP"])
        self.assertEqual(self.feed_kafka["rollback"]["services"]["feed"], self.catalog_model["services"]["feed"])
        with self.assertRaisesRegex(ValueError, "requires the catalog Kafka TLS"):
            deploy.check_model(self.feed_kafka["tls"], "app", self.images["app"], self.migration,
                               self.runner_tls, feed_kafka="tls")

    def test_feed_kafka_tls_rejects_a_changed_group_or_exposed_password(self):
        for service, key, value in (
            ("feed", "FEED_CONSUMER_GROUP", "feed-new"),
            ("feed", "KAFKA_TASK_ACTIVITY_TOPIC", "other"),
            ("feed", "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
            ("feed", "KAFKA_CONTENT_MATERIAL_TOPIC", "wrong.material.v1"),
            ("kafka-topics", "OVM_KAFKA_FEED_TLS", "rollback"),
            ("sandbox", deploy.FEED_KAFKA_CREDENTIAL, "unexpected"),
        ):
            with self.subTest(service=service, key=key), self.assertRaisesRegex(ValueError, "Kafka|Feed"):
                model = copy.deepcopy(self.feed_kafka["tls"])
                model["services"][service]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   catalog_kafka_tls=self.catalog_tls, feed_kafka="tls")

    def test_sandbox_scram_and_rollback_are_independent_of_feed(self):
        deploy.check_sandbox_kafka_files(self.sandbox_kafka_dir)
        for feed, model in self.sandbox_kafka.items():
            with self.subTest(feed=feed):
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   catalog_kafka_tls=self.catalog_tls, feed_kafka=feed,
                                   sandbox_kafka_dir=self.sandbox_kafka_dir)
                expected = self.feed_kafka["tls"] if feed else self.catalog_model
                for peer in ("feed", "tasks", "entities"):
                    self.assertEqual(model["services"][peer], expected["services"][peer])
        deploy.check_model(self.sandbox_rollback, "app", self.images["app"], self.migration, self.runner_tls,
                           catalog_kafka_tls=self.catalog_tls, feed_kafka="tls", sandbox_kafka_rollback=True)
        self.assertEqual(self.sandbox_rollback["services"]["sandbox"], self.feed_kafka["tls"]["services"]["sandbox"])

    def test_sandbox_scram_rejects_invalid_roles_and_credential_scope(self):
        for service, key, value in (
            ("sandbox", "SANDBOX_KAFKA_GROUP_ID", "new-group"),
            ("sandbox", "SANDBOX_KAFKA_SASL_MECHANISM", "PLAIN"),
            ("sandbox", "SANDBOX_KAFKA_TOPIC_RESULTS", "other"),
            ("kafka", "KAFKA_LISTENER_NAME_SECURE_SASL_ENABLED_MECHANISMS", "PLAIN"),
            ("kafka-topics", "OVM_KAFKA_SANDBOX_TLS", "rollback"),
            ("tasks", "EXTERNAL_PASSWORD", self.sandbox_kafka_password),
            ("tasks", "EXTERNAL_URL", f"https://user:{self.sandbox_kafka_password}@example.invalid"),
        ):
            with self.subTest(service=service, key=key), self.assertRaisesRegex(ValueError, "Sandbox Kafka"):
                model = copy.deepcopy(self.sandbox_kafka["tls"])
                model["services"][service]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   catalog_kafka_tls=self.catalog_tls, feed_kafka="tls",
                                   sandbox_kafka_dir=self.sandbox_kafka_dir)

    def test_content_kafka_does_not_change_other_clients(self):
        for mode, model in self.content_kafka.items():
            with self.subTest(mode=mode):
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   self.content_tls, self.catalog_tls, feed_kafka="tls", content_kafka=mode)
                for peer in ("feed", "recommendations", "entities", "tasks", "sandbox", "content-migrate"):
                    self.assertEqual(model["services"][peer], self.feed_kafka["tls"]["services"][peer])
        before = self.content_kafka["rollback"]["services"]["content"]
        self.assertEqual(before["environment"]["KAFKA_BOOTSTRAP_SERVERS"], "kafka:9092")
        self.assertNotIn("KAFKA_SASL_PASSWORD", before["environment"])
        self.assertEqual(len(self.content_kafka["tls"]["services"]["content"]["volumes"]), len(before["volumes"]) + 1)

    def test_content_kafka_rejects_wrong_topics_and_shared_secret(self):
        for peer, key, value in (
            ("content", "KAFKA_TOPIC", "another.content.topic"),
            ("content", "KAFKA_TLS_SERVER_NAME", "other-broker"),
            ("content", "KAFKA_TLS_ENABLED", "false"),
            ("content-migrate", deploy.CONTENT_KAFKA_CREDENTIAL, f"{852:064x}"),
            ("sandbox", "UNEXPECTED_URL", f"https://user:{852:064x}@example.invalid"),
            ("kafka-topics", "OVM_KAFKA_CONTENT_TLS", "rollback"),
        ):
            with self.subTest(peer=peer, key=key), self.assertRaisesRegex(ValueError, "Kafka"):
                model = copy.deepcopy(self.content_kafka["tls"])
                model["services"][peer]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   self.content_tls, self.catalog_tls, feed_kafka="tls", content_kafka="tls")

    def test_tasks_kafka_changes_only_tasks_and_provisioning(self):
        baseline = self.tasks_kafka[None]["services"]
        for mode in ("tls", "rollback"):
            with self.subTest(mode=mode):
                model = self.tasks_kafka[mode]
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   tasks_kafka=mode, **self.tasks_kafka_options)
                for name in baseline.keys() - {"tasks", "kafka", "kafka-topics"}:
                    self.assertEqual(model["services"][name], baseline[name])
        secure = self.tasks_kafka["tls"]["services"]["tasks"]["environment"]
        old = baseline["tasks"]["environment"]
        for key in ("KAFKA_REQUESTS_TOPIC", "KAFKA_RESULTS_TOPIC", "KAFKA_RESULTS_CONSUMER_GROUP", "ENV"):
            self.assertEqual(secure[key], old[key])
        self.assertEqual(self.tasks_kafka["rollback"]["services"]["tasks"], baseline["tasks"])
        self.assertNotIn(deploy.TASKS_KAFKA_CREDENTIAL,
                         self.tasks_kafka["rollback"]["services"]["kafka"]["environment"])

    def test_tasks_kafka_rejects_drift_and_credential_leaks(self):
        for peer, key, value in (
            ("tasks", "ENV", "local"),
            ("tasks", "KAFKA_TLS_SERVER_NAME", "different-broker"),
            ("tasks", "KAFKA_REQUESTS_TOPIC", "changed.requests"),
            ("tasks", "KAFKA_RESULTS_TOPIC", "changed.results"),
            ("tasks", "KAFKA_RESULTS_CONSUMER_GROUP", "unrelated-group"),
            ("kafka-topics", "KAFKA_TASK_ACTIVITY_TOPIC", "changed.activity"),
            ("kafka-topics", "OVM_KAFKA_TASKS_TLS", "rollback"),
            ("tasks-migrate", "KAFKA_SASL_PASSWORD", f"{853:064x}"),
            ("sandbox", "UNEXPECTED_URL", f"https://user:{853:064x}@example.invalid"),
        ):
            with self.subTest(peer=peer, key=key), self.assertRaisesRegex(ValueError, "Kafka"):
                model = copy.deepcopy(self.tasks_kafka["tls"])
                model["services"][peer]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   tasks_kafka="tls", **self.tasks_kafka_options)

    def test_recommendations_kafka_preserves_existing_clients_and_flags(self):
        baseline = self.tasks_kafka["tls"]["services"]
        for mode, model in self.recommendations_kafka.items():
            with self.subTest(mode=mode):
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   tasks_kafka="tls", recommendations_kafka=mode, **self.tasks_kafka_options)
                for name in baseline.keys() - {"recommendations", "kafka", "kafka-topics"}:
                    self.assertEqual(model["services"][name], baseline[name])
        old = baseline["recommendations"]["environment"]
        secure = self.recommendations_kafka["tls"]["services"]["recommendations"]["environment"]
        for key in ("KAFKA_CONTENT_MATERIAL_TOPIC", "KAFKA_CONTENT_LEARNING_TOPIC",
                    "RECOMMENDATIONS_RESOURCE_PROJECTION_ENABLED", "RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED"):
            self.assertEqual(secure[key], old[key])
        rollback = self.recommendations_kafka["rollback"]["services"]
        self.assertEqual(rollback["recommendations"], baseline["recommendations"])
        self.assertNotIn(deploy.RECOMMENDATIONS_KAFKA_CREDENTIAL, rollback["kafka"]["environment"])

    def test_recommendations_kafka_rejects_transport_topic_and_secret_drift(self):
        for peer, key, value in (
            ("recommendations", "KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
            ("recommendations", "KAFKA_TLS_SERVER_NAME", "other-broker"),
            ("recommendations", "KAFKA_CONTENT_MATERIAL_TOPIC", "other.material"),
            ("recommendations", "KAFKA_CONTENT_LEARNING_TOPIC", "other.learning"),
            ("kafka-topics", "OVM_KAFKA_RECOMMENDATIONS_TLS", "rollback"),
            ("recommendations-migrate", "KAFKA_SASL_PASSWORD", f"{854:064x}"),
            ("sandbox", "UNEXPECTED_URL", f"https://user:{854:064x}@example.invalid"),
        ):
            with self.subTest(peer=peer, key=key), self.assertRaisesRegex(ValueError, "Kafka"):
                model = copy.deepcopy(self.recommendations_kafka["tls"])
                model["services"][peer]["environment"][key] = value
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   tasks_kafka="tls", recommendations_kafka="tls", **self.tasks_kafka_options)

    def test_final_kafka_only_changes_broker_and_provisioning(self):
        baseline = self.recommendations_kafka["tls"]["services"]
        model = self.final_kafka
        deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                           **self.final_kafka_options)
        services = model["services"]
        for name in baseline.keys() - {"kafka", "kafka-topics"}:
            self.assertEqual(services[name], baseline[name])
        self.assertNotIn("INTERNAL", services["kafka"]["environment"]["KAFKA_LISTENERS"])
        self.assertFalse(services["kafka"].get("ports"))
        with self.assertRaisesRegex(ValueError, "final profile"):
            deploy.check_catalog_kafka(services, True, set(), feed_kafka="tls", content_kafka="tls",
                                      tasks_kafka="tls", recommendations_kafka="tls")

    def test_final_kafka_rejects_missing_tls_or_any_rollback(self):
        for key in ("catalog_kafka_tls", "sandbox_kafka_dir", "feed_kafka", "content_kafka",
                    "tasks_kafka", "recommendations_kafka", "sandbox_kafka_rollback"):
            replacements = (True,) if key == "sandbox_kafka_rollback" else (
                (None,) if key.endswith("_dir") or key == "catalog_kafka_tls" else (None, "rollback")
            )
            for value in replacements:
                options = {**self.final_kafka_options, key: value}
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, "every client on TLS"):
                    deploy.compose_args("app", self.app_env, **options)

    def test_final_kafka_rejects_listener_and_healthcheck_drift(self):
        for key in ("KAFKA_LISTENERS", "KAFKA_ADVERTISED_LISTENERS", "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP", "healthcheck"):
            model = copy.deepcopy(self.final_kafka)
            broker = model["services"]["kafka"]
            original = self.recommendations_kafka["tls"]["services"]["kafka"]
            if key == "healthcheck":
                broker[key] = original[key]
            else:
                broker["environment"][key] = original["environment"][key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Kafka"):
                deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                                   **self.final_kafka_options)
        model = copy.deepcopy(self.final_kafka)
        model["services"]["kafka-topics"]["environment"]["KAFKA_RESERVE_EXECUTION_V2"] = "true"
        with self.assertRaisesRegex(ValueError, "reserved v2 clients"):
            deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls,
                               **self.final_kafka_options)

    def test_catalog_snapshot_token_is_opt_in_and_scoped(self):
        current = self.model["app"]["services"]
        self.assertFalse(current["recommendations"]["environment"].get(SNAPSHOT_TOKEN))
        self.assertFalse(current["entities"]["environment"].get(SNAPSHOT_TOKEN))
        recipients = {
            name: svc["environment"][SNAPSHOT_TOKEN]
            for name, svc in self.snapshot_model["services"].items()
            if SNAPSHOT_TOKEN in svc.get("environment", {})
        }
        self.assertEqual(recipients, {"entities": self.snapshot_token, "recommendations": self.snapshot_token})

    def test_resource_projection_stays_off_without_production_transports(self):
        services = self.resource_model["services"]
        self.assertEqual(services["recommendations"]["environment"]["RECOMMENDATIONS_RESOURCE_PROJECTION_ENABLED"], "false")
        self.assertTrue(all("CONTENT_GRPC_CATALOG_TOKEN" not in svc.get("environment", {}) for svc in services.values()))

    def test_image_tag_is_rejected(self):
        release = copy.deepcopy(self.release)
        release["images"]["gojudge"] = "fixture.invalid/gojudge:latest"
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            deploy.image_env(release, "runner")

    def test_wrong_migration_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "release checksum"):
            deploy.check_migration(fixture_release(b"-- different"), self.migration)

    def test_renderer_rejects_credentials_and_writable_api_socket(self):
        for service, key, value in (
            ("media-renderer", "environment", {"FIXTURE": "not-a-secret"}),
            ("media-renderer", "network_mode", "host"),
            ("media", "volumes", [{**self.model["app"]["services"]["media"]["volumes"][0], "read_only": False}]),
        ):
            with self.subTest(service=service, key=key):
                model = copy.deepcopy(self.model["app"])
                model["services"][service][key] = value
                with self.assertRaises(ValueError):
                    self.check_app(model)

    def test_public_binding_is_rejected(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["frontend"]["ports"][0]["host_ip"] = "0.0.0.0"
        with self.assertRaisesRegex(ValueError, "unexpected published port"):
            self.check_app(model)

    def test_shared_data_volume_is_rejected(self):
        model = copy.deepcopy(self.model["app"])
        model["volumes"]["users-postgres"]["name"] = "overmindv_users-postgres"
        with self.assertRaisesRegex(ValueError, "production project"):
            self.check_app(model)

    def test_runner_rejects_credentials_and_hosts(self):
        for key, value in (("environment", {"FIXTURE": "not-a-secret"}), ("network_mode", "host")):
            with self.subTest(key=key):
                model = copy.deepcopy(self.model["runner"])
                model["services"]["gojudge"][key] = value
                with self.assertRaises(ValueError):
                    deploy.check_model(model, "runner", self.images["runner"])

    def test_runner_rejects_overridden_parallelism(self):
        model = copy.deepcopy(self.model["runner"])
        model["services"]["gojudge-compiler"]["command"].append("-parallelism=3")
        with self.assertRaisesRegex(ValueError, "runner limits"):
            deploy.check_model(model, "runner", self.images["runner"])

    def test_other_project_on_host_blocks_start(self):
        with patch.object(deploy.subprocess, "check_output", side_effect=["29.7.2\n", "peer-network-id\n"]):
            with self.assertRaisesRegex(ValueError, "require separate VMs"):
                deploy.check_host("runner", {})

    def test_users_waits_for_demo_account_check(self):
        check_env = self.model["app"]["services"]["users-no-demo"]["environment"]
        self.assertIn("default_transaction_read_only=on", check_env["PGOPTIONS"])
        model = copy.deepcopy(self.model["app"])
        model["services"]["users"]["depends_on"]["users-no-demo"]["condition"] = "service_started"
        with self.assertRaisesRegex(ValueError, "demo account check"):
            self.check_app(model)

    def test_http_runner_is_rejected(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["sandbox"]["environment"]["SANDBOX_GOJUDGE_BASE_URL"] = "http://fixture.invalid"
        with self.assertRaisesRegex(ValueError, "HTTPS endpoints"):
            self.check_app(model)

    def test_gateway_does_not_trust_the_full_subnet(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["api-gateway"]["environment"]["TRUSTED_PROXY_CIDRS"] = "172.29.163.0/24"
        with self.assertRaisesRegex(ValueError, "exact host proxy address"):
            self.check_app(model)

    def test_gateway_does_not_inherit_local_content_credentials(self):
        gateway = self.model["app"]["services"]["api-gateway"]["environment"]
        for key in ("CONTENT_GRPC_ADDR", "CONTENT_GRPC_SERVICE_TOKEN", "CONTENT_GRPC_INSECURE", "CONTENT_GRPC_TIMEOUT"):
            with self.subTest(key=key):
                self.assertFalse(gateway.get(key))

    def test_production_does_not_inherit_local_media_binding_credentials(self):
        model = copy.deepcopy(self.model["app"])
        services = model["services"]
        self.assertFalse(services["content"]["environment"].get("CONTENT_MEDIA_URL"))
        self.assertFalse(services["content"]["environment"].get("CONTENT_MEDIA_TOKEN"))
        self.assertFalse(services["media"]["environment"].get("MEDIA_CONTENT_TOKEN"))
        services["content"]["environment"]["CONTENT_MEDIA_URL"] = "http://media:8080"
        with self.assertRaisesRegex(ValueError, "local Media binding credentials"):
            self.check_app(model)

    def test_content_tls_overlay_keeps_private_key_out_of_gateway(self):
        deploy.check_content_tls_files(self.content_tls)
        deploy.check_model(self.tls_model, "app", self.images["app"], self.migration, self.runner_tls, self.content_tls)
        services = self.tls_model["services"]
        gateway = services["api-gateway"]
        self.assertEqual(gateway["environment"]["CONTENT_GRPC_INSECURE"], "false")
        self.assertEqual([Path(volume["source"]).name for volume in gateway["volumes"] if volume["type"] == "bind"],
                         ["server-ca.pem"])
        self.assertIn("10004", services["content"]["group_add"])

    def test_catalog_logo_production_token_scope(self):
        disabled = self.model["app"]["services"]
        self.assertFalse(disabled["entities"]["environment"].get("ENTITIES_MEDIA_URL"))
        self.assertFalse(disabled["entities"]["environment"].get("ENTITIES_MEDIA_TOKEN"))
        self.assertFalse(disabled["media"]["environment"].get("MEDIA_ENTITIES_TOKEN"))
        self.check_app(self.logo_model)
        services = self.logo_model["services"]
        self.assertEqual(services["entities"]["environment"]["ENTITIES_MEDIA_URL"], "http://media:8080")
        self.assertEqual(services["entities"]["environment"]["ENTITIES_MEDIA_TOKEN"], self.logo_token)
        self.assertEqual(services["media"]["environment"]["MEDIA_ENTITIES_TOKEN"], self.logo_token)

        for kind in ("reused", "mismatch", "leaked", "external"):
            with self.subTest(kind=kind):
                model = copy.deepcopy(self.logo_model)
                services = model["services"]
                entities = services["entities"]["environment"]
                media = services["media"]["environment"]
                if kind == "reused":
                    entities["ENTITIES_MEDIA_TOKEN"] = media["MEDIA_ENTITIES_TOKEN"] = media["MEDIA_GATEWAY_TOKEN"]
                elif kind == "mismatch":
                    media["MEDIA_ENTITIES_TOKEN"] = ""
                elif kind == "leaked":
                    services["sandbox"]["environment"]["ENTITIES_MEDIA_TOKEN"] = self.logo_token
                else:
                    entities["ENTITIES_MEDIA_URL"] = "https://other.fixture.invalid"
                with self.assertRaisesRegex(ValueError, "catalog logo"):
                    self.check_app(model)

    def test_content_tls_overlay_rejects_plaintext_and_reused_token(self):
        for key, value in (("CONTENT_GRPC_INSECURE", "true"),
                           ("CONTENT_GRPC_SERVICE_TOKEN", self.tls_model["services"]["api-gateway"]["environment"]["JWT_SECRET"])):
            with self.subTest(key=key):
                model = copy.deepcopy(self.tls_model)
                services = model["services"]
                services["api-gateway"]["environment"][key] = value
                if key == "CONTENT_GRPC_SERVICE_TOKEN":
                    services["content"]["environment"][key] = value
                with self.assertRaisesRegex(ValueError, "Content TLS connection|unique 64-digit"):
                    deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls, self.content_tls)

    def test_moderation_requires_tls_and_material_activity(self):
        self.check_app(self.moderation_without_tls)
        for name in ("content", "api-gateway"):
            self.assertFalse(self.moderation_without_tls["services"][name]["environment"].get(MODERATION_TOKEN))
        services = self.moderation_model["services"]
        self.assertTrue(bool(services["api-gateway"]["environment"].get(MODERATION_TOKEN)), "missing moderation token")
        self.assertTrue(bool(services["content"]["environment"].get(MODERATION_TOKEN)), "missing moderation token")
        deploy.check_model(self.moderation_model, "app", self.images["app"], self.migration, self.runner_tls, self.content_tls)

        for kind, reason in (
            ("reused", "unique 64-digit moderation token"),
            ("mismatched", "unique 64-digit moderation token"),
            ("leaked", "only Content and Gateway"),
            ("no-events", "requires Kafka material activity"),
        ):
            with self.subTest(kind=kind):
                model = copy.deepcopy(self.moderation_model)
                peers = model["services"]
                gateway = peers["api-gateway"]["environment"]
                content = peers["content"]["environment"]
                if kind == "reused":
                    content[MODERATION_TOKEN] = gateway[MODERATION_TOKEN] = gateway["CONTENT_GRPC_SERVICE_TOKEN"]
                elif kind == "mismatched":
                    content[MODERATION_TOKEN] = ""
                elif kind == "leaked":
                    peers["sandbox"]["environment"][MODERATION_TOKEN] = gateway[MODERATION_TOKEN]
                else:
                    content["CONTENT_ACTIVITY_ENABLED"] = "false"
                with self.assertRaisesRegex(ValueError, reason):
                    deploy.check_model(model, "app", self.images["app"], self.migration, self.runner_tls, self.content_tls)

    def test_object_origin_cannot_share_the_web_hostname(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["media"]["environment"]["MEDIA_S3_PUBLIC_ENDPOINT"] = "https://app.fixture.example.org"
        with self.assertRaisesRegex(ValueError, "origin distinct from object storage"):
            self.check_app(model)

    def test_worker_tls_mount_must_be_read_only(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["sandbox"]["volumes"][0]["read_only"] = False
        with self.assertRaisesRegex(ValueError, "unexpected host mount"):
            self.check_app(model)

    def test_runner_cannot_receive_worker_key_directory(self):
        model = copy.deepcopy(self.model["runner"])
        model["services"]["gojudge"]["volumes"] = self.model["app"]["services"]["sandbox"]["volumes"]
        with self.assertRaisesRegex(ValueError, "data and secrets"):
            deploy.check_model(model, "runner", self.images["runner"])

    def test_worker_tls_directory_rejects_unrelated_files(self):
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path)
            for name in (*deploy.RUNNER_TLS_FILES.values(), "other.key"):
                (directory / name).write_bytes(b"unused-fixture\n")
            with self.assertRaisesRegex(ValueError, "must contain only"):
                deploy.check_runner_tls_files(directory)

    def test_database_roles_need_distinct_passwords(self):
        model = copy.deepcopy(self.model["app"])
        env = model["services"]["tasks-postgres"]["environment"]
        env["POSTGRES_PASSWORD"] = env["OVM_DB_APP_PASSWORD"]
        with self.assertRaisesRegex(ValueError, "credentials must not be reused"):
            self.check_app(model)

    def test_runtime_cannot_use_the_migration_dsn(self):
        model = copy.deepcopy(self.model["app"])
        services = model["services"]
        services["feed"]["environment"]["DATABASE_URL"] = services["feed-migrate"]["environment"]["DATABASE_URL"]
        with self.assertRaisesRegex(ValueError, "runtime database role"):
            self.check_app(model)

    def test_runtime_must_wait_for_grants(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["content"]["depends_on"]["content-grants"]["required"] = False
        with self.assertRaisesRegex(ValueError, "grants must finish"):
            self.check_app(model)

    def test_database_cannot_use_another_services_data_volume(self):
        model = copy.deepcopy(self.model["app"])
        data = next(volume for volume in model["services"]["media-postgres"]["volumes"] if volume["type"] == "volume")
        data["source"] = "users-postgres"
        with self.assertRaisesRegex(ValueError, "unexpected database data volume"):
            self.check_app(model)

    def test_minio_root_secret_cannot_reach_media(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["media"]["environment"]["MINIO_ROOT_PASSWORD"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "root credentials must stay out"):
            self.check_app(model)

    def test_upload_cleanup_requires_retention_rules(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["media"]["environment"]["MEDIA_ENABLE_UPLOAD_CLEANUP"] = "true"
        with self.assertRaisesRegex(ValueError, "approved retention rules"):
            self.check_app(model)

    def test_multipart_session_limit_is_configurable(self):
        model = copy.deepcopy(self.model["app"])
        media = model["services"]["media"]["environment"]
        self.assertEqual(media["MEDIA_MAX_MULTIPART_SESSIONS"], "6")
        self.check_app(model)
        for value in ("0", "-1", "1001", "unlimited"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "multipart session limit"):
                media["MEDIA_MAX_MULTIPART_SESSIONS"] = value
                self.check_app(model)

    def test_minio_bootstrap_and_runtime_must_agree(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["media-buckets"]["environment"]["MEDIA_S3_ACCESS_KEY"] = "ovm-media-00000002"
        with self.assertRaisesRegex(ValueError, "dedicated MinIO identity"):
            self.check_app(model)

    def test_tasks_publish_suites_in_the_sandbox_reader_prefix(self):
        services = self.model["app"]["services"]
        tasks, sandbox = services["tasks"]["environment"], services["sandbox"]["environment"]
        self.assertEqual(tasks["TASKS_SUITE_S3_BUCKET"], sandbox["SANDBOX_TESTS_BUCKET"])
        self.assertEqual(tasks["TASKS_SUITE_S3_PREFIX"], sandbox["SANDBOX_TESTS_KEY_PREFIX"])
        self.assertEqual(tasks["TASKS_SUITE_S3_ENDPOINT"], "http://minio:9000")
        self.assertNotEqual(tasks["TASKS_SUITE_S3_ACCESS_KEY_ID"], sandbox["SANDBOX_TESTS_ACCESS_KEY_ID"])
        self.check_app(self.model["app"])

    def test_tasks_suite_storage_cannot_use_another_location(self):
        for field, value in (
            ("ENDPOINT", "http://other.invalid:9000"),
            ("REGION", "other-region"),
            ("BUCKET", "media"),
            ("PREFIX", "sandbox-tests/prod/.."),
        ):
            with self.subTest(field=field):
                model = copy.deepcopy(self.model["app"])
                model["services"]["tasks"]["environment"][f"TASKS_SUITE_S3_{field}"] = value
                with self.assertRaisesRegex(ValueError, "private test prefix"):
                    self.check_app(model)

    def test_suite_writer_cannot_reuse_the_sandbox_reader_secret(self):
        model = copy.deepcopy(self.model["app"])
        key = "TASKS_SUITE_S3_SECRET_ACCESS_KEY"
        reader = model["services"]["sandbox"]["environment"]["SANDBOX_TESTS_SECRET_ACCESS_KEY"]
        for service in ("tasks", "media-buckets"):
            model["services"][service]["environment"][key] = reader
        with self.assertRaisesRegex(ValueError, "dedicated MinIO identity"):
            self.check_app(model)

    def test_suite_writer_credentials_are_required(self):
        for key in ("TASKS_SUITE_S3_ACCESS_KEY_ID", "TASKS_SUITE_S3_SECRET_ACCESS_KEY"):
            with self.subTest(key=key):
                model = copy.deepcopy(self.model["app"])
                del model["services"]["tasks"]["environment"][key]
                with self.assertRaisesRegex(ValueError, "dedicated MinIO identity"):
                    self.check_app(model)

    def test_minio_credentials_cannot_reach_another_service(self):
        for _, access, secret, _ in deploy.MINIO_IDENTITIES:
            for key in (access, secret):
                with self.subTest(key=key):
                    model = copy.deepcopy(self.model["app"])
                    model["services"]["api-gateway"]["environment"][key] = "unexpected"
                    with self.assertRaisesRegex(ValueError, "owning service"):
                        self.check_app(model)

    def test_suite_writer_must_wait_for_minio_policies(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["tasks"]["depends_on"]["media-buckets"]["condition"] = "service_started"
        with self.assertRaisesRegex(ValueError, "must wait for MinIO policies"):
            self.check_app(model)

    def test_service_secrets_must_be_distinct(self):
        model = copy.deepcopy(self.model["app"])
        gateway = model["services"]["api-gateway"]["environment"]
        model["services"]["media"]["environment"]["MEDIA_GATEWAY_TOKEN"] = gateway["FEED_TOKEN"]
        gateway["MEDIA_TOKEN"] = gateway["FEED_TOKEN"]
        with self.assertRaisesRegex(ValueError, "unique 64-digit"):
            self.check_app(model)

    def test_service_token_must_match_both_ends(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["feed"]["environment"]["FEED_GATEWAY_TOKEN"] = f"{1000:064x}"
        with self.assertRaisesRegex(ValueError, "both services must use the same token"):
            self.check_app(model)

    def test_compiler_cannot_use_the_execution_endpoint(self):
        model = copy.deepcopy(self.model["app"])
        model["services"]["sandbox"]["environment"]["SANDBOX_GOJUDGE_COMPILER_URL"] = "https://RUNNER.fixture.invalid:8443"
        with self.assertRaisesRegex(ValueError, "distinct runner endpoints"):
            self.check_app(model)

    def test_compiler_cannot_be_local(self):
        for endpoint in ("https://127.0.0.1:15051", "https://[::ffff:127.0.0.1]:15051"):
            with self.subTest(endpoint=endpoint):
                model = copy.deepcopy(self.model["app"])
                model["services"]["sandbox"]["environment"]["SANDBOX_GOJUDGE_COMPILER_URL"] = endpoint
                with self.assertRaisesRegex(ValueError, "separate host"):
                    self.check_app(model)


if __name__ == "__main__":
    unittest.main()
