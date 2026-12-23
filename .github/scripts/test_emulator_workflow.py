"""Run emulator workflow steps offline with fake Gradle and Android tools."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:
    raise unittest.SkipTest("PyYAML not installed")

WORKFLOW = Path(__file__).resolve().parents[1] / "workflows/emulator-e2e.yml"
STEPS = {s.get("id", s["name"]): s for s in yaml.safe_load(WORKFLOW.read_text())["jobs"]["e2e"]["steps"]}
CHECKS = yaml.safe_load(WORKFLOW.with_name("main-checks.yml").read_text())["jobs"]["unit-lint"]["steps"]
BUILD_STEPS = {
    "build": (STEPS["build"], ":app:assembleDebug :app:assembleDebugAndroidTest"),
    "unit-tests": (next(s for s in CHECKS if s.get("id") == "unit-tests"),
                   ":app:testDebugUnitTest :shared:jvmTest :shared:testDebugUnitTest :wear:testDebugUnitTest"),
    "lint": (next(s for s in CHECKS if s.get("id") == "lint"), ":app:lintDebug :wear:lintDebug"),
}


class EmulatorBuild(unittest.TestCase):
    def build(self, first, expected_calls, expected_status, second=0):
        for key, (step, tasks) in BUILD_STEPS.items():
            with self.subTest(step=key, first=first, second=second):
                self.run_step(step, tasks, first, expected_calls, expected_status, second)

    def run_step(self, step, tasks, first, expected_calls, expected_status, second):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            root.mkdir()
            (Path(tmp) / "ci").symlink_to(WORKFLOW.parents[2], target_is_directory=True)
            for name, script in {
                "gradlew": """
echo "$*" >> calls
if [ "$(wc -l < calls)" -ge 2 ]; then exit "$SECOND"; fi
case "$FIRST" in
    ok) exit 0 ;;
    plugin) echo "Plugin Repositories (could not resolve plugin artifact 'app.cash.sqldelight:app.cash.sqldelight.gradle.plugin:2.0.2')" >&2 ;;
    direct) echo "Plugin Repositories (could not resolve plugin artifact 'app.cash.sqldelight:gradle-plugin:2.0.2')" >&2 ;;
    unrelated) echo "Plugin Repositories (could not resolve plugin artifact 'app.cash.sqldelight:another-plugin:2.0.2')" >&2 ;;
    *) echo "Compilation failed" >&2 ;;
esac
exit 7
""",
                "sleep": "exit 0",
            }.items():
                (root / name).write_text("#!/bin/sh\n" + script)
                (root / name).chmod(0o755)
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", step["run"]],
                cwd=root, capture_output=True, text=True,
                env=dict(PATH=f"{root}:{os.environ['PATH']}", ANDROID_HOME=tmp,
                         FIRST=first, SECOND=str(second), GITHUB_OUTPUT="output"),
            )
            self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
            calls = (root / "calls").read_text().splitlines()
            self.assertEqual(len(calls), expected_calls)
            self.assertEqual(calls[0], tasks)
            if expected_calls == 2:
                flag, script, second_tasks = calls[1].split(" ", 2)
                self.assertEqual(flag, "--init-script")
                self.assertTrue((root / script).samefile(Path(__file__).with_name("sqldelight-retry.init.gradle")))
                self.assertEqual(second_tasks, tasks)
            if step["id"] == "build":
                self.assertEqual((root / "output").exists(), expected_status == 0)

    def test_first_try(self):
        self.build("ok", 1, 0)

    def test_retries_plugin_resolution_once(self):
        for kind in ("plugin", "direct"):
            self.build(kind, 2, 0)
            self.build(kind, 2, 9, second=9)

    def test_no_retry_for_compilation_error(self):
        self.build("compilation", 1, 7)
        self.build("unrelated", 1, 7)


class EmulatorDiagnostics(unittest.TestCase):
    def test_capture_runner_console_without_an_emulator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "emulator"
            fake.write_text("#!/bin/sh\necho started; echo crashed >&2\n")
            fake.chmod(0o755)
            options = STEPS["run-tier"]["with"]["emulator-options"]
            # The pinned action passes these options to sh -c and backgrounds the process.
            live = subprocess.run(["sh", "-c", f"./emulator {options} & wait"], cwd=root, check=True,
                                  capture_output=True, text=True)
            self.assertIn("crashed", live.stderr)
            step = STEPS["Preserve emulator diagnostics"]
            self.assertIn("always()", step["if"])
            subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=root, check=True)
            console = root / "src/maestro-results/emulator-console.log"
            self.assertEqual(console.read_text().splitlines(), ["started", "crashed"])
            source = root / "emulator-console.log"
            source.write_bytes(b"x" * 2097152 + b"end")
            subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=root, check=True)
            self.assertEqual(console.stat().st_size, 2097152)
            self.assertTrue(console.read_bytes().endswith(b"end"))
            source.unlink()
            console.unlink()
            source.symlink_to(fake)
            subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], cwd=root, check=True)
            self.assertFalse(console.exists())
            upload = STEPS["Upload results artifact"]
            self.assertIn("always()", upload["if"])
            self.assertIn("src/maestro-results/**", upload["with"]["path"])


if __name__ == "__main__":
    unittest.main()
