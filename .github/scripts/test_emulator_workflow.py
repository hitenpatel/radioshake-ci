"""Run emulator workflow steps offline with fake Gradle and Android tools."""
import json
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
CONFIG = yaml.safe_load(WORKFLOW.read_text())
JOBS = CONFIG["jobs"]
STEPS = {s.get("id", s["name"]): s for s in JOBS["e2e"]["steps"]}
CHECKS = yaml.safe_load(WORKFLOW.with_name("main-checks.yml").read_text())["jobs"]["unit-lint"]["steps"]
BUILD_STEPS = {
    "build": (STEPS["build"], ":app:assembleDebug :app:assembleDebugAndroidTest"),
    "wear-build": (next(s for s in JOBS["wear"]["steps"] if s.get("id") == "wear-build"),
                   ":wear:assembleDebug"),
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


class WearCountry(unittest.TestCase):
    def test_nightly_and_manual_routing(self):
        triggers = CONFIG[True]  # PyYAML reads the unquoted "on" as True.
        self.assertTrue(triggers["schedule"])
        self.assertIn("radioshake-nightly", triggers["repository_dispatch"]["types"])
        self.assertIn("wear", triggers["workflow_dispatch"]["inputs"]["tier"]["options"])
        wear = JOBS["wear"]
        self.assertEqual(wear["needs"], ["skip-gate"])
        self.assertEqual(wear["if"].strip(), (
            "needs.skip-gate.outputs.should_skip != 'true' && "
            "(github.event_name == 'schedule' || "
            "(github.event_name == 'repository_dispatch' && github.event.action == 'radioshake-nightly') || "
            "(github.event_name == 'workflow_dispatch' && (inputs.tier == 'nightly' || inputs.tier == 'wear')))"))
        self.assertNotIn("wear", JOBS["e2e"]["needs"])
        self.assertIn("wear", JOBS["publish"]["needs"])
        for job in ("e2e", "publish"):
            self.assertIn("&& inputs.tier != 'wear'", JOBS[job]["if"])

    def test_source_pin_survives_branch_moving_between_jobs(self):
        gate = JOBS["skip-gate"]
        pin = next(s for s in gate["steps"] if s.get("id") == "pin")
        watch = next(s for s in JOBS["wear"]["steps"] if s.get("id") == "clone")
        self.assertEqual(gate["outputs"]["source_sha"], "${{ steps.pin.outputs.source_sha }}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "source"
            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, "-c", "user.name=Tester",
                                                "-c", "user.email=test@example.invalid", *args], text=True).strip()

            def execute(step, cwd, ref="main", success=True, **extra):
                env = dict(PATH=os.environ["PATH"], HOST="offline.invalid", TOKEN="dummy",
                           GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{repo.as_uri()}.insteadOf",
                           GIT_CONFIG_VALUE_0="https://offline.invalid/hiten/RadioShake.git",
                           GITHUB_OUTPUT=str(cwd / "output"), REF=ref, **extra)
                result = subprocess.run(["bash", "-e", "-c", step["run"]], cwd=cwd, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)

            git("commit", "--allow-empty", "-qm", "nightly")
            sha = git("rev-parse", "HEAD")
            git("tag", "light")
            git("tag", "-a", "annotated", "-m", "release")
            for ref in ("main", "light", "annotated"):
                execute(pin, root, ref, FORGEJO_HEAD="")
                self.assertEqual((root / "output").read_text().strip(), f"source_sha={sha}")
                (root / "output").unlink()
            execute(pin, root, "missing", success=False, FORGEJO_HEAD="")
            git("commit", "--allow-empty", "-qm", "next")
            execute(pin, root, FORGEJO_HEAD=sha)
            self.assertEqual((root / "output").read_text().strip(), f"source_sha={sha}")
            for job, step in (("phone", STEPS["clone"]), ("watch", watch)):
                self.assertEqual(step["env"]["PINNED_SHA"], "${{ needs.skip-gate.outputs.source_sha }}")
                cwd = root / job
                cwd.mkdir()
                execute(step, cwd, PINNED_SHA=sha, WANTED_SHA=sha)
                actual = subprocess.check_output(["git", "-C", cwd / "src", "rev-parse", "HEAD"], text=True)
                self.assertEqual(actual.strip(), sha)

    def test_both_watches_gate_the_workflow(self):
        wear = JOBS["wear"]
        self.assertEqual(wear["strategy"], {"fail-fast": False, "matrix": {"locale": ["en-GB", "en-US"]}})
        self.assertFalse(wear.get("continue-on-error"))
        steps = {step.get("id", step["name"]): step for step in wear["steps"]}
        runner = steps["run-wear"]
        self.assertFalse(runner.get("continue-on-error"))
        self.assertEqual(runner["env"]["WEAR_LOCALE"], "${{ matrix.locale }}")
        self.assertEqual(runner["with"]["target"], "android-wear")
        self.assertEqual(runner["with"]["api-level"], 34)
        self.assertEqual(runner["with"]["profile"], "wearos_large_round")
        upload = steps["Upload Wear results"]
        self.assertEqual(upload["if"], "always()")
        self.assertEqual(upload["with"]["name"], "results-wear-${{ matrix.locale }}")
        download = next(s for s in JOBS["publish"]["steps"] if "download-artifact@" in s.get("uses", ""))
        self.assertEqual(download["with"], {"pattern": "results-*", "merge-multiple": True, "path": "artifacts"})
        self.assertIn("src/wear-results/wear-*.json", upload["with"]["path"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            (root / "ci").mkdir(parents=True)
            (root / "ci/wear-country-tier.sh").write_text(
                'test "$WEAR_LOCALE" = en-US || exit 2\nexit "$RC"\n')
            for rc in (0, 9):
                result = subprocess.run(["sh", "-c", runner["with"]["script"]], cwd=tmp,
                                        env=dict(PATH=os.environ["PATH"], WEAR_LOCALE="en-US", RC=str(rc)))
                self.assertEqual(result.returncode, rc)

    def test_dashboard_includes_both_watches_only_for_full_runs(self):
        publish = next(step for step in JOBS["publish"]["steps"] if step["name"] == "Publish results to dashboard")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src/ci").mkdir(parents=True)
            (root / "src/ci/publish-results.py").write_text(
                'import os, pathlib\npathlib.Path("posted").write_text(os.environ["TIERS_JSON"])\n')
            artifacts = root / "artifacts"
            artifacts.mkdir()
            phone = [{"name": "tier1-smoke", "passed": 1, "failed": 0, "total": 1, "failed_flows": []}]
            (artifacts / "tier-results.json").write_text(json.dumps(phone))
            for nightly, tier, state in (("false", "tier1-smoke", "ok"), ("true", "", "ok"),
                                         ("false", "nightly", "failed"), ("true", "", "invalid"),
                                         ("true", "", "multiple"), ("true", "", "missing")):
                bad_report = state in ("missing", "invalid", "multiple")
                expected = phone.copy()
                for locale in ("en-GB", "en-US"):
                    name = f"wear-{locale}"
                    path = artifacts / f"{name}.json"
                    failed = state != "ok" and locale == "en-US"
                    failure = "MISSING_WEAR_RESULT" if bad_report else "08-simless-en-us.yaml"
                    row = dict(name=name, passed=int(not failed), failed=int(failed), total=1,
                               failed_flows=[failure] if failed else [])
                    if failed and state == "missing":
                        path.unlink(missing_ok=True)
                    elif failed and state == "multiple":
                        path.write_text(json.dumps([row]) + "\\n[]")
                    elif failed and state == "invalid":
                        path.write_text(json.dumps([{**row, "failed": 0}]))
                    else:
                        path.write_text(json.dumps([row]))
                    if nightly == "true" or tier == "nightly":
                        expected.append(row)
                result = subprocess.run(["bash", "-e", "-c", publish["run"]], cwd=root,
                                        env=dict(PATH=os.environ["PATH"], NIGHTLY=nightly, MANUAL_TIER=tier,
                                                 E2E_RESULT="success", COMMIT_MSG="offline", COMMIT_SHA="abc",
                                                 RUN_URL="offline"), capture_output=True, text=True)
                self.assertEqual(result.returncode, int(state != "ok"), result.stderr + result.stdout)
                self.assertEqual(json.loads((root / "posted").read_text()), expected)


class EmulatorDiagnostics(unittest.TestCase):
    def test_capture_runner_console_without_an_emulator(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = root / "emulator"
            fake.write_text("#!/bin/sh\necho started; echo crashed >&2\n")
            fake.chmod(0o755)
            options = STEPS["run-tier"]["with"]["emulator-options"]
            self.assertIn("-no-audio", options)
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


class Tier2Sharding(unittest.TestCase):
    def test_shard2_routing_and_publish_merge(self):
        pin = next(s for s in JOBS["skip-gate"]["steps"] if s.get("id") == "pin")
        self.assertIn("inputs.tier == 'tier2-features'", pin["if"])
        self.assertIn("inputs.flow_filter == ''", pin["if"])

        shard2 = JOBS["e2e-tier2-shard2"]
        self.assertEqual(shard2["needs"], ["skip-gate"])
        self.assertIn("inputs.tier == 'tier2-features'", shard2["if"])
        self.assertIn("inputs.flow_filter == ''", shard2["if"])
        self.assertIn("e2e-tier2-shard2", JOBS["publish"]["needs"])
        e2e_env = STEPS["run-tier"]["env"]
        self.assertIn("inputs.flow_filter == ''", e2e_env["TIER2_SHARD"])
        s2_steps = {s.get("id", s["name"]): s for s in shard2["steps"]}
        self.assertEqual(s2_steps["run-tier"]["env"]["TIER2_SHARD"], "2")
        self.assertEqual(s2_steps["run-tier"]["with"]["cores"], 4)
        self.assertEqual(s2_steps["clone"]["env"]["PINNED_SHA"], "${{ needs.skip-gate.outputs.source_sha }}")

        publish = next(s for s in JOBS["publish"]["steps"] if s["name"] == "Publish results to dashboard")

        def run_publish(s1_text, s2_text, s1_result="success", s2_result="success"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "src/ci").mkdir(parents=True)
                (root / "src/ci/publish-results.py").write_text(
                    "import os; open('posted', 'w').write(os.environ['TIERS_JSON'])\n"
                )
                (root / "artifacts").mkdir()
                if s1_text is not None:
                    (root / "artifacts/tier-results.json").write_text(s1_text)
                if s2_text is not None:
                    (root / "artifacts/tier-results-shard2.json").write_text(s2_text)
                res = subprocess.run(
                    ["bash", "-e", "-c", publish["run"]], cwd=root,
                    env=dict(PATH=os.environ["PATH"], NIGHTLY="false", MANUAL_TIER="tier2-features",
                             E2E_RESULT=s1_result, E2E_SHARD2_RESULT=s2_result,
                             COMMIT_MSG="offline", COMMIT_SHA="abc", RUN_URL="offline"),
                    capture_output=True, text=True,
                )
                posted = json.loads((root / "posted").read_text()) if (root / "posted").exists() else None
                return res.returncode, posted, res.stderr + res.stdout

        s1_ok = json.dumps([{"name": "tier2-features", "passed": 37, "failed": 0, "total": 37, "failed_flows": []}])
        s2_ok = json.dumps([{"name": "tier2-features", "passed": 36, "failed": 0, "total": 36, "failed_flows": []}])
        rc, posted, out = run_publish(s1_ok, s2_ok)
        self.assertEqual(rc, 0, out)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 73, "failed": 0, "total": 73, "failed_flows": []}])

        # Merge failures from both shards cleanly.
        s1_fail = json.dumps([{"name": "tier2-features", "passed": 36, "failed": 1, "total": 37, "failed_flows": ["a.yaml"]}])
        s2_fail = json.dumps([{"name": "tier2-features", "passed": 35, "failed": 1, "total": 36, "failed_flows": ["b.yaml"]}])
        rc, posted, out = run_publish(s1_fail, s2_fail, s1_result="failure", s2_result="failure")
        self.assertEqual(rc, 0, out)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 71, "failed": 2, "total": 73, "failed_flows": ["a.yaml", "b.yaml"]}])

        # Failed/cancelled shard with 0 recorded failures must record a synthetic failure and fail publish.
        rc, posted, _ = run_publish(s1_ok, s2_ok, s1_result="success", s2_result="cancelled")
        self.assertNotEqual(rc, 0)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 73, "failed": 1, "total": 74, "failed_flows": ["SHARD2_JOB_CANCELLED"]}])

        rc, posted, _ = run_publish(s1_fail, s2_ok, s1_result="failure", s2_result="failure")
        self.assertNotEqual(rc, 0)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 72, "failed": 2, "total": 74, "failed_flows": ["a.yaml", "SHARD2_JOB_FAILURE"]}])

        rc, posted, _ = run_publish(s1_ok, s2_ok, s1_result="failure", s2_result="success")
        self.assertNotEqual(rc, 0)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 73, "failed": 1, "total": 74, "failed_flows": ["SHARD1_JOB_FAILURE"]}])

        # Missing, empty, malformed, or inconsistent shard 2 must post MISSING_TIER2_SHARD_RESULT and fail publish.
        inconsistent = json.dumps([{"name": "tier2-features", "passed": 0, "failed": 0, "total": 36, "failed_flows": []}])
        negative = json.dumps([{"name": "tier2-features", "passed": -1, "failed": 2, "total": 1, "failed_flows": []}])
        for bad_s2 in (None, "", "[]", "{bad json", inconsistent, negative):
            rc, posted, _ = run_publish(s1_ok, bad_s2)
            self.assertNotEqual(rc, 0)
            self.assertEqual(posted, [{"name": "tier2-features", "passed": 0, "failed": 1, "total": 1, "failed_flows": ["MISSING_TIER2_SHARD_RESULT"]}])

        # Missing shard 1 must also fail publish.
        rc, posted, _ = run_publish(None, s2_ok)
        self.assertNotEqual(rc, 0)
        self.assertEqual(posted, [{"name": "tier2-features", "passed": 0, "failed": 1, "total": 1, "failed_flows": ["MISSING_TIER2_SHARD_RESULT"]}])

        # Filtered / non-sharded runs (shard 2 skipped) bypass merge.
        rc, posted, out = run_publish(s1_ok, None, s2_result="skipped")
        self.assertEqual(rc, 0, out)
        self.assertEqual(posted, json.loads(s1_ok))


if __name__ == "__main__":
    unittest.main()
