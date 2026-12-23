from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ios_intel_policy as policy


FIXTURE = b'''iosArm64().binaries.framework { add(this) }
iosX64().binaries.framework { add(this) }
iosSimulatorArm64().apply {
    binaries.framework { add(this) }
    binaries.test("releasePolicy", listOf(NativeBuildType.RELEASE))
    testRuns.create("releasePolicy") { useReleaseTests() }
}
tasks.matching { it.name == "iosSimulatorArm64ReleasePolicyTest" }.configureEach {
    filter.isFailOnNoMatchingTests = true
    filter.includeTestsMatching("PolicyTest*")
}
'''


class IntelPolicyTests(unittest.TestCase):
    def test_rejects_missing_or_ambiguous_wiring(self):
        for old in (b'iosX64()', b'iosSimulatorArm64()', b'iosSimulatorArm64ReleasePolicyTest',
                    b'binaries.test("releasePolicy"', b'testRuns.create("releasePolicy")'):
            with self.subTest(old=old), self.assertRaises(ValueError):
                policy.for_intel(FIXTURE.replace(old, b"unknown"))
        with self.assertRaises(ValueError):
            policy.for_intel(FIXTURE + FIXTURE)
        for collision in (b"iosX64().apply", b"iosSimulatorArm64().binaries.framework",
                          b'it.name == "iosX64ReleasePolicyTest"'):
            with self.subTest(collision=collision), self.assertRaises(ValueError):
                policy.for_intel(FIXTURE + collision)

    def test_task_list_uses_same_intel_policy_and_restores_the_original_file(self):
        with tempfile.TemporaryDirectory() as root:
            build = Path(root) / "build.gradle.kts"
            build.write_bytes(FIXTURE)
            def gradle(cmd, check):
                self.assertTrue(check)
                self.assertEqual(cmd[-2:], [":shared:tasks", "--all"])
                self.assertEqual(build.read_bytes(), policy.for_intel(FIXTURE))
            with patch.object(subprocess, "run", side_effect=gradle) as run:
                policy.run(build, list_tasks=True)
                run.assert_called_once()
            self.assertEqual(build.read_bytes(), FIXTURE)

    def test_run_keeps_device_and_filters_and_restores_even_on_failure(self):
        for fail in (True, False):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as root:
                build = Path(root) / "build.gradle.kts"
                build.write_bytes(FIXTURE)
                def gradle(cmd, check):
                    self.assertTrue(check)
                    self.assertEqual(cmd[-1], ":shared:iosX64ReleasePolicyTest")
                    expected = (FIXTURE.replace(b"iosX64()", b"iosSimulatorArm64()")
                                .replace(b"iosSimulatorArm64().apply", b"iosX64().apply")
                                .replace(b"iosSimulatorArm64ReleasePolicyTest", b"iosX64ReleasePolicyTest"))
                    self.assertEqual(build.read_bytes(), expected)
                    if fail:
                        raise subprocess.CalledProcessError(1, cmd)
                with patch.object(subprocess, 'run', side_effect=gradle) as run:
                    if fail:
                        with self.assertRaises(subprocess.CalledProcessError):
                            policy.run(build)
                    else:
                        policy.run(build)
                    run.assert_called_once()
                self.assertEqual(build.read_bytes(), FIXTURE)
