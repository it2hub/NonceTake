"""Static integration checks for the migrated, Blood-only repository."""

import fnmatch
import importlib.util
import io
import json
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class RepositoryLayoutTests(unittest.TestCase):
    def test_docker_build_when_source_checks_run_has_their_inputs_inside_the_stage(self):
        # Execute the existing source checks using only files actually copied into
        # the build stage. A host checkout must not hide a missing COPY input.
        with tempfile.TemporaryDirectory(prefix="noncetake-build-inputs-") as directory:
            stage = Path(directory).resolve()
            workdir = stage
            dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf8")
            for line in dockerfile.splitlines():
                words = shlex.split(line) if line.startswith(("WORKDIR ", "COPY ", "FROM ")) else []
                if not words:
                    continue
                if words[0] == "FROM" and workdir != stage:
                    break
                if words[0] == "WORKDIR":
                    workdir = stage / words[1].lstrip("/")
                elif words[0] == "COPY":
                    destination = words[-1]
                    target = (stage / destination.lstrip("/") if destination.startswith("/")
                              else workdir / destination).resolve()
                    self.assertTrue(target.is_relative_to(stage))
                    for source in words[1:-1]:
                        original = ROOT / source.rstrip("/")
                        if original.is_dir():
                            shutil.copytree(original, target, dirs_exist_ok=True,
                                            ignore=shutil.ignore_patterns("__pycache__"))
                        elif len(words) == 3 and not destination.endswith("/"):
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(original, target)
                        else:
                            target.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(original, target / original.name)
            spec = importlib.util.spec_from_file_location("staged_layout", stage / "app/scripts/test-repository-layout.py")
            staged = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(staged)
            names = unittest.defaultTestLoader.getTestCaseNames(staged.RepositoryLayoutTests)
            suite = unittest.TestSuite(staged.RepositoryLayoutTests(name)
                                       for name in names if name != self._testMethodName)
            output = io.StringIO()
            result = unittest.TextTestRunner(stream=output).run(suite)
            self.assertTrue(result.wasSuccessful(), output.getvalue())

    def test_docker_context_when_config_wildcard_is_present_keeps_required_example(self):
        rules = (ROOT / ".dockerignore").read_text(encoding="utf8").splitlines()
        for filename, expected in [("config.umbrel.json", True), ("config.json", False),
                                   ("config.local.json", False), (".env", False),
                                   (".env.example", True)]:
            included = True
            for rule in rules:
                rule = rule.strip()
                if not rule or rule.startswith("#"):
                    continue
                negate = rule.startswith("!")
                pattern = rule[1:] if negate else rule
                if fnmatch.fnmatchcase(filename, pattern):
                    included = negate
            with self.subTest(filename=filename):
                self.assertEqual(included, expected)

    def test_umbrel_service_when_network_is_external_joins_that_network(self):
        compose = (ROOT / "docker-compose.umbrel.yml").read_text(encoding="utf8")
        service = compose.split("\nvolumes:", 1)[0]
        self.assertRegex(service, r"(?m)^    networks:\n      - umbrel_main_network$")

    def test_local_compose_when_host_ports_change_keeps_container_listener_ports(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf8")
        environment = compose.split("    environment:\n", 1)[1].split("    healthcheck:", 1)[0]
        self.assertRegex(environment, r'(?m)^      API_PORT: "3334"$')
        self.assertRegex(environment, r'(?m)^      STRATUM_PORT: "3333"$')

    def test_release_pins_when_blood_is_upgraded_use_one_verified_release(self):
        manifest = (ROOT / "backend/blood/package.blood").read_text(encoding="utf8")
        lock = (ROOT / "backend/blood/package.lock").read_text(encoding="utf8")
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf8")
        self.assertIn('toolchain: "0.0.28"', manifest)
        self.assertEqual(set(re.findall(r'commit: "([^\"]+)"', lock)),
                         {"c3b7430d145ebedb7248e0b92a86780d14c8c211"})
        self.assertIn("ARG BLOOD_VERSION=0.0.28", dockerfile)
        self.assertIn("ARG BLOOD_ARCHIVE_SHA256=6722f48ec0407017595c0539682077132385607710f1657e3766884a6483365b", dockerfile)

    def test_blood_package_and_entry_use_the_noncetake_namespace(self):
        manifest = (ROOT / 'backend/blood/package.blood').read_text(encoding='utf8')
        entry = (ROOT / 'backend/blood/main.blood').read_text(encoding='utf8')
        self.assertIn('name: "noncetake"', manifest)
        self.assertIn('entry: "noncetake.main"', manifest)
        self.assertIn('namespace noncetake', entry)
        self.assertIn('noncetake.runtime.serve', entry)

    def test_only_the_blood_rewrite_is_present_as_a_product_implementation(self):
        self.assertFalse((ROOT / 'src').exists())
        self.assertFalse((ROOT / 'ui').exists())
        self.assertFalse((ROOT / 'package.json').exists())
        self.assertTrue((ROOT / 'backend/blood/runtime.blood').is_file())
        self.assertTrue((ROOT / 'frontend/web/dashboard.mjs').is_file())

    def test_docker_build_runs_blood_tests_and_keeps_runtime_image_minimal(self):
        dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf8')
        compose = (ROOT / 'docker-compose.yml').read_text(encoding='utf8')
        self.assertIn('blood --db /tmp/noncetake-build-db check', dockerfile)
        self.assertIn('test --engine native', dockerfile)
        self.assertIn('build --release -o /artifacts/noncetake', dockerfile)
        dockerignore = (ROOT / '.dockerignore').read_text(encoding='utf8')
        self.assertIn('.env.*', dockerignore)
        self.assertIn('!.env.example', dockerignore)
        self.assertNotIn('config.umbrel.json', dockerignore.splitlines())
        self.assertIn('!config.umbrel.json', dockerignore.splitlines())
        self.assertIn('AS blood-toolchain', dockerfile)
        self.assertIn('FROM debian:trixie-slim\nRUN apt-get update \\\n    && apt-get install --yes --no-install-recommends ca-certificates libgcc-s1 libsqlite3-0 libstdc++6 python3', dockerfile)
        self.assertIn('CMD ["/usr/local/bin/noncetake"]', dockerfile)
        runtime_stage = dockerfile.split('\nFROM ', 1)[1]
        self.assertNotIn('COPY tests/', runtime_stage)
        self.assertNotIn('BLOOD_STD_STORE', runtime_stage)
        self.assertNotIn('scripts/blood-regtest.py', runtime_stage)
        self.assertIn('test-repository-layout.py', dockerfile.split('\nFROM ', 1)[0])
        self.assertIn('/app/scripts/healthcheck.py', compose)
        self.assertTrue((ROOT / 'scripts/healthcheck.py').is_file())

    def test_umbrel_config_and_compose_do_not_configure_zmq(self):
        config = json.loads((ROOT / 'config.umbrel.json').read_text(encoding='utf8'))
        compose = (ROOT / 'docker-compose.umbrel.yml').read_text(encoding='utf8')
        for name in ['BITCOIN_ZMQ_HOST', 'BITCOIN_ZMQ_HASHBLOCK_URL']:
            self.assertNotIn(name, config)
            self.assertNotIn(name, compose)
        self.assertEqual(config['POOL_IDENTIFIER'], 'NonceTake')
        self.assertEqual(config['DATABASE_PATH'], '/app/DB/noncetake.sqlite')
        self.assertIn('NONCETAKE_CONFIG: /app/config.json', compose)

    def test_source_ci_when_images_are_separate_runs_native_checks_without_registry_permissions(self):
        text = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf8')
        for command in ['check', 'lint', 'test --engine native']:
            self.assertIn('blood --db "$RUNNER_TEMP/noncetake-ci-db" ' + command, text)
        self.assertNotIn('docker build', text)
        self.assertNotIn('docker push', text)
        self.assertNotIn('packages: write', text)
        self.assertNotIn('workflow_run:', text)

    def test_workflows_are_manual_only_and_publish_after_runtime_verification(self):
        for filename in ['ci.yml', 'docker-publish.yml']:
            text = (ROOT / '.github/workflows' / filename).read_text(encoding='utf8')
            self.assertIn('on:\n  workflow_dispatch:', text)
            for trigger in ['push:', 'pull_request:', 'schedule:', 'workflow_call:',
                            'workflow_run:', 'repository_dispatch:', 'release:']:
                self.assertNotIn(trigger, text)
            self.assertIn('permissions:\n  contents: read', text)
            self.assertIn('actions/upload-artifact@', text)
        publish = (ROOT / '.github/workflows/docker-publish.yml').read_text(encoding='utf8')
        self.assertIn('packages: write', publish)
        self.assertIn('if: inputs.publish', publish)
        self.assertLess(publish.index('scripts/smoke-test.py'), publish.index('docker push'))
        self.assertLess(publish.index('scripts/ci-core.sh'), publish.index('docker push'))
        self.assertIn('docs/SERVER-TESTING.md', publish)
        self.assertIn('artifacts/ci/deployment/', publish)
        self.assertIn('include-hidden-files: true', publish)
        self.assertFalse((ROOT / '.github/workflows/regtest.yml').exists())

    def test_server_deployment_when_core_is_on_the_host_uses_loopback_and_persistent_storage(self):
        compose = (ROOT / "docker-compose.server.yml").read_text(encoding="utf8")
        self.assertIn("network_mode: host", compose)
        self.assertIn("noncetake-data:/app/DB", compose)
        self.assertIn("read_only: true", compose)
        self.assertNotIn("build:", compose)
        self.assertNotIn("host.docker.internal", compose)
        self.assertIn("NONCETAKE_IMAGE:?", compose)

    def test_source_manifest_covers_blood_modules_and_deployment_contract(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'blood_acceptance', ROOT / 'scripts/blood-regtest.py')
        acceptance = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(acceptance)
        manifest = acceptance.capture_sources()
        self.assertIn('backend/blood/main.blood', manifest['files'])
        self.assertIn('backend/blood/package.lock', manifest['files'])
        self.assertIn('Dockerfile', manifest['files'])
        self.assertIn('docker-compose.umbrel.yml', manifest['files'])
        self.assertIn('.dockerignore', manifest['files'])
        self.assertIn('tests/web.test.mjs', manifest['files'])
        self.assertIn('.github/workflows/docker-publish.yml', manifest['files'])


if __name__ == '__main__':
    unittest.main()
