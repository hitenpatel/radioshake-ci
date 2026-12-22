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


class EmulatorBuild(unittest.TestCase):
    def build(self, first, expected_calls, expected_status, second=0):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, script in {
                "gradlew": """
echo "$*" >> calls
if [ "$(wc -l < calls)" -ge 2 ]; then exit "$SECOND"; fi
case "$FIRST" in
    ok) exit 0 ;;
    plugin) echo "Plugin Repositories (could not resolve plugin artifact 'app.cash.sqldelight:app.cash.sqldelight.gradle.plugin:2.0.2')" >&2 ;;
    *) echo "Compilation failed" >&2 ;;
esac
exit 7
""",
                "sleep": "exit 0",
            }.items():
                (root / name).write_text("#!/bin/sh\n" + script)
                (root / name).chmod(0o755)
            result = subprocess.run(
                ["bash", "-eo", "pipefail", "-c", STEPS["build"]["run"]],
                cwd=root, capture_output=True, text=True,
                env=dict(PATH=f"{root}:{os.environ['PATH']}", ANDROID_HOME=tmp,
                         FIRST=first, SECOND=str(second), GITHUB_OUTPUT="output"),
            )
            self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
            self.assertEqual((root / "calls").read_text().splitlines(),
                             [":app:assembleDebug :app:assembleDebugAndroidTest"] * expected_calls)
            self.assertEqual((root / "output").exists(), expected_status == 0)

    def test_first_try(self):
        self.build("ok", 1, 0)

    def test_retries_plugin_resolution_once(self):
        self.build("plugin", 2, 0)
        self.build("plugin", 2, 9, second=9)

    def test_no_retry_for_compilation_error(self):
        self.build("compilation", 1, 7)


if __name__ == "__main__":
    unittest.main()
