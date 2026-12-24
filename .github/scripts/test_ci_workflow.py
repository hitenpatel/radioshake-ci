"""Structure checks for ios-shared-validate.yml: sharding must keep the gate's contract.
Run: python3 -m unittest discover -s .github/scripts   (skipped when PyYAML is unavailable)"""
import json
import os
import re
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ios-shared-validate.yml")
VALIDATE_UNIT_STEP = "Run XCTest unit tests (no retry)"
SHARD_UI_STEP = "Run XCTest UI tests (shard)"
JVM_STEP = "Run JVM + Android + Wear regression tests"
RETRY_FLAGS = "-retry-tests-on-failure -test-iterations 2"
IPAD_GUARD = "steps.guard.outputs.has_ipad == 'true'"
SHARED_STEPS = [
    "Clone source from private host",
    "Set up JDK 21",
    "macOS preflight",
    "Install XcodeGen (pinned)",
    "Generate Xcode project",
    "Screenshot tour did not run in the public job",
    "Decompress evidence for the secret scan",
    "Secret scan of evidence artifacts",
    "Check out CI scripts (this repo, scripts only)",
]


@unittest.skipIf(yaml is None, "PyYAML not installed")
class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(WORKFLOW, encoding="utf-8") as fh:
            cls.wf = yaml.safe_load(fh)
        cls.jobs = cls.wf["jobs"]

    @staticmethod
    def steps(job):
        return {s["name"]: s for s in job["steps"] if "name" in s}

    def test_only_a_complete_run_can_have_a_job_named_validate(self):
        self.assertEqual(self.jobs["validate"]["name"],
                         "${{ inputs.intel_missing && (inputs.intel_job == 'combined' && 'validate-intel-combined' || 'validate-intel-partial') || 'validate' }}")
        for key, job in self.jobs.items():
            if key != "validate":
                self.assertNotEqual(job.get("name", key), "validate")
        capture = self.steps(self.jobs["validate"])["Audit capture probe in Release binary"]
        self.assertEqual(capture["env"]["CAPTURE_PROBE_SIM_ARCH"], "${{ env.SIM_ARCH }}")

    def test_simulator_signature_accepts_only_unsigned_intel_or_teamless_adhoc(self):
        command = self.steps(self.jobs["validate"])["Verify app has no distribution signature"]["run"]
        with tempfile.TemporaryDirectory() as root:
            command = re.sub(r'(?m)^APP=.*$', 'APP="' + root + '"', command)
            command = 'codesign() { echo "$MOCK_OUTPUT"; return "$MOCK_CODE"; }\n' + command
            unsigned = root + ": code object is not signed at all"
            adhoc = "Signature=adhoc\nTeamIdentifier=not set"
            for arch in ("x86_64", "arm64"):
                for out, code, ok in ((unsigned, 1, arch == "x86_64"), (unsigned, 0, False),
                                      (unsigned + "\nAuthority=Team", 1, False), ("unknown", 1, False),
                                      (adhoc, 0, True), (adhoc, 1, False), (adhoc + "\nAuthority=Team", 0, False),
                                      ("TeamIdentifier=Team\nSignature=adhoc", 0, False)):
                    with self.subTest(out=out, code=code, arch=arch):
                        proc = subprocess.run(["bash", "-c", command], capture_output=True, env={
                            **os.environ, "SIM_ARCH": arch, "MOCK_OUTPUT": out, "MOCK_CODE": str(code)})
                        self.assertEqual(proc.returncode == 0, ok)

    def test_validate_keeps_clone_first_and_release_checks(self):
        steps = self.jobs["validate"]["steps"]
        self.assertEqual(steps[0]["name"], "Clone source from private host")
        names = self.steps(self.jobs["validate"])
        for required in ["Audit Release binary for debug-only symbols (TASK-136 + TASK-137)",
                         "Build iOS app (Release, simulator, unsigned)",
                         "Build iOS app (Release, device, unsigned) (TASK-14)",
                         "Screenshot tour did not run in the public job",
                         "StoreKit storefront test ran and was not skipped",
                         "Contrast evidence tests ran and passed (A11y-2 ruling 19)",
                         "Secret scan of evidence artifacts", "Upload artifacts"]:
            self.assertIn(required, names)
        proof = next(st for st in self.jobs["validate"]["steps"]
                     if st.get("name") == "Contrast evidence tests ran and passed (A11y-2 ruling 19)")["run"]
        self.assertIn("check_ios_evidence_tests_ran.py --root src --log /tmp/ios-logs/xctest-unit.log", proof)
        self.assertIn("contrast-evidence.json exists but", proof)
        self.assertIn("OK — no debug-only", self.jobs["validate"]["steps"][
            [s.get("name") for s in steps].index("Audit Release binary for debug-only symbols (TASK-136 + TASK-137)")]["run"])

    def test_shared_steps_are_identical_in_validate_and_shards(self):
        v, s = self.steps(self.jobs["validate"]), self.steps(self.jobs["ui-shard"])
        for name in SHARED_STEPS:
            self.assertIn(name, v, name)
            self.assertIn(name, s, name)
            self.assertEqual(v[name], s[name], f"step {name!r} drifted between validate and ui-shard")

    def test_ipad_job_clone_and_scan_steps_match_ui_shard(self):
        s, i = self.steps(self.jobs["ui-shard"]), self.steps(self.jobs["ipad-ui"])
        for name in ("Clone source from private host", "Set up JDK 21", "macOS preflight",
                     "Install XcodeGen (pinned)", "Generate Xcode project",
                     "Check out CI scripts (this repo, scripts only)",
                     "Decompress evidence for the secret scan", "Secret scan of evidence artifacts",
                     "Screenshot tour did not run in the public job"):
            a, b = dict(s[name]), dict(i[name])
            if name != "Clone source from private host":
                self.assertEqual(b.pop("if"), IPAD_GUARD if not str(a.get("if", "")).startswith("always()")
                                 else "always() && " + IPAD_GUARD, name)
                a.pop("if", None)
            self.assertEqual(a, b, f"step {name!r} drifted between ui-shard and ipad-ui")

    def test_matrix_covers_every_shard_and_capacities(self):
        n = int(self.wf["env"]["UI_SHARDS"])
        caps = self.wf["env"]["UI_SHARD_CAPACITIES"].split(",")
        self.assertEqual(len(caps), n)
        self.assertEqual(self.jobs["ui-shard"]["strategy"]["matrix"]["shard"],
                         "${{ fromJSON(needs.resolve.outputs.ui_shards) }}")
        self.assertEqual(self.jobs["resolve"]["outputs"]["ui_shards"], "${{ steps.parts.outputs.ui_shards }}")
        strategy = self.jobs["ui-shard"]["strategy"]
        self.assertFalse(strategy["fail-fast"])
        self.assertEqual(strategy["matrix"]["part"], "${{ fromJSON(needs.resolve.outputs.ui_parts) }}")
        self.assertEqual(self.jobs["resolve"]["outputs"]["ui_parts"], "${{ steps.parts.outputs.ui_parts }}")
        job = self.jobs["ui-shard"]
        selector = self.steps(job)["Select this shard's UI test classes"]
        self.assertEqual(selector["env"]["PART"], "${{ matrix.part }}")
        self.assertEqual(selector["env"]["PARTS"], "${{ inputs.intel_missing && '4' || '1' }}")
        self.assertIn('--parts "$PARTS" --part "$PART"', selector["run"])
        suffix = "${{ inputs.intel_missing && format('-part-{0}', matrix.part) || '' }}"
        self.assertEqual(job['name'], 'ui-shard-${{ matrix.shard }}'+suffix)
        self.assertEqual(self.steps(job)["Upload artifacts"]["with"]["name"], 'ios-'+job['name']+'-evidence')

    def test_only_intel_single_shard_retry_can_request_parts(self):
        step = self.steps(self.jobs["resolve"])["Select UI parts"]
        self.assertEqual(step["id"], "parts")
        self.assertEqual(step["env"], {"INTEL": "${{ inputs.intel_missing }}", "SCOPE": "${{ inputs.intel_job }}",
                                       "REQUESTED": "${{ inputs.intel_parts }}"})
        def run(intel, scope, requested, wanted, shards=None):
            with tempfile.TemporaryDirectory() as d:
                out = os.path.join(d, "out")
                p = subprocess.run(["bash","-c",step["run"]],capture_output=True,text=True,
                                   env=dict(os.environ, GITHUB_OUTPUT=out, INTEL=intel, SCOPE=scope, REQUESTED=requested))
                if wanted is None:
                    self.assertNotEqual(p.returncode, 0)
                    self.assertFalse(os.path.exists(out))
                else:
                    self.assertEqual(p.returncode, 0, p.stderr)
                    with open(out) as f:
                        output = dict(line.strip().split("=", 1) for line in f)
                    self.assertEqual(json.loads(output["ui_parts"]), wanted)
                    self.assertEqual(json.loads(output["ui_shards"]), shards if shards is not None
                                     else list(range(int(self.wf["env"]["UI_SHARDS"]))))
        run("", "", "", [0])
        run("false", "all", "", [0])
        run("true", "combined", "", [0,1,2,3])
        run("true", "all", "", [0,1,2,3], [2])
        for shard in range(3):
            scope = f"ui-shard-{shard}"
            run("true", scope, "", [0,1,2,3], [shard])
            run("true", scope, "1,3", [1,3], [shard])
            run("true", scope, "0", [0], [shard])
            run("false", scope, "0", None)
            run("false", scope, "", [0])
        for scope in ["combined", "all", "validate", "ipad-ui", "ui-shard-3", "ui-shard-0,1"]:
            run("true", scope, "2", None)
        for bad in ("0,0", "3,", "0,,1", "-1", "4", "2 3", "1;exit", "3\n"):
            run("true", "ui-shard-2", bad, None)

    def test_report_status_needs_every_test_job_and_requires_all_success(self):
        rs = self.jobs["report-status"]
        self.assertEqual(sorted(rs["needs"]), ["ipad-ui", "jvm-regression", "resolve", "ui-shard", "validate"])
        self.assertEqual(rs["if"], "always() && (!inputs.intel_missing || (inputs.intel_job == 'combined' && needs.resolve.result == 'success'))")
        run = self.steps(rs)["Post status to Forgejo"]["run"]
        self.assertIn('[ "$VALIDATE_RESULT" = "success" ] && [ "$SHARDS_RESULT" = "success" ] && [ "$IPAD_RESULT" = "success" ] && [ "$JVM_RESULT" = "success" ]', run)
        self.assertEqual(self.steps(rs)["Post status to Forgejo"]["env"]["IPAD_RESULT"], "${{ needs.ipad-ui.result }}")
        self.assertEqual(self.steps(rs)["Post status to Forgejo"]["env"]["JVM_RESULT"], "${{ needs.jvm-regression.result }}")

    def test_every_job_clones_the_pinned_commit(self):
        for job in ("validate", "jvm-regression", "ui-shard", "ipad-ui"):
            env = self.steps(self.jobs[job])["Clone source from private host"]["env"]
            self.assertTrue(env["EXPECTED_SHA"].startswith("${{ needs.resolve.outputs.sha"), job)
            self.assertIn("resolve", self.jobs[job]["needs"])

    def test_intel_ax_boot_retry_never_restarts_an_executed_test(self):
        from pathlib import Path
        step = self.steps(self.jobs["ui-shard"])[SHARD_UI_STEP]
        self.assertEqual(step["env"]["INTEL"], "${{ inputs.intel_missing }}")

        def run(reason, *, intel="true", first="", code=65, second=0, retry=False):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root/"ui-shard-args.txt").write_text("-only-testing:RadioShakeUITests/BrowseUITests\n")
                (root/"failure").write_text(
                    first + "Testing failed:\n\tRadioShakeUITests-Runner (12) encountered an error "
                    "(The test runner failed to initialize for UI testing. (Underlying Error: " + reason +
                    "))\n\n** TEST FAILED **\n\nTesting started\n")
                stub = root/"xcodebuild"
                stub.write_text("""#!/bin/bash
echo "$*" >> calls
mkdir ios-app-test-shard-2.xcresult || exit 42
if [[ -e repeated ]]; then echo final; exit "$SECOND"; fi
touch repeated
cat failure
exit "$CODE"
""")
                stub.chmod(0o700)
                command = step["run"].replace("/tmp/", tmp+"/")
                env = dict(os.environ, PATH=tmp+":"+os.environ["PATH"], SHARD="2", SIM_OS="26.5",
                           INTEL=intel, RUNNER_TEMP=tmp, GITHUB_WORKSPACE=tmp, CODE=str(code), SECOND=str(second))
                (root/"ci").symlink_to(ROOT)
                proc = subprocess.run(["bash", "-c", command], cwd=tmp, env=env, capture_output=True, text=True)
                calls = (root/"calls").read_text().splitlines()
                self.assertIn("-only-testing:RadioShakeUITests/BrowseUITests", calls[0])
                self.assertEqual(calls, [calls[0]]*(2 if retry else 1), proc.stderr)
                self.assertEqual(proc.returncode == 0, retry and second == 0, proc.stderr)
                if retry:
                    self.assertIn(reason, (root/"ios-logs/xctest-startup.log").read_text())
                    self.assertEqual((root/"ios-logs/xctest.log").read_text(), "final\n")

        ax = "Timed out waiting for AX loaded notification"
        run(ax, retry=True)
        run("Timed out while loading Accessibility.", retry=True)
        run(ax, retry=True, second=65)
        run(ax, intel="false")
        run(ax, code=1)
        run("Some other failure")
        run(ax, first="Test Case '-[RadioShakeUITests.BrowseUITests test_a]' started.\n")
        run(ax, first="Test suite 'BrowseUITests' started on 'iPhone 17'\n")
        run(ax, first="error: other build failure\n")

    def test_shard_logs_and_uploads_are_scoped(self):
        shard = self.jobs["ui-shard"]
        paths = shard["env"]["EVIDENCE_PATHS"].splitlines()
        self.assertEqual(paths, ["/tmp/ios-logs/", "/tmp/ios-app-test-shard-${{ matrix.shard }}.xcresult"])
        run = self.steps(shard)["Run XCTest UI tests (shard)"]["run"]
        self.assertIn("-skip-testing:RadioShakeUITests/ScreenshotTourUITests", run)
        self.assertIn("tee /tmp/ios-logs/xctest.log", run)
        self.assertNotIn("-only-testing:RadioShakeTests", run)
        unit_run = self.steps(self.jobs["validate"])[VALIDATE_UNIT_STEP]["run"]
        self.assertIn("-only-testing:RadioShakeTests", unit_run)
        self.assertNotIn("-only-testing:RadioShakeUITests", unit_run)

    GUARD = "Screenshot tour did not run in the public job"

    def test_only_ui_test_invocations_retry(self):
        self.assertIn(RETRY_FLAGS, self.steps(self.jobs["ui-shard"])[SHARD_UI_STEP]["run"])
        unit = self.steps(self.jobs["validate"])[VALIDATE_UNIT_STEP]["run"]
        self.assertNotIn("-retry-tests-on-failure", unit)
        self.assertNotIn("-test-iterations", unit)
        # No other xcodebuild test invocation may carry retry flags.
        for name, step in self.steps(self.jobs["validate"]).items():
            self.assertNotIn("-retry-tests-on-failure", step.get("run", ""), name)

    def test_validate_runs_no_ui_tests(self):
        for name, step in self.steps(self.jobs["validate"]).items():
            run = step.get("run", "")
            self.assertNotIn("shard_ui_tests.py", run, name)
            self.assertNotIn("check_shard_ran.py", run, name)
            self.assertNotIn("-only-testing:RadioShakeUITests", run, name)
            if re.search(r"xcodebuild test\b", run):
                self.assertEqual(name, VALIDATE_UNIT_STEP)

    def test_manual_intel_combined_requires_a_pin_and_does_not_change_the_release_gate(self):
        option = self.wf.get("on", self.wf.get(True))["workflow_dispatch"]["inputs"]["intel_missing"]
        self.assertEqual(option["type"], "boolean")
        self.assertIs(option["default"], False)
        self.assertEqual(self.jobs["jvm-regression"]["if"], "${{ !inputs.intel_missing || inputs.intel_job == 'combined' }}")
        pin = self.steps(self.jobs["resolve"])["Resolve the commit every job validates"]
        self.assertEqual(pin["env"]["INTEL_COMBINED"], "${{ inputs.intel_missing && inputs.intel_job == 'combined' }}")
        for sha, code in (("", 1), ("deadbeef", 1), ("a"*40, 0)):
            with tempfile.TemporaryDirectory() as d:
                result = subprocess.run(["bash","-c",pin["run"]], env=dict(os.environ, HOST="", TOKEN="", REF="main", EXPECTED_SHA=sha, INTEL_COMBINED="true", GITHUB_OUTPUT=os.path.join(d,"out")), capture_output=True)
                self.assertEqual(result.returncode, code)
        step = self.steps(self.jobs["report-status"])["Post status to Forgejo"]
        self.assertEqual(step["env"]["STATUS_CONTEXT"], "${{ inputs.intel_missing && 'github/ios-validate-intel' || 'github/ios-validate' }}")
        self.assertIn('$STATUS_CONTEXT', step['run'])
        for name in ("ui-shard", "validate", "ipad-ui"):
            job = self.jobs[name]
            self.assertEqual(job["runs-on"], "${{ inputs.intel_missing && 'macos-26-intel' || 'macos-26' }}")
            self.assertIn('if [ "$ARCH" != "$SIM_ARCH" ]', self.steps(job)["macOS preflight"]["run"])
        for name, intel, arm in (("SIM_ARCH", "x86_64", "arm64"), ("SIM_TARGET", "iosX64", "iosSimulatorArm64"),
                                 ("SIM_SUFFIX", "IosX64", "IosSimulatorArm64"), ("SIM_EXCLUDE", "arm64", "x86_64")):
            self.assertEqual(self.wf["env"][name], "${{ inputs.intel_missing && '" + intel + "' || '" + arm + "' }}")
        commands = "\n".join(s.get("run", "") for s in self.jobs["validate"]["steps"])
        for part in ('linkDebugFramework${SIM_SUFFIX}', 'linkReleaseFramework${SIM_SUFFIX}',
                     ':shared:${SIM_TARGET}Test', 'ios_intel_policy.py --list-tasks', '${SIM_TARGET}ReleasePolicyTest',
                     'iosSimulatorArm64ReleasePolicyTest', 'ios_intel_policy.py\n',
                     '-target "${SIM_ARCH}-apple-ios17.0-simulator"', 'ARCHS="$SIM_ARCH"', 'EXCLUDED_ARCHS="$SIM_EXCLUDE"'):
            self.assertIn(part, commands)

    def test_only_a_manual_intel_run_can_select_a_single_failed_job(self):
        scope = self.wf.get("on", self.wf.get(True))["workflow_dispatch"]["inputs"]["intel_job"]
        self.assertEqual(scope["type"], "choice")
        self.assertEqual(scope["options"], ["all", "validate", "ipad-ui", "ui-shard-0", "ui-shard-1", "ui-shard-2", "combined"])
        self.assertEqual(scope["default"], "all")
        for job, label in [("validate","validate"), ("ipad-ui","ipad-ui")]:
            self.assertEqual(self.jobs[job]["if"],
                             "${{ !inputs.intel_missing || inputs.intel_job == 'all' || inputs.intel_job == 'combined' || inputs.intel_job == '" + label + "' }}")
        self.assertEqual(self.jobs["ui-shard"]["if"],
                         "${{ !inputs.intel_missing || inputs.intel_job == 'all' || inputs.intel_job == 'combined' || startsWith(inputs.intel_job, 'ui-shard-') }}")
        self.assertEqual(self.jobs["ipad-ui"]["timeout-minutes"], "${{ inputs.intel_missing && 180 || 120 }}")

    def test_mac_jobs_fit_the_account_limit_of_five(self):
        macs = [name for name, job in self.jobs.items() if "macos-" in job["runs-on"]]
        self.assertCountEqual(macs, ["validate", "ui-shard", "ipad-ui"])
        limit = self.jobs["ui-shard"]["strategy"]["max-parallel"]
        self.assertEqual(limit, "${{ inputs.intel_missing && startsWith(inputs.intel_job, 'ui-shard-') && 4 || 3 }}")
        retry, normal = map(int, re.search(r"&& (\d+) \|\| (\d+)", limit).groups())
        self.assertLessEqual(len(macs) - 1 + normal, 5)
        self.assertLessEqual(retry, 5)

    def test_regression_suite_runs_on_linux_only_and_holds_no_token_after_the_clone(self):
        job = self.jobs["jvm-regression"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertNotIn(JVM_STEP, self.steps(self.jobs["validate"]))
        run = self.steps(job)[JVM_STEP]["run"]
        for task in (":shared:jvmTest", ":shared:testDebugUnitTest", ":shared:testReleaseUnitTest",
                     ":app:testDebugUnitTest", ":wear:testDebugUnitTest",
                     ":shared:verifyCommonMainRadioShakeDatabaseMigration"):
            self.assertIn(task, run)
        self.assertEqual(job["steps"][0], self.steps(self.jobs["ui-shard"])["Clone source from private host"])
        for st in job["steps"]:
            self.assertNotIn("if", st)
            self.assertNotIn("continue-on-error", st)
        for st in job["steps"][1:]:
            self.assertNotIn("secrets.", yaml.safe_dump(st), st["name"])

    def test_unit_log_and_bundle_are_kept_and_storefront_reads_unit_log(self):
        unit = self.steps(self.jobs["validate"])[VALIDATE_UNIT_STEP]["run"]
        self.assertIn("tee /tmp/ios-logs/xctest-unit.log", unit)
        self.assertIn("/tmp/ios-app-unit-test.xcresult", self.wf["jobs"]["validate"]["env"]["EVIDENCE_PATHS"])
        sk = self.steps(self.jobs["validate"])["StoreKit storefront test ran and was not skipped"]["run"]
        self.assertIn("LOG=/tmp/ios-logs/xctest-unit.log", sk)

    def test_guards_scan_every_xctest_log(self):
        for job in ("validate", "ui-shard"):
            self.assertIn("/tmp/ios-logs/xctest*.log", self.steps(self.jobs[job])[self.GUARD]["run"], job)

    def test_shards_report_retried_tests_without_gating_on_success(self):
        step = self.steps(self.jobs["ui-shard"])["Report UI tests that needed a retry"]
        self.assertEqual(step["if"], "always()")
        self.assertIn("report_flaky_tests.py --log /tmp/ios-logs/xctest.log", step["run"])
        self.assertNotIn("continue-on-error", step)

    def test_shards_check_that_every_selected_class_ran(self):
        run = self.steps(self.jobs["ui-shard"])["Every selected UI test class ran"]["run"]
        self.assertIn("check_shard_ran.py --args /tmp/ui-shard-args.txt --log /tmp/ios-logs/xctest.log", run)

    def test_shards_skip_the_store_screenshot_class(self):
        run = self.steps(self.jobs["ui-shard"])[SHARD_UI_STEP]["run"]
        self.assertIn("-skip-testing:RadioShakeUITests/ScreenshotTourUITests", run)
        self.assertIn("-skip-testing:RadioShakeUITests/StoreScreenshotsUITests", run)

    def test_both_guards_fail_if_the_store_class_ran(self):
        for job in ("validate", "ui-shard"):
            run = self.steps(self.jobs[job])[self.GUARD]["run"]
            self.assertIn("ScreenshotTourUITests", run, job)
            self.assertRegex(run, r"grep -qE .*StoreScreenshotsUITests", job)
            self.assertIn("StoreScreenshotsUITests ran in the public job", run, job)
            self.assertIn("exit 1", run, job)


@unittest.skipIf(yaml is None, "PyYAML not installed")
class A11yGateWorkflowTests(unittest.TestCase):
    """A11y-1: per-screen accessibility audit gate wiring."""

    @classmethod
    def setUpClass(cls):
        with open(WORKFLOW, encoding="utf-8") as fh:
            cls.wf = yaml.safe_load(fh)
        cls.jobs = cls.wf["jobs"]
        cls.steps = {s["name"]: s for s in cls.jobs["validate"]["steps"] if "name" in s}
        cls.order = [s.get("name") for s in cls.jobs["validate"]["steps"]]
        cls.step = cls.steps.get("iOS accessibility source checks (A11y)")

    def test_a11y_step_follows_privacy_step_and_is_guarded(self):
        self.assertIsNotNone(self.step)
        self.assertEqual(self.order.index("iOS accessibility source checks (A11y)"),
                         self.order.index("iOS privacy source checks (TASK-14)") + 1)
        self.assertEqual(self.step["working-directory"], "src")
        run = self.step["run"]
        self.assertIn('if [ ! -f scripts/check_ios_a11y_inventory.py ]; then', run)
        self.assertLess(run.index("scripts/check_ios_a11y_inventory.py ]"), run.index("python3 "))
        self.assertIn("scripts/check_ios_a11y_sources.py ios/App ios/a11y/sources-allow.json ios/a11y/inventory.json", run)
        self.assertIn('"${BASE_ARGS[@]}"', run)

    def test_base_args_are_only_added_conditionally_and_empty_array_safe(self):
        run = self.step["run"]
        self.assertIn("BASE_ARGS=()", run)
        for flag, f in (("--base-inventory", "inventory.json"), ("--base-exclusions", "exclusions.swift")):
            self.assertEqual(run.count(flag), 1, flag)
            line = [l for l in run.splitlines() if flag in l][0]
            self.assertIn("BASE_ARGS+=(", line)
            self.assertTrue(line.strip().startswith("if [ -f"), flag)
            self.assertIn(f, line)
        self.assertIn('${BASE_ARGS[@]+"${BASE_ARGS[@]}"}', run)
        self.assertNotIn('"${BASE_ARGS[@]}"', run.replace('${BASE_ARGS[@]+"${BASE_ARGS[@]}"}', ""))

    def test_clone_token_never_reaches_a_step_that_runs_branch_code(self):
        allowed = {"Clone source from private host", "Fetch A11y base files from main",
                   "Secret scan of evidence artifacts"}
        for st in self.jobs["validate"]["steps"]:
            if "secrets.FORGEJO_CLONE_TOKEN" in yaml.safe_dump(st):
                self.assertIn(st.get("name"), allowed, st.get("name"))
        self.assertNotIn("env", self.step)

    def test_base_fetch_step_runs_early_and_runs_only_git(self):
        name = "Fetch A11y base files from main"
        self.assertIn(name, self.steps)
        idx = self.order.index(name)
        self.assertEqual(idx, self.order.index("Clone source from private host") + 1)
        for i, st in enumerate(self.jobs["validate"]["steps"]):
            if str(st.get("working-directory", "")).startswith("src") or "python3" in st.get("run", "") \
                    or "scripts/" in st.get("run", ""):
                self.assertGreater(i, idx, st.get("name"))
        run = self.steps[name]["run"]
        self.assertNotIn("scripts/", run)
        self.assertNotIn("python3", run)
        self.assertIn("GIT_CONFIG_GLOBAL=/dev/null", run)
        self.assertIn("GIT_CONFIG_NOSYSTEM=1", run)
        self.assertIn("a11y-base", run)
        self.assertEqual(set(self.steps[name]["env"]), {"HOST", "TOKEN"})

    def _run_fetch_step(self, fetch_ok, main_has_files, show_ok=True):
        """Run the fetch step's script with a fake git; returns (exit code, files left in a11y-base)."""
        run = self.steps["Fetch A11y base files from main"]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            fake = os.path.join(bindir, "git")
            with open(fake, "w") as fh:
                fh.write(
                    "#!/bin/bash\n"
                    'if [ "$1" = init ]; then mkdir -p "${@: -1}"; exit 0; fi\n'
                    'case "$*" in\n'
                    '  *" fetch "*) [ "$FAKE_FETCH_OK" = 1 ]; exit $?;;\n'
                    '  *cat-file*) [ "$FAKE_HAS" = 1 ]; exit $?;;\n'
                    '  *" show "*) [ "$FAKE_SHOW_OK" = 1 ] || exit 1; echo content; exit 0;;\n'
                    "esac\nexit 0\n")
            os.chmod(fake, 0o755)
            env = {"PATH": bindir + ":/usr/bin:/bin", "RUNNER_TEMP": tmp, "HOST": "h", "TOKEN": "t",
                   "FAKE_FETCH_OK": "1" if fetch_ok else "0", "FAKE_HAS": "1" if main_has_files else "0",
                   "FAKE_SHOW_OK": "1" if show_ok else "0"}
            r = subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True)
            base = os.path.join(tmp, "a11y-base")
            return r.returncode, sorted(os.listdir(base))

    def test_fetch_step_marks_success_only_when_main_was_fetched_and_read(self):
        self.assertEqual(self._run_fetch_step(True, True), (0, ["exclusions.swift", "fetched", "inventory.json"]))
        # main fetched but predates A11y-1: legitimate, marker without files
        self.assertEqual(self._run_fetch_step(True, False), (0, ["fetched"]))
        # fetch failed: no marker
        self.assertEqual(self._run_fetch_step(False, True), (0, []))
        # main has the files but they cannot be read: no marker
        self.assertNotIn("fetched", self._run_fetch_step(True, True, show_ok=False)[1])

    def _guard_prefix(self):
        run = self.step["run"]
        return "set -euo pipefail\n" + run[run.index("if [ -f ios/a11y/inventory.json ]"):run.index("BASE_ARGS=()")]

    def _run_guard(self, has_inventory, marker):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "src", "scripts"))
            os.makedirs(os.path.join(tmp, "src", "ios", "a11y"))
            os.makedirs(os.path.join(tmp, "base"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "a11y-base"))
            open(os.path.join(tmp, "src", "scripts", "check_ios_a11y_inventory.py"), "w").close()
            if has_inventory:
                open(os.path.join(tmp, "src", "ios", "a11y", "inventory.json"), "w").close()
            if marker:
                open(os.path.join(tmp, "a11y-base", "fetched"), "w").close()
            script = self._guard_prefix() + 'echo GUARD_PASSED\n'
            r = subprocess.run(["bash", "-c", script], cwd=os.path.join(tmp, "src"),
                               env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": tmp}, capture_output=True, text=True)
            return r

    def test_check_step_errors_when_the_base_fetch_failed(self):
        r = self._run_guard(has_inventory=True, marker=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("GUARD_PASSED", r.stdout)
        self.assertIn("::error::", r.stdout)

    def test_check_step_proceeds_when_fetched_or_when_source_has_no_inventory(self):
        self.assertIn("GUARD_PASSED", self._run_guard(has_inventory=True, marker=True).stdout)
        self.assertIn("GUARD_PASSED", self._run_guard(has_inventory=False, marker=False).stdout)

    def test_release_deny_list_has_the_new_flags(self):
        run = self.steps["Audit Release binary for debug-only symbols (TASK-136 + TASK-137)"]["run"]
        deny = re.search(r"DENY='([^']*)'", run).group(1)
        for flag in ("RSForceIncreaseContrast", "RSForceBoldText", "RSForceColorScheme", "a11y-trait-probe",
                     "RSRequestSecondWindow", "now-playing-layout"):
            self.assertIn(flag, deny.split("|"))

    def test_a11y_step_also_runs_the_baseline_from_log_tests_when_present(self):
        run = self.step["run"]
        line = [l for l in run.splitlines() if "test_a11y_baseline_from_log.py" in l]
        self.assertEqual(len(line), 1)
        self.assertTrue(line[0].strip().startswith("if [ -f scripts/test_a11y_baseline_from_log.py ]; then"))
        self.assertIn("python3 -m unittest scripts/test_a11y_baseline_from_log.py", line[0])

    def test_validate_no_longer_carries_the_audit_matrix(self):
        on = self.wf.get("on", self.wf.get(True))
        self.assertNotIn("a11y_matrix", on["workflow_dispatch"]["inputs"])
        self.assertNotIn("a11y_matrix", self.jobs["resolve"]["outputs"])
        self.assertNotIn("a11y-full", self.jobs)
        text = open(WORKFLOW, encoding="utf-8").read()
        for gone in ("a11y_matrix", "A11Y_MATRIX", "a11y-full", "TEST_RUNNER_RS_A11Y_MATRIX"):
            self.assertNotIn(gone, text)


AUDIT_WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ios-a11y-audit.yml")


@unittest.skipIf(yaml is None, "PyYAML not installed")
class A11yAuditWorkflowTests(unittest.TestCase):
    """Nightly / weekly / manual per-screen accessibility audit workflow."""

    @classmethod
    def setUpClass(cls):
        with open(AUDIT_WORKFLOW, encoding="utf-8") as fh:
            cls.text = fh.read()
        cls.wf = yaml.safe_load(cls.text)
        cls.on = cls.wf.get("on", cls.wf.get(True))
        cls.jobs = cls.wf["jobs"]
        cls.resolve = {s.get("id") or s.get("name"): s for s in cls.jobs["resolve"]["steps"]}
        cls.audit = cls.jobs["audit"]
        cls.asteps = {s["name"]: s for s in cls.audit["steps"] if "name" in s}
        cls.aorder = [s.get("name") for s in cls.audit["steps"]]

    def test_schedules_and_dispatch_inputs(self):
        crons = [c["cron"] for c in self.on["schedule"]]
        self.assertEqual(sorted(crons), ["17 5 * * 0", "41 1 * * *"])
        inp = self.on["workflow_dispatch"]["inputs"]
        self.assertEqual(set(inp), {"ref", "sha", "matrix"})
        self.assertEqual(inp["ref"]["default"], "main")
        self.assertEqual(inp["matrix"]["type"], "choice")
        self.assertEqual(inp["matrix"]["options"], ["gate", "full", "ipad"])
        self.assertEqual(inp["matrix"]["default"], "gate")

    def test_each_audit_class_runs_under_the_hang_watch(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        start = run.index("ios_hang_watch.py")
        test = run.index("xcodebuild test-without-building")
        stop = run.index("touch /tmp/ios-hang-watch.stop")
        self.assertLess(start, test)
        self.assertLess(test, stop)
        self.assertIn("--start-at-end", run)
        self.assertIn('/Devices/$UDID/', run)
        self.assertIn('kill -KILL "$WATCH_PID"', run)
        # The deadline check still reads xcodebuild's own exit code.
        self.assertLess(run.index("RC=${PIPESTATUS[0]}"), stop)

    def test_concurrency_keyed_on_the_resolved_ref_without_cancelling(self):
        c = self.wf["concurrency"]
        self.assertTrue(c["group"].startswith("ios-a11y-audit-"))
        self.assertIn("inputs.matrix || github.event.schedule", c["group"])
        self.assertIs(c["cancel-in-progress"], False)

    def test_resolve_reads_inputs_through_env_and_validates_them(self):
        st = [s for s in self.jobs["resolve"]["steps"] if s.get("id") == "resolve"][0]
        run = st["run"]
        self.assertNotIn("${{", run)
        self.assertIn("github.event.schedule", yaml.safe_dump(st["env"]))
        self.assertIn("'^(gate|full|ipad)$'", run)
        self.assertRegex(run, r"ref must match")
        self.assertIn("17 5 * * 0", yaml.safe_dump(st["env"]) + run)
        for out in ("ref", "sha", "matrix", "passes", "device", "context"):
            self.assertIn(out, self.jobs["resolve"]["outputs"], out)

    def test_pass_lists_and_devices_per_matrix(self):
        run = [s for s in self.jobs["resolve"]["steps"] if s.get("id") == "resolve"][0]["run"]
        self.assertIn('["defaultLight","ax5DarkBold"]', run)
        self.assertIn('["defaultDark","ax5Light","contrastLight","contrastDark","xSmallLight"]', run)
        self.assertIn(
            '["ipadDefaultLight","ipadAx5DarkBold","ipadLandscapeDefaultLight","ipadLandscapeAx5DarkBold"]',
            run,
        )
        self.assertIn("iPhone SE (3rd generation)", run)
        self.assertIn("iPhone 17", run)
        self.assertIn("iPad Pro 13-inch (M5)", run)
        for ctx in ("ios-a11y-nightly", "ios-a11y-weekly", "ios-a11y", "ios-a11y-ipad"):
            self.assertIn(ctx, run)

    def test_audit_job_shape(self):
        self.assertEqual(self.audit["runs-on"], "macos-26")
        self.assertEqual(self.audit["timeout-minutes"], 240)
        self.assertEqual(self.audit["outputs"]["present"], "${{ steps.classes.outputs.present }}")
        self.assertEqual(self.audit["outputs"]["ipad_screens"], "${{ steps.classes.outputs.ipad_screens }}")
        st = self.audit["strategy"]
        self.assertEqual(st["max-parallel"], 2)
        self.assertIs(st["fail-fast"], False)
        self.assertIn("needs.resolve.outputs.passes", st["matrix"]["pass"])
        self.assertIn("fromJSON", st["matrix"]["pass"])

    def test_audit_classes_are_found_right_after_the_clone_and_gate_the_build(self):
        """A source ref without audit classes (main before A11y-1 merges, or pre-iPad refs) must not spend a macOS build."""
        find = "Find audit classes in the source"
        self.assertIn(find, self.asteps)
        self.assertEqual(self.aorder.index("Check out CI scripts (this repo, scripts only)"),
                         self.aorder.index("Clone source from private host") + 1)
        self.assertEqual(self.aorder.index(find),
                         self.aorder.index("Check out CI scripts (this repo, scripts only)") + 1)
        step = self.asteps[find]
        self.assertEqual(step.get("id"), "classes")
        self.assertNotIn("secrets.", yaml.safe_dump(step), "the discovery step holds no secrets")
        self.assertEqual(set(step.get("env", {})), {"MATRIX", "PASS"})
        self.assertIn("python3 -I ci/.github/scripts/a11y_audit.py check-classes", step["run"])
        gated = ["Set up JDK 21", "macOS preflight", "Install XcodeGen (pinned)",
                 "Assemble shared Debug XCFramework and point symlink at it", "Generate Xcode project",
                 "Boot simulator", "Run accessibility audit passes", "Verify every selected audit test ran"]
        for name in gated:
            self.assertIn("steps.classes.outputs.present == 'true'", str(self.asteps[name].get("if", "")), name)

    def test_test_step_selects_methods_per_audit_class_without_retries(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        self.assertIn('python3 -I "$GITHUB_WORKSPACE/ci/.github/scripts/a11y_audit.py" select-tests', run)
        self.assertNotIn("-retry-tests-on-failure", self.text)
        self.assertNotIn("-test-iterations", self.text)
        self.assertEqual(run.count("TEST_RUNNER_RS_A11Y_MATRIX=full"), 1)
        self.assertEqual(run.count("TEST_RUNNER_RS_A11Y_MATRIX=ipad"), 1)
        self.assertRegex(run, r'if \[ "\$MATRIX" = "full" \]; then\s+export TEST_RUNNER_RS_A11Y_MATRIX=full')
        self.assertRegex(run, r'elif \[ "\$MATRIX" = "ipad" \]; then\s+export TEST_RUNNER_RS_A11Y_MATRIX=ipad')
        self.assertIn("A11yAudit", run)

    def test_each_audit_class_runs_alone_on_a_rebooted_simulator(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        self.assertIn("xcodebuild build-for-testing", run)
        self.assertIn("xcodebuild test-without-building", run)
        self.assertNotRegex(run, r"xcodebuild test \\")
        loop = run[run.index('for ARG in "${ONLY[@]}"'):]
        self.assertLess(loop.index('xcrun simctl shutdown "$UDID"'), loop.index("xcodebuild test-without-building"))
        self.assertIn('xcrun simctl bootstatus "$UDID" -b', loop)
        self.assertIn('"$ARG"', loop)
        self.assertIn("tee -a /tmp/ios-logs/xctest.log", loop)
        self.assertIn('xcrun xcresulttool merge "${BUNDLES[@]}" --output-path "/tmp/ios-a11y-${PASS}.xcresult"', run)
        self.assertIn('exit "$STATUS"', run)

    SWIFT_VARIANTS = {
        "A11yAuditPlainUITests": "final class A11yAuditPlainUITests: XCTestCase { func testGateDefaultLight() {} }",
        "A11yAuditAttrUITests": "@MainActor final class A11yAuditAttrUITests: XCTestCase { func testGateDefaultLight() {} }",
        "A11yAuditTwoAttrUITests": "  @available(iOS 17, *) @MainActor final class A11yAuditTwoAttrUITests: XCTestCase { func testGateDefaultLight() {} }",
    }

    def _discovery(self, files, inventory, matrix="gate", pass_name="defaultLight"):
        """Run the 'classes' step in a scratch tree; returns (exit code, GITHUB_OUTPUT text, stdout)."""
        run = self.asteps["Find audit classes in the source"]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            os.symlink(ROOT, os.path.join(tmp, "ci"))
            d = os.path.join(tmp, "src", "ios", "UITests", "RadioShakeUITests", "A11y")
            os.makedirs(d)
            for name, body in files.items():
                with open(os.path.join(d, name), "w") as fh:
                    fh.write(body + "\n")
            if inventory is not None and inventory is not False:
                os.makedirs(os.path.join(tmp, "src", "ios", "a11y"))
                with open(os.path.join(tmp, "src", "ios", "a11y", "inventory.json"), "w") as fh:
                    if isinstance(inventory, dict):
                        json.dump(inventory, fh)
                    else:
                        fh.write("{}")
            out = os.path.join(tmp, "out")
            r = subprocess.run(
                ["bash", "-c", run],
                cwd=tmp,
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "GITHUB_OUTPUT": out,
                    "MATRIX": matrix,
                    "PASS": pass_name,
                },
            )
            text = open(out).read() if os.path.exists(out) else ""
            return r.returncode, text, r.stdout

    def test_discovery_finds_classes_with_attributes_before_final_class(self):
        for cls, line in self.SWIFT_VARIANTS.items():
            code, out, _ = self._discovery({f"{cls}.swift": line}, inventory=True)
            self.assertEqual((code, out.strip()), (0, "present=true"), cls)

    def test_discovery_ignores_commented_declarations_and_other_classes(self):
        files = {
            "A11yAuditCommentedUITests.swift": "// final class A11yAuditCommentedUITests { func testGateDefaultLight() {} }",
            "A11yAuditOtherUITests.swift": "final class Helper { func testGateDefaultLight() {} }",
            "A11yAuditBlockUITests.swift": "/* final class A11yAuditBlockUITests {\n func testGateDefaultLight() {} */",
        }
        self.assertEqual(self._discovery(files, inventory=False)[:2], (0, "present=false\n"))

    def test_gate_discovery_keeps_a_class_that_lost_its_method(self):
        # Review 2026-12-20: a class without the pass method still counts, so the run selects it and the
        # ran-check fails instead of the class dropping out silently.
        files = {"A11yAuditNoMethodUITests.swift": "final class A11yAuditNoMethodUITests: XCTestCase {}"}
        self.assertEqual(self._discovery(files, inventory=True)[:2], (0, "present=true\n"))

    def test_ipad_discovery_fails_on_a_malformed_inventory_without_ipad_methods(self):
        files = {"A11yAuditPlainUITests.swift": self.SWIFT_VARIANTS["A11yAuditPlainUITests"]}
        run = self.asteps["Find audit classes in the source"]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            os.symlink(ROOT, os.path.join(tmp, "ci"))
            d = os.path.join(tmp, "src", "ios", "UITests", "RadioShakeUITests", "A11y")
            os.makedirs(d)
            with open(os.path.join(d, "A11yAuditPlainUITests.swift"), "w") as fh:
                fh.write(files["A11yAuditPlainUITests.swift"] + "\n")
            os.makedirs(os.path.join(tmp, "src", "ios", "a11y"))
            with open(os.path.join(tmp, "src", "ios", "a11y", "inventory.json"), "w") as fh:
                fh.write("{not json")
            out = os.path.join(tmp, "out")
            r = subprocess.run(["bash", "-c", run], cwd=tmp, capture_output=True, text=True,
                               env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": out, "MATRIX": "ipad",
                                    "PASS": "ipadDefaultLight"})
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("::error::", r.stdout)
            self.assertFalse(os.path.exists(out) and "present=" in open(out).read())

    def test_ipad_discovery_fails_when_the_inventory_declares_ipad_but_no_method_exists(self):
        files = {"A11yAuditPlainUITests.swift": self.SWIFT_VARIANTS["A11yAuditPlainUITests"]}
        inventory = {"ipadAudit": {"A11yAuditPlainUITests": ["home"]}}
        code, out, stdout = self._discovery(files, inventory=inventory, matrix="ipad", pass_name="ipadDefaultLight")
        self.assertNotEqual(code, 0)
        self.assertNotIn("present=", out)
        self.assertIn("declares ipadAudit", stdout)

    def test_no_classes_without_an_inventory_still_skips(self):
        self.assertEqual(self._discovery({}, inventory=False)[:2], (0, "present=false\n"))

    def test_no_classes_with_an_inventory_is_an_error(self):
        code, out, stdout = self._discovery(
            {"A11yAuditXUITests.swift": "class A11yAuditXUITests { func testGateDefaultLight() {} }"},
            inventory=True,
        )
        self.assertNotEqual(code, 0)
        self.assertNotIn("present=", out)
        self.assertIn("::error::", stdout)

    def test_ipad_discovery_branches(self):
        # Old ref with inventory.json but no testIpad method: skips cleanly with notice.
        code, out, stdout = self._discovery(
            {"A11yAuditHomeUITests.swift": "final class A11yAuditHomeUITests: XCTestCase { func testGateDefaultLight() {} }"},
            inventory={"screens": []},
            matrix="ipad",
            pass_name="ipadDefaultLight",
        )
        self.assertEqual((code, out.strip()), (0, "present=false"))
        self.assertIn("::notice::", stdout)

        # Matching five classes in ipadAudit: succeeds and emits ipad_screens.
        expected = {
            f"A11yAuditC{i}UITests": [f"screen{i}a", f"screen{i}b"] if i < 5 else ["screen5"]
            for i in range(1, 6)
        }
        files = {
            f"{cls}.swift": f"@MainActor final class {cls}: XCTestCase {{ func testIpadDefaultLight() {{}} }}"
            for cls in expected
        }
        files["A11yAuditPhoneOnlyUITests.swift"] = (
            "final class A11yAuditPhoneOnlyUITests: XCTestCase { func testGateDefaultLight() {} }"
        )
        code, out, _ = self._discovery(files, inventory={"ipadAudit": expected}, matrix="ipad", pass_name="ipadDefaultLight")
        self.assertEqual(code, 0)
        parsed = dict(line.split("=", 1) for line in out.splitlines())
        self.assertEqual(parsed["present"], "true")
        self.assertEqual(len(json.loads(parsed["ipad_screens"])), 9)

        # Missing one expected class: fails.
        missing_one = dict(files)
        del missing_one["A11yAuditC5UITests.swift"]
        code, out, stdout = self._discovery(
            missing_one, inventory={"ipadAudit": expected}, matrix="ipad", pass_name="ipadDefaultLight"
        )
        self.assertNotEqual(code, 0)
        self.assertIn("::error::", stdout)

    def test_run_step_selects_attributed_classes_and_fails_when_none_found(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        pre = run[run.index('python3 -I "$GITHUB_WORKSPACE'):run.index('if [ "$MATRIX" = "full" ]')]
        for cls, line in self.SWIFT_VARIANTS.items():
            with tempfile.TemporaryDirectory() as tmp:
                os.symlink(ROOT, os.path.join(tmp, "ci"))
                d = os.path.join(tmp, "UITests", "RadioShakeUITests", "A11y")
                os.makedirs(d)
                with open(os.path.join(d, f"{cls}.swift"), "w") as fh:
                    fh.write(line + "\n")
                # A class without the target method is still selected for gate (the ran-check then fails it).
                with open(os.path.join(d, "A11yAuditOtherUITests.swift"), "w") as fh:
                    fh.write("final class A11yAuditOtherUITests: XCTestCase { func testIpadDefaultLight() {} }\n")
                out_args = os.path.join(tmp, "only-args.txt")
                script = (
                    'set -euo pipefail\n'
                    + pre.replace("/tmp/a11y-only-args.txt", out_args)
                    + 'printf "%s\\n" "${ONLY[@]}"\n'
                )
                r = subprocess.run(
                    ["bash", "-c", script],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "GITHUB_WORKSPACE": tmp,
                        "MATRIX": "gate",
                        "PASS": "defaultLight",
                    },
                )
                self.assertEqual(
                    sorted(r.stdout.split()),
                    sorted([f"-only-testing:RadioShakeUITests/{cls}/testGateDefaultLight",
                            "-only-testing:RadioShakeUITests/A11yAuditOtherUITests/testGateDefaultLight"]),
                    (cls, r.stderr),
                )
        with tempfile.TemporaryDirectory() as tmp:
            os.symlink(ROOT, os.path.join(tmp, "ci"))
            os.makedirs(os.path.join(tmp, "UITests", "RadioShakeUITests", "A11y"))
            out_args = os.path.join(tmp, "only-args.txt")
            script = 'set -euo pipefail\n' + pre.replace("/tmp/a11y-only-args.txt", out_args)
            r = subprocess.run(
                ["bash", "-c", script],
                cwd=tmp,
                capture_output=True,
                text=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "GITHUB_WORKSPACE": tmp,
                    "MATRIX": "gate",
                    "PASS": "defaultLight",
                },
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("::error::", r.stdout)

    def test_macos_preflight_checks_resolved_device_without_silent_fallback(self):
        step = self.asteps["macOS preflight"]
        self.assertEqual(step["env"]["DEVICE"], "${{ needs.resolve.outputs.device }}")
        run = step["run"]
        self.assertNotIn("iPhone 17", run)
        check = "set -euo pipefail\n" + run[run.index('echo "=== ${DEVICE}'):]

        def run_device_check(device, devices_json, devicetypes_json):
            with tempfile.TemporaryDirectory() as tmp:
                fake_xcrun = os.path.join(tmp, "xcrun")
                with open(fake_xcrun, "w") as fh:
                    fh.write(
                        "#!/bin/bash\n"
                        'if [ "$3" = "devices" ]; then printf "%s" "$FAKE_DEVICES"; exit 0; fi\n'
                        'if [ "$3" = "devicetypes" ]; then printf "%s" "$FAKE_TYPES"; exit 0; fi\n'
                        "exit 1\n"
                    )
                os.chmod(fake_xcrun, 0o755)
                env = {
                    "PATH": tmp + ":/usr/bin:/bin",
                    "SIM_OS": "26.5",
                    "DEVICE": device,
                    "FAKE_DEVICES": json.dumps(devices_json),
                    "FAKE_TYPES": json.dumps(devicetypes_json),
                }
                return subprocess.run(["bash", "-c", check], env=env, capture_output=True, text=True)

        runtime = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"
        # Available directly as a simulator device.
        r1 = run_device_check(
            "iPad Pro 13-inch (M5)",
            {"devices": {runtime: [{"name": "iPad Pro 13-inch (M5)", "udid": "1"}]}},
            {"devicetypes": []},
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        # Available as a device type (to be created in Boot simulator).
        r2 = run_device_check(
            "iPad Pro 13-inch (M5)",
            {"devices": {runtime: [{"name": "iPhone 17", "udid": "1"}]}},
            {"devicetypes": [{"name": "iPad Pro 13-inch (M5)", "identifier": "id"}]},
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        # Missing M5 (only M4 exists): fails clearly, no silent fallback.
        r3 = run_device_check(
            "iPad Pro 13-inch (M5)",
            {"devices": {runtime: [{"name": "iPad Pro 13-inch (M4)", "udid": "1"}]}},
            {"devicetypes": [{"name": "iPad Pro 13-inch (M4)", "identifier": "id"}]},
        )
        self.assertEqual(r3.returncode, 1)
        self.assertIn("::error::", r3.stdout)
        self.assertIn("iPad Pro 13-inch (M5)", r3.stdout)

    def test_verify_step_errors_on_a_missing_selection_file(self):
        run = self.asteps["Verify every selected audit test ran"]["run"]
        self.assertNotIn("nothing to verify", run)
        line = [l for l in run.splitlines() if "a11y-only-args.txt ]" in l][0]
        self.assertIn("::error::", line)
        self.assertIn("exit 1", line)
        self.assertNotIn("exit 0", line)

    def test_failed_reboot_marks_the_leg_red_and_moves_on_to_the_next_class(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        loop = run[run.index('for ARG in "${ONLY[@]}"'):]
        m = re.search(r'if ! perl "\$GITHUB_WORKSPACE/ci/\.github/scripts/run_with_deadline\.pl" 300 xcrun simctl bootstatus "\$UDID" -b; then(.*?)\n\s*fi\n', loop, re.S)
        self.assertIsNotNone(m)
        self.assertIn("STATUS=1", m.group(1))
        self.assertIn("continue", m.group(1))
        self.assertLess(loop.index("bootstatus"), loop.index("xcodebuild test-without-building"))
        self.assertNotRegex(loop, r'(?m)^\s*xcrun simctl bootstatus "\$UDID" -b\s*$')

    def test_failed_merge_fails_the_leg_and_keeps_the_part_bundles_as_scanned_evidence(self):
        run = self.asteps["Run accessibility audit passes"]["run"]
        self.assertNotIn("::warning::could not merge", run)
        m = re.search(r"if xcrun xcresulttool merge .*?\n(.*?)\n\s*fi\n", run, re.S)
        self.assertIsNotNone(m)
        tail = run[run.index("xcresulttool merge"):]
        self.assertIn("STATUS=1", tail.split("elif", 1)[0])
        self.assertIn('/tmp/ios-a11y-${PASS}-unmerged.xcresult', tail.split("elif", 1)[0])
        parts = "/tmp/ios-a11y-${{ matrix.pass }}-unmerged.xcresult"
        self.assertIn(parts, self.audit["env"]["EVIDENCE_PATHS"].splitlines())
        uploads = [s for s in self.audit["steps"] if s.get("name") == "Upload evidence"][0]
        self.assertIn(parts, uploads["with"]["path"].splitlines())

    def test_every_uploaded_evidence_path_is_in_the_scan_list(self):
        evidence = set(self.audit["env"]["EVIDENCE_PATHS"].splitlines())
        for st in self.audit["steps"]:
            if st.get("uses", "").startswith("actions/upload-artifact"):
                for path in st["with"]["path"].splitlines():
                    covered = path in evidence or any(e.endswith("/") and path.startswith(e) for e in evidence)
                    self.assertTrue(covered, path)

    def test_unmerged_parts_directory_is_named_like_a_bundle_so_the_scan_covers_it(self):
        # The decompress and scan steps treat any evidence path ending in .xcresult as a bundle.
        for name in ("Decompress evidence for the secret scan", "Secret scan of evidence artifacts"):
            self.assertIn('endswith(".xcresult")', self.asteps[name]["run"], name)

    def test_every_selected_audit_test_must_have_run_and_not_been_skipped(self):
        step = self.asteps["Verify every selected audit test ran"]
        run = self.asteps["Run accessibility audit passes"]["run"]
        self.assertIn("/tmp/a11y-only-args.txt", run)
        self.assertEqual(self.aorder.index("Verify every selected audit test ran"),
                         self.aorder.index("Run accessibility audit passes") + 1)
        self.assertEqual(step["if"], "success() && steps.classes.outputs.present == 'true'")
        self.assertNotIn("working-directory", step)
        self.assertIn("python3 ci/.github/scripts/check_shard_ran.py", step["run"])
        self.assertIn("--args /tmp/a11y-only-args.txt", step["run"])
        self.assertLess(self.aorder.index("Check out CI scripts (this repo, scripts only)"),
                        self.aorder.index("Run accessibility audit passes"))
        self.assertNotIn("src/.github", step["run"])

    def test_unknown_schedule_fails_loudly(self):
        run = [s for s in self.jobs["resolve"]["steps"] if s.get("id") == "resolve"][0]["run"]
        self.assertIn("unknown schedule", run)
        self.assertIn("17 5 * * 0", run)
        self.assertIn("41 1 * * *", run)

    def test_report_job_has_a_timeout(self):
        self.assertEqual(self.jobs["report"]["timeout-minutes"], 15)

    def test_issue_summary_is_extracted_and_uploaded(self):
        text = "\n".join(s.get("run", "") for s in self.audit["steps"])
        self.assertIn("error: -[RadioShakeUITests.A11yAudit", text)
        up = [s for s in self.audit["steps"] if s.get("uses", "").startswith("actions/upload-artifact")]
        self.assertTrue(up)
        self.assertIn("a11y-issues", yaml.safe_dump(up))

    def test_clone_token_only_in_clone_fetch_and_secret_scan(self):
        allowed = {"Clone source from private host", "Secret scan of evidence artifacts"}
        for jname, job in self.jobs.items():
            for st in job["steps"]:
                if "FORGEJO_CLONE_TOKEN" in yaml.safe_dump(st):
                    ok = (jname == "resolve" and st.get("id") == "resolve") or \
                        (jname == "audit" and st.get("name") in allowed)
                    self.assertTrue(ok, f"{jname}/{st.get('name')}")
        for st in self.audit["steps"]:
            if st.get("name") in ("Clone source from private host", "Secret scan of evidence artifacts"):
                continue
            self.assertNotIn("TOKEN", yaml.safe_dump(st.get("env", {})), st.get("name"))
        self.assertNotIn("FORGEJO_CLONE_TOKEN", yaml.safe_dump(self.wf.get("env", {})))
        self.assertNotIn("FORGEJO_CLONE_TOKEN", yaml.safe_dump(self.audit.get("env", {})))
        clone = self.asteps["Clone source from private host"]
        self.assertEqual(self.aorder.index("Clone source from private host"), 0)
        self.assertIn("auth header was persisted", clone["run"])

    def test_clone_and_scan_steps_match_validate(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            v = {s["name"]: s for s in yaml.safe_load(fh)["jobs"]["ui-shard"]["steps"] if "name" in s}
        for name in ("Clone source from private host", "Set up JDK 21", "Install XcodeGen (pinned)",
                     "Generate Xcode project", "Decompress evidence for the secret scan",
                     "Secret scan of evidence artifacts", "Check out CI scripts (this repo, scripts only)"):
            keys = ("run", "uses", "with", "shell", "if", "id") if name.startswith("Clone") \
                else ("run", "uses", "with", "env", "shell", "if", "id")
            gated = name in ("Set up JDK 21", "Install XcodeGen (pinned)", "Generate Xcode project")
            for key in keys:
                if gated and key == "if":
                    # The audit job only adds the audit-classes gate on build steps.
                    self.assertIsNone(v[name].get(key), f"{name}: validate has no condition")
                    self.assertEqual(self.asteps[name].get(key), "steps.classes.outputs.present == 'true'", name)
                    continue
                self.assertEqual(v[name].get(key), self.asteps[name].get(key), f"{name}: {key}")

    def test_full_matrix_creates_the_se_simulator_from_the_resolved_device(self):
        st = self.asteps["Boot simulator"]
        self.assertIn("needs.resolve.outputs.device", st["env"]["DEVICE"])
        self.assertIn("simctl create", st["run"])

    def test_report_job_posts_the_right_contexts_and_verifies_ipad_logs(self):
        rep = self.jobs["report"]
        self.assertEqual(rep["if"], "always()")
        self.assertIn("audit", rep["needs"])
        self.assertIn("resolve", rep["needs"])
        rsteps = {s["name"]: s for s in rep["steps"] if "name" in s}
        rorder = [s.get("name") for s in rep["steps"]]

        # iPad log verification steps run only for matrix=ipad when present=true, before status posting.
        ipad_cond = "needs.resolve.outputs.matrix == 'ipad' && needs.audit.outputs.present == 'true'"
        for name in ("Check out CI scripts (this repo, scripts only)", "Download iPad audit evidence", "Verify iPad audit logs"):
            self.assertIn(name, rsteps, name)
            self.assertEqual(rsteps[name]["if"], ipad_cond, name)
        self.assertLess(rorder.index("Download iPad audit evidence"), rorder.index("Verify iPad audit logs"))
        self.assertLess(rorder.index("Verify iPad audit logs"), rorder.index("Post status to Forgejo"))
        self.assertEqual(rsteps["Verify iPad audit logs"]["id"], "verify_ipad")
        self.assertIn("python3 -I ci/.github/scripts/a11y_audit.py verify-logs", rsteps["Verify iPad audit logs"]["run"])

        post = rsteps["Post status to Forgejo"]
        self.assertEqual(post["if"], "always()")
        run = post["run"]
        env = yaml.safe_dump(post["env"])
        self.assertIn("needs.resolve.outputs.context", env)
        self.assertIn("needs.audit.result", env)
        self.assertIn("needs.audit.outputs.present", env)
        self.assertIn("steps.verify_ipad.outcome", env)
        self.assertIn('"success"', run)
        self.assertNotIn("exit 1", run)
        self.assertIn("::warning::", run)
        self.assertIn("STATUS_TOKEN", env)
        self.assertNotIn("FORGEJO_CLONE_TOKEN", yaml.safe_dump(rep))

        # Execute Post status to Forgejo with a fake curl to test every status branch.
        def run_post(matrix, audit_result, present, verify_outcome):
            with tempfile.TemporaryDirectory() as tmp:
                posted = os.path.join(tmp, "posted.json")
                fake_curl = os.path.join(tmp, "curl")
                with open(fake_curl, "w") as fh:
                    fh.write(
                        "#!/bin/bash\n"
                        'while [ "$#" -gt 0 ]; do\n'
                        '  if [ "$1" = "-d" ]; then printf "%s" "$2" > "$POSTED_OUT"; fi\n'
                        '  shift\n'
                        'done\n'
                        'exit 0\n'
                    )
                os.chmod(fake_curl, 0o755)
                r = subprocess.run(
                    ["bash", "-c", run],
                    env={
                        "PATH": tmp + ":/usr/bin:/bin",
                        "POSTED_OUT": posted,
                        "HOST": "example.test",
                        "STATUS_TOKEN": "tok",
                        "HEAD_SHA": "a" * 40,
                        "CONTEXT": "ios-a11y-ipad" if matrix == "ipad" else "ios-a11y",
                        "MATRIX": matrix,
                        "AUDIT_RESULT": audit_result,
                        "PRESENT": present,
                        "VERIFY_OUTCOME": verify_outcome,
                        "GITHUB_SERVER_URL": "https://github.com",
                        "GITHUB_REPOSITORY": "o/r",
                        "GITHUB_RUN_ID": "123",
                    },
                    capture_output=True,
                    text=True,
                )
                payload = None
                if os.path.exists(posted):
                    with open(posted, encoding="utf-8") as fh:
                        payload = json.load(fh)
                return r.returncode, payload, r.stdout

        # matrix=ipad, present=false -> no status posted, notice emitted.
        rc, payload, out = run_post("ipad", "success", "false", "skipped")
        self.assertEqual((rc, payload), (0, None))
        self.assertIn("::notice::", out)

        # matrix=ipad, present=true, audit=success, verify=success -> posts success with ios-a11y-ipad.
        rc, payload, _ = run_post("ipad", "success", "true", "success")
        self.assertEqual(rc, 0)
        self.assertEqual((payload["state"], payload["context"]), ("success", "ios-a11y-ipad"))

        # matrix=ipad, present=true, audit=success, verify=failure -> posts failure (no false green).
        rc, payload, _ = run_post("ipad", "success", "true", "failure")
        self.assertEqual(rc, 0)
        self.assertEqual((payload["state"], payload["context"]), ("failure", "ios-a11y-ipad"))

        # matrix=gate, audit=success, verify=skipped -> posts success with ios-a11y (unchanged).
        rc, payload, _ = run_post("gate", "success", "true", "skipped")
        self.assertEqual(rc, 0)
        self.assertEqual((payload["state"], payload["context"]), ("success", "ios-a11y"))

        # matrix=full, audit=failure -> posts failure.
        rc, payload, _ = run_post("full", "failure", "true", "skipped")
        self.assertEqual(rc, 0)
        self.assertEqual((payload["state"], payload["context"]), ("failure", "ios-a11y"))


HARD_SHELL = "/bin/bash --noprofile --norc -p -eo pipefail {0}"
TOKEN_RE = re.compile(r"secrets\.FORGEJO_(CLONE|STATUS)_TOKEN")


@unittest.skipIf(yaml is None, "PyYAML not installed")
class TokenStepHardeningTests(unittest.TestCase):
    """A token-holding step that runs after branch code must not be hijackable via BASH_ENV,
    GITHUB_PATH or Homebrew binaries."""

    def jobs_under_test(self):
        out = []
        for path, names in ((WORKFLOW, ("validate", "ui-shard", "ipad-ui")), (AUDIT_WORKFLOW, ("audit",))):
            with open(path, encoding="utf-8") as fh:
                wf = yaml.safe_load(fh)
            for n in names:
                out.append((os.path.basename(path), n, wf["jobs"][n]["steps"]))
        return out

    def test_token_steps_after_branch_code_are_hardened(self):
        for wf, job, steps in self.jobs_under_test():
            names = [s.get("name") for s in steps]
            ci = names.index("Check out CI scripts (this repo, scripts only)")
            checked = 0
            for i, st in enumerate(steps):
                if i <= ci or not TOKEN_RE.search(yaml.safe_dump(st)):
                    continue
                checked += 1
                where = f"{wf}/{job}/{st.get('name')}"
                self.assertEqual(st.get("shell"), HARD_SHELL, where)
                lines = [l.strip() for l in st["run"].splitlines() if l.strip() and not l.strip().startswith("#")]
                self.assertEqual(lines[0], "PATH=/usr/bin:/bin:/usr/sbin:/sbin; export PATH", where)
                self.assertIn("unset DEVELOPER_DIR", st["run"], where)
                self.assertNotIn("brew", st["run"], where)
                self.assertNotRegex(st["run"], r"(?m)^\s*python3\b", where)
                self.assertIn("/usr/bin/python3 -I", st["run"], where)
                self.assertNotIn("zstd", st["run"].replace("zstd-decompressed", ""), where)
            self.assertGreaterEqual(checked, 1, f"{wf}/{job}")

    def test_decompress_step_holds_no_tokens_and_precedes_the_scan(self):
        for wf, job, steps in self.jobs_under_test():
            names = [s.get("name") for s in steps]
            d = names.index("Decompress evidence for the secret scan")
            self.assertEqual(names.index("Secret scan of evidence artifacts"), d + 1)
            self.assertNotIn("TOKEN", yaml.safe_dump(steps[d]))
            self.assertEqual(steps[d]["if"], "always()" if job != "ipad-ui" else "always() && " + IPAD_GUARD)

    def run_hard(self, script_text, env=None):
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as fh:
            fh.write(script_text)
        self.addCleanup(os.unlink, fh.name)
        cmd = [a.replace("{0}", fh.name) for a in HARD_SHELL.split()]
        full = {"PATH": "/usr/bin:/bin", "HOME": tempfile.gettempdir()}
        full.update(env or {})
        return subprocess.run(cmd, env=full, capture_output=True, text=True)

    @unittest.skipUnless(os.path.exists("/bin/bash"), "no /bin/bash")
    def test_hard_shell_string_is_valid_bash_privileged_and_ignores_bash_env(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as be:
            be.write("echo BASH_ENV_SOURCED\n")
        self.addCleanup(os.unlink, be.name)
        r = self.run_hard('[[ $- == *p* ]] && echo privileged-on\n', {"BASH_ENV": be.name})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("privileged-on", r.stdout)
        self.assertNotIn("BASH_ENV_SOURCED", r.stdout)

    def scan_run(self):
        with open(WORKFLOW, encoding="utf-8") as fh:
            steps = yaml.safe_load(fh)["jobs"]["validate"]["steps"]
        return [s for s in steps if s.get("name") == "Secret scan of evidence artifacts"][0]["run"]

    def test_scan_interpreter_gets_an_allowlisted_environment(self):
        for wf, job, steps in self.jobs_under_test():
            scan = [s for s in steps if s.get("name") == "Secret scan of evidence artifacts"][0]
            run = scan["run"]
            self.assertIn("/usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin", run, wf)
            self.assertIn("/usr/bin/python3 -I -", run, wf)
            for var in ("HOME=", "EVIDENCE_PATHS=", "FORGEJO_CLONE_TOKEN=", "FORGEJO_STATUS_TOKEN="):
                self.assertIn(var, run, wf)
            self.assertNotIn("TOOLCHAINS=", run)
            self.assertIn("trap '/bin/rm -rf /tmp/scan-decompressed' EXIT", run, wf)
            self.assertLess(run.index("trap "), run.index("/usr/bin/env -i"))

    def run_scan(self, files, manifest=None):
        """Run the real scan step script (hardened shell) against a temp evidence dir."""
        d = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", d, "/tmp/scan-decompressed"])
        for name, data in files.items():
            with open(os.path.join(d, name), "wb") as fh:
                fh.write(data)
        subprocess.run(["rm", "-rf", "/tmp/scan-decompressed"])
        if manifest is not None:
            os.makedirs("/tmp/scan-decompressed")
            items = []
            for name, extra in manifest.items():
                dest = os.path.join("/tmp/scan-decompressed", name)
                with open(dest, "wb") as fh:
                    fh.write(extra)
                items.append({"label": os.path.join(d, name), "file": dest, "source": os.path.join(d, name)})
            with open("/tmp/scan-decompressed/manifest.json", "w") as fh:
                json.dump({"items": items, "failed": []}, fh)
        env = {"EVIDENCE_PATHS": d + "/\n", "FORGEJO_CLONE_TOKEN": "tok-clone-123",
               "FORGEJO_STATUS_TOKEN": "tok-status-456"}
        return self.run_hard(self.scan_run(), env)

    @unittest.skipUnless(os.path.exists("/usr/bin/python3") and os.path.exists("/bin/bash"), "no system python/bash")
    def test_scan_step_script_executes_and_detects_leaks_and_unlisted_zstd_blobs(self):
        magic = b"\x28\xb5\x2f\xfd"
        r = self.run_scan({"a.log": b"clean"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK - no secret", r.stdout)
        self.assertFalse(os.path.exists("/tmp/scan-decompressed"), "trap must remove the decompressed copies")
        r = self.run_scan({"a.log": b"x tok-status-456 y"})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("tok-status-456", r.stdout + r.stderr)
        # a zstd-magic file with no manifest entry fails even with no xcresult bundle present
        r = self.run_scan({"b.bin": magic + b"junk"})
        self.assertEqual(r.returncode, 1)
        self.assertIn("not in decompression manifest", r.stdout)
        # listed in the manifest: scanned (clean) and accepted; a leak in the decompressed copy is caught
        r = self.run_scan({"b.bin": magic + b"junk"}, manifest={"b.bin": b"decoded clean"})
        self.assertEqual(r.returncode, 0, r.stdout)
        r = self.run_scan({"b.bin": magic + b"junk"}, manifest={"b.bin": b"decoded tok-clone-123"})
        self.assertEqual(r.returncode, 1)

    def test_scan_step_reads_decompressed_manifest_not_zstd(self):
        for wf, job, steps in self.jobs_under_test():
            scan = [s for s in steps if s.get("name") == "Secret scan of evidence artifacts"][0]
            self.assertIn("manifest.json", scan["run"])


SCREENSHOTS_WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ios-screenshots.yml")


@unittest.skipIf(yaml is None, "PyYAML not installed")
class ScreenshotsWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(SCREENSHOTS_WORKFLOW, encoding="utf-8") as fh:
            cls.wf = yaml.safe_load(fh)
        cls.on = cls.wf.get("on", cls.wf.get(True))
        cls.steps = {s["name"]: s for s in cls.wf["jobs"]["tour"]["steps"] if "name" in s}

    def test_tour_job_allows_an_ipad_tour_to_finish(self):
        # A full iPad (A16) tour ran past 60 minutes and was cancelled (run 41353769395).
        self.assertGreaterEqual(self.wf["jobs"]["tour"]["timeout-minutes"], 120)

    def test_suite_input_is_a_tour_store_choice_defaulting_to_tour(self):
        suite = self.on["workflow_dispatch"]["inputs"]["suite"]
        self.assertEqual(suite["type"], "choice")
        self.assertEqual(suite["options"], ["tour", "store"])
        self.assertEqual(suite["default"], "tour")
        self.assertFalse(suite.get("required", False))

    def test_run_step_selects_class_by_suite(self):
        step = self.steps["Run screenshot tour"]
        self.assertIn("inputs.suite", step["env"]["SUITE"])
        run = step["run"]
        self.assertIn("-only-testing:RadioShakeUITests/ScreenshotTourUITests", run)
        self.assertIn("-only-testing:RadioShakeUITests/StoreScreenshotsUITests", run)
        self.assertIn("store", run)

    def test_store_shots_become_srgb_jpeg_before_encryption(self):
        step = self.steps["Export and encrypt screenshots, delete plaintext"]
        self.assertIn("SUITE", step["env"])
        run = step["run"]
        self.assertIn("store-", run)
        self.assertIn("region-notice", run)
        self.assertIn("sips -m '/System/Library/ColorSync/Profiles/sRGB Profile.icc' "
                      "-s format jpeg -s formatOptions 95", run)
        export = run.index("xcresulttool export attachments")
        sips = run.index("sips -m")
        tar = run.index("tar -czf")
        enc = run.index("enc -aes-256-cbc")
        self.assertLess(export, sips)
        self.assertLess(sips, tar)
        self.assertLess(sips, enc)

    def test_screenshots_only_leave_through_the_encrypted_upload(self):
        uploads = [(n, s) for n, s in self.steps.items() if "upload-artifact" in s.get("uses", "")]
        self.assertEqual(len(uploads), 1)
        paths = uploads[0][1]["with"]["path"].split()
        self.assertEqual(sorted(paths), ["/tmp/rs-enc/key.enc", "/tmp/rs-enc/shots.tgz.enc"])
        for step in self.wf["jobs"]["tour"]["steps"]:
            self.assertNotIn("upload-artifact", step.get("uses", "") if step is not uploads[0][1] else "")
        # converted JPEGs are written inside the directory that is tarred and then deleted
        run = self.steps["Export and encrypt screenshots, delete plaintext"]["run"]
        self.assertIn("rm -rf /tmp/rs-key.hex /tmp/rs-shots.tgz /tmp/rs-shots", run)


LISTING_WORKFLOW = os.path.join(ROOT, ".github", "workflows", "asc-listing.yml")
SECRET_NAMES = {"FORGEJO_HOST", "FORGEJO_CLONE_TOKEN", "APP_STORE_CONNECT_KEY_ID",
                "APP_STORE_CONNECT_ISSUER_ID", "APP_STORE_CONNECT_PRIVATE_KEY_B64"}


@unittest.skipIf(yaml is None, "PyYAML not installed")
class AscListingWorkflowTests(unittest.TestCase):
    """asc-listing.yml can reach App Store Connect: pin every safety property."""

    @classmethod
    def setUpClass(cls):
        with open(LISTING_WORKFLOW, encoding="utf-8") as fh:
            cls.text = fh.read()
        cls.wf = yaml.safe_load(cls.text)
        cls.job = cls.wf["jobs"]["listing"]
        cls.steps = cls.job["steps"]

    def step(self, name):
        for s in self.steps:
            if s.get("name") == name:
                return s
        self.fail(f"missing step {name!r}")

    def index(self, name):
        return [s.get("name") for s in self.steps].index(name)

    def test_dispatch_only_with_dry_run_default(self):
        on = self.wf.get("on", self.wf.get(True))
        self.assertEqual(list(on), ["workflow_dispatch"])
        inputs = on["workflow_dispatch"]["inputs"]
        self.assertEqual(sorted(inputs), ["build", "confirm", "mode", "sha", "skip_iap"])
        self.assertEqual(inputs["mode"]["options"], ["plan", "apply", "preflight", "iap-screenshots", "submit"])
        self.assertEqual(inputs["confirm"]["default"], "")
        self.assertFalse(inputs["confirm"].get("required", False))
        self.assertIs(inputs["skip_iap"]["default"], False)
        self.assertEqual(inputs["mode"]["default"], "plan")
        self.assertTrue(inputs["sha"]["required"])
        self.assertFalse(inputs["build"].get("required", False))

    def test_permissions_environment_and_concurrency(self):
        self.assertEqual(self.wf["permissions"], {"contents": "read"})
        self.assertNotIn("permissions", self.job)
        self.assertEqual(self.job["environment"], "testflight")
        self.assertEqual(list(self.wf["jobs"]), ["listing"])
        self.assertEqual(self.wf["concurrency"], {"group": "asc-listing", "cancel-in-progress": False})
        self.assertIsInstance(self.job["timeout-minutes"], int)

    def test_every_action_is_pinned_to_a_sha_and_checkout_keeps_no_credentials(self):
        uses = [s["uses"] for s in self.steps if "uses" in s]
        self.assertTrue(uses)
        for u in uses:
            self.assertRegex(u, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$", u)
        co = [s for s in self.steps if s.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(len(co), 1)
        self.assertIs(co[0]["with"]["persist-credentials"], False)
        self.assertIn(".github/scripts", co[0]["with"]["sparse-checkout"])
        self.assertIn("requirements-asc.txt", co[0]["with"]["sparse-checkout"] + " " + self.text)

    def test_runs_only_from_main_and_validates_inputs(self):
        run = self.step("Require a dispatch from main and valid inputs")["run"]
        self.assertIn("refs/heads/main", run)
        self.assertIn("[0-9a-f]{40}", run)
        self.assertIn("plan|apply|preflight", run)
        self.assertIn("[1-9][0-9]{0,8}", run)
        self.assertLess(self.index("Require a dispatch from main and valid inputs"),
                        self.index("Clone source at the requested commit"))

    def test_submit_needs_the_confirm_input_and_only_submit_gets_it(self):
        check = self.step("Require a dispatch from main and valid inputs")
        self.assertEqual(check["env"]["CONFIRM"], "${{ inputs.confirm }}")
        self.assertIn('"$MODE" = "submit"', check["run"])
        self.assertIn('"$CONFIRM" != "SUBMIT"', check["run"])
        run = self.step("Run listing script")["run"]
        self.assertIn('--confirm "$CONFIRM"', run)
        self.assertLess(run.index('"$MODE" = "submit"'), run.index("--confirm"))
        self.assertIn("--skip-iap", run)
        for mode in ("iap-screenshots", "submit"):  # same source rules as apply: Forgejo main only
            self.assertIn(mode, self.step("Check listing files (fail closed)")["run"])
        self.assertNotIn("iap-screenshots", self.step("Clone source at the requested commit")["run"])

    def test_branch_rule_plan_accepts_feature_branch_others_only_main(self):
        step = self.step("Clone source at the requested commit")
        run = step["run"]
        self.assertEqual(self.text.count("feat/ios-early-review"), run.count("feat/ios-early-review"))
        self.assertEqual(self.text.count("refs/remotes/origin/main"), run.count("refs/remotes/origin/main"))
        self.assertIn("merge-base --is-ancestor", run)
        self.assertIn("refs/remotes/origin/main", run)
        self.assertLess(run.index('"$MODE" = "plan"'), run.index("feat/ios-early-review"))
        self.assertLess(run.index("refs/remotes/origin/main"), run.index('"$MODE" = "plan"'))
        self.assertIn("add-mask", run)
        self.assertIn("http.extraheader", run)
        self.assertIn("AUTHORIZATION", run)
        self.assertEqual(step["env"]["MODE"], "${{ inputs.mode }}")

    def test_checker_runs_before_the_key_exists_and_before_the_script(self):
        checker = self.index("Check listing files (fail closed)")
        key = self.index("Prepare App Store Connect key")
        script = self.index("Run listing script")
        self.assertLess(checker, key)
        self.assertLess(key, script)
        run = self.step("Check listing files (fail closed)")["run"]
        self.assertIn("check_appstore_listing.py", run)
        self.assertIn("--submission", run)
        self.assertIn("apply|preflight", run)
        self.assertIn("--no-screenshots", run)
        self.assertLess(run.index("apply|preflight"), run.index("--submission"))
        self.assertNotIn("secrets.", str(self.step("Check listing files (fail closed)")))

    def test_hash_locked_install_and_script_invocation(self):
        run = self.step("Install PyJWT and requests (hash-locked)")["run"]
        self.assertIn("--require-hashes", run)
        self.assertIn("--only-binary=:all:", run)
        self.assertIn("requirements-asc.txt", run)
        script = self.step("Run listing script")
        self.assertIn("asc_listing.py", script["run"])
        self.assertIn('"$MODE"', script["run"])
        self.assertEqual(script["env"]["ASC_KEY_PATH"], "${{ runner.temp }}/asc-key.p8")

    def test_secrets_only_in_clone_key_and_run_env(self):
        found = {}
        for s in self.steps:
            for name in re.findall(r"secrets\.([A-Z0-9_]+)", str(s)):
                found.setdefault(s["name"], set()).add(name)
        self.assertEqual(set(found), {"Clone source at the requested commit", "Prepare App Store Connect key",
                                      "Run listing script"})
        self.assertEqual(found["Clone source at the requested commit"], {"FORGEJO_HOST", "FORGEJO_CLONE_TOKEN"})
        self.assertEqual(found["Prepare App Store Connect key"], {"APP_STORE_CONNECT_PRIVATE_KEY_B64"})
        self.assertEqual(found["Run listing script"], {"APP_STORE_CONNECT_KEY_ID", "APP_STORE_CONNECT_ISSUER_ID"})
        self.assertTrue(set().union(*found.values()) <= SECRET_NAMES)
        for name in found:
            self.assertNotIn("secrets.", self.step(name)["run"], name)

    def test_key_is_mode_600_and_removed_in_always_step(self):
        run = self.step("Prepare App Store Connect key")["run"]
        self.assertIn("0o600", run)
        self.assertIn("chmod 600", run)
        cleanup = self.step("Remove the App Store Connect key")
        self.assertEqual(cleanup["if"], "${{ always() }}")
        self.assertIn('rm -f "$RUNNER_TEMP/asc-key.p8"', cleanup["run"])
        self.assertEqual(self.index("Remove the App Store Connect key"), len(self.steps) - 1)

    def test_no_job_output_or_summary_can_carry_listing_text(self):
        self.assertNotIn("GITHUB_STEP_SUMMARY", self.text)
        self.assertNotIn("upload-artifact", self.text)




@unittest.skipIf(yaml is None, "PyYAML not installed")
class IPadWorkflowTests(unittest.TestCase):
    """Phase 5d: the ipad-ui job, its guard and the guarded bundle-keys step."""
    BUNDLE_STEP = "Universal bundle keys (Phase 5d)"

    @classmethod
    def setUpClass(cls):
        with open(WORKFLOW, encoding="utf-8") as fh:
            cls.wf = yaml.safe_load(fh)
        cls.job = cls.wf["jobs"]["ipad-ui"]
        cls.steps = {s["name"]: s for s in cls.job["steps"] if "name" in s}
        cls.names = [s["name"] for s in cls.job["steps"]]

    def test_job_shape_and_guard_follows_the_clone(self):
        self.assertEqual(self.job["needs"], "resolve")
        self.assertEqual(self.names[0], "Clone source from private host")
        guard = self.job["steps"][1]
        self.assertEqual(guard["id"], "guard")
        self.assertIn("test -f src/ios/UITests/RadioShakeUITests/IPadLayoutUITests.swift", guard["run"])
        self.assertIn('echo "has_ipad=true" >> "$GITHUB_OUTPUT"', guard["run"])
        self.assertIn('echo "has_ipad=false" >> "$GITHUB_OUTPUT"', guard["run"])
        self.assertNotIn("if", guard)

    def test_every_step_after_the_guard_carries_the_guard(self):
        for st in self.job["steps"][2:]:
            cond = st.get("if", "")
            self.assertIn(IPAD_GUARD, cond, st["name"])
            self.assertTrue(cond == IPAD_GUARD or cond.startswith("always() && "), st["name"])
            self.assertNotIn("continue-on-error", st, st["name"])
        # the upload keeps the clone and scan conditions as well
        up = [s for s in self.job["steps"] if s.get("uses", "").startswith("actions/upload-artifact")]
        self.assertEqual(len(up), 1)
        self.assertIn("steps.secret_scan.outcome == 'success'", up[0]["if"])
        self.assertIn("steps.clone.outcome == 'success'", up[0]["if"])

    def test_runs_the_three_selections_on_the_ipad_simulator(self):
        args = self.steps["Select the iPad UI tests"]["run"]
        for sel in ("-only-testing:RadioShakeUITests/IPadLayoutUITests",
                    "-only-testing:RadioShakeTests/AppBundleConfigurationTests",
                    "-only-testing:RadioShakeUITests/PodcastsUITests/test_onAnIPad_theShowPageUsesTheRegularWidthLayout"):
            self.assertIn(f'"{sel}"', args)
        sim = self.steps["Create and boot the iPad simulator"]
        self.assertEqual(sim["env"]["DEVICE"], "iPad Pro 13-inch (M5)")
        self.assertIn("simctl create", sim["run"])
        run = self.steps["Run XCTest iPad tests (retry once)"]["run"]
        self.assertIn('-destination "platform=iOS Simulator,id=${UDID}"', run)
        self.assertIn("/tmp/ipad-ui-args.txt", run)
        self.assertIn(RETRY_FLAGS, run)
        self.assertIn("tee /tmp/ios-logs/xctest.log", run)
        self.assertIn("-skip-testing:RadioShakeUITests/ScreenshotTourUITests", run)
        ran = self.steps["Every selected iPad test ran and was not skipped"]["run"]
        self.assertIn("check_shard_ran.py --args /tmp/ipad-ui-args.txt --log /tmp/ios-logs/xctest.log", ran)

    def test_evidence_uploaded_is_exactly_what_the_scan_covers(self):
        paths = self.job["env"]["EVIDENCE_PATHS"].splitlines()
        self.assertEqual(paths, ["/tmp/ios-logs/", "/tmp/ios-app-test-ipad.xcresult"])
        up = [s for s in self.job["steps"] if s.get("uses", "").startswith("actions/upload-artifact")][0]
        self.assertEqual(up["with"]["path"], "${{ env.EVIDENCE_PATHS }}")
        self.assertEqual(up["with"]["name"], "ios-ipad-ui-evidence")
        # the result bundle is in the path list, so the decompress step and the scan walk it
        self.assertIn('.xcresult', self.steps["Decompress evidence for the secret scan"]["run"])
        self.assertEqual(self.steps["Secret scan of evidence artifacts"]["id"], "secret_scan")

    def test_clone_token_only_in_clone_and_scan_steps(self):
        for st in self.job["steps"]:
            if st["name"] in ("Clone source from private host", "Secret scan of evidence artifacts"):
                continue
            self.assertNotRegex(yaml.safe_dump(st), r"FORGEJO_(CLONE|STATUS)_TOKEN|secrets\.", st["name"])

    def test_iPad_class_is_not_sharded(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("sh", os.path.join(ROOT, ".github", "scripts", "shard_ui_tests.py"))
        sh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sh)
        self.assertIn("IPadLayoutUITests", sh.DEFAULT_EXCLUDE)

    def test_bundle_keys_step_follows_the_release_build_and_decides_from_the_built_app(self):
        steps = self.wf["jobs"]["validate"]["steps"]
        names = [s.get("name") for s in steps]
        self.assertGreater(names.index(self.BUNDLE_STEP), names.index("Build iOS app (Release, simulator, unsigned)"))
        run = steps[names.index(self.BUNDLE_STEP)]["run"]
        self.assertNotIn("project.yml", run)  # the decision comes from the built app, not a spelling in the source
        self.assertIn("UIDeviceFamily", run.split("FAMILY=", 1)[1].split("PHONE=", 1)[0])
        self.assertLess(run.index("SKIP"), run.index("UISupportedInterfaceOrientations"))
        self.assertNotIn("secrets.", yaml.safe_dump(steps[names.index(self.BUNDLE_STEP)]))
        out = subprocess.run(["bash", "-n"], input=run, text=True, capture_output=True)
        self.assertEqual(out.returncode, 0, out.stderr)

    # -- executing the bundle-keys step against a fake PlistBuddy (plistlib) --------------------------
    SHIM = r'''#!/usr/bin/env python3
import plistlib, sys
cmd, path = sys.argv[2], sys.argv[3]
try:
    v = plistlib.load(open(path, "rb"))
    for k in cmd[len("Print :"):].split(":"):
        v = v[int(k)] if isinstance(v, list) else v[k]
except Exception:
    print("Print: Entry, " + cmd + ", Does Not Exist", file=sys.stderr); sys.exit(1)
if isinstance(v, list):
    print("Array {"); [print("    %s" % x) for x in v]; print("}")
elif isinstance(v, dict):
    print("Dict {"); [print("    %s = %s" % kv) for kv in v.items()]; print("}")
else:
    print("true" if v is True else "false" if v is False else v)
'''
    ORI = ["UIInterfaceOrientationPortrait", "UIInterfaceOrientationLandscapeLeft", "UIInterfaceOrientationLandscapeRight"]
    PAD = ["UIInterfaceOrientationPortrait", "UIInterfaceOrientationPortraitUpsideDown",
           "UIInterfaceOrientationLandscapeLeft", "UIInterfaceOrientationLandscapeRight"]

    def good_app(self):
        return {"UIDeviceFamily": [1, 2], "UISupportedInterfaceOrientations": list(self.ORI),
                "UISupportedInterfaceOrientations~ipad": list(self.PAD),
                "UIApplicationSceneManifest": {"UIApplicationSupportsMultipleScenes": True, "UISceneConfigurations": {
                    "CPTemplateApplicationSceneSessionRoleApplication": [{"UISceneClassName": "CPTemplateApplicationScene"}]}}}

    def run_step(self, app_plist, ipad_tests=False, appex=({"UIDeviceFamily": [1, 2]},)):
        import plistlib
        run = [s for s in self.wf["jobs"]["validate"]["steps"] if s.get("name") == self.BUNDLE_STEP][0]["run"]
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(f"{d}/src/ios")
            if ipad_tests:
                os.makedirs(f"{d}/src/ios/UITests/RadioShakeUITests")
                open(f"{d}/src/ios/UITests/RadioShakeUITests/IPadLayoutUITests.swift", "w").close()
            app = f"{d}/tmp/derived-data-release/Build/Products/Release-iphonesimulator/RadioShake.app"
            os.makedirs(app)
            with open(f"{app}/Info.plist", "wb") as fh:
                plistlib.dump(app_plist, fh)
            for n, pl in enumerate(appex):
                os.makedirs(f"{app}/PlugIns/W{n}.appex")
                with open(f"{app}/PlugIns/W{n}.appex/Info.plist", "wb") as fh:
                    plistlib.dump(pl, fh)
            shim = f"{d}/PlistBuddy"
            with open(shim, "w") as fh:
                fh.write(self.SHIM)
            os.chmod(shim, 0o755)
            script = run.replace("/tmp/derived-data-release", f"{d}/tmp/derived-data-release")
            return subprocess.run(["bash", "-c", script], cwd=d, env={**os.environ, "PLISTBUDDY": shim},
                                  text=True, capture_output=True)

    def test_bundle_step_passes_on_a_good_universal_bundle(self):
        r = self.run_step(self.good_app())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK - universal bundle keys", r.stdout)

    def test_bundle_step_accepts_portrait_only_iphone_array(self):
        a = self.good_app()
        a["UISupportedInterfaceOrientations"] = ["UIInterfaceOrientationPortrait"]
        self.assertEqual(self.run_step(a).returncode, 0)

    def test_bundle_step_skips_only_for_an_iphone_only_built_app_without_ipad_tests(self):
        r = self.run_step({"UIDeviceFamily": [1]})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("SKIP", r.stdout)

    def test_bundle_step_fails_when_ipad_tests_exist_but_the_built_app_has_no_ipad(self):
        r = self.run_step({"UIDeviceFamily": [1]}, ipad_tests=True)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("::error::", r.stdout)

    def test_bundle_step_fails_on_a_missing_or_odd_family(self):
        for fam in ({}, {"UIDeviceFamily": [2]}, {"UIDeviceFamily": [1, 2, 3]}):
            r = self.run_step(fam)
            self.assertEqual(r.returncode, 1, f"{fam}: {r.stdout}{r.stderr}")

    def test_bundle_step_runs_every_check_whatever_the_project_yml_spelling(self):
        a = self.good_app()
        a["UIRequiresFullScreen"] = True
        self.assertEqual(self.run_step(a).returncode, 1)

    def test_ipad_verify_step_requires_executed_tests(self):
        run = self.steps["Every selected iPad test ran and was not skipped"]["run"]
        self.assertIn("--require-executed", run)
        shard = [s for s in self.wf["jobs"]["ui-shard"]["steps"] if s.get("name") == "Every selected UI test class ran"][0]
        self.assertNotIn("--require-executed", shard["run"])

    def test_bundle_step_fails_each_violation(self):
        cases = {
            "family": lambda a: a.update(UIDeviceFamily=[1, 2, 3]),
            "phone orientations": lambda a: a.update(UISupportedInterfaceOrientations=["UIInterfaceOrientationLandscapeLeft"]),
            "pad orientations": lambda a: a.update({"UISupportedInterfaceOrientations~ipad": self.PAD[:2]}),
            "multiple scenes false": lambda a: a["UIApplicationSceneManifest"].update(UIApplicationSupportsMultipleScenes=False),
            "carplay config missing": lambda a: a["UIApplicationSceneManifest"].update(UISceneConfigurations={}),
            "full screen": lambda a: a.update(UIRequiresFullScreen=True),
        }
        for label, mutate in cases.items():
            a = self.good_app()
            mutate(a)
            r = self.run_step(a)
            self.assertEqual(r.returncode, 1, f"{label}: {r.stdout}{r.stderr}")
            self.assertIn("::error::", r.stdout, label)

    def test_bundle_step_fails_on_an_iphone_only_or_missing_extension(self):
        self.assertEqual(self.run_step(self.good_app(), appex=({"UIDeviceFamily": [1]},)).returncode, 1)
        self.assertEqual(self.run_step(self.good_app(), appex=()).returncode, 1)


class AuditClassDeadlineTests(unittest.TestCase):
    """A11y-2 Task 0.4: one hung audit class cannot block the rest of the leg."""

    def setUp(self):
        with open(AUDIT_WORKFLOW) as f:
            self.text = f.read()

    def test_each_class_runs_under_a_perl_alarm_deadline(self):
        self.assertIn("A11Y_CLASS_DEADLINE=2100", self.text)
        self.assertIn("""perl "$GITHUB_WORKSPACE/ci/.github/scripts/run_with_deadline.pl" "$A11Y_CLASS_DEADLINE" xcodebuild test-without-building""", self.text)

    def test_a_deadline_hit_is_logged_and_fails_the_class_without_stopping_the_loop(self):
        self.assertIn('if [ "$RC" -eq 142 ]; then', self.text)
        self.assertIn('echo "A11Y-CLASS-DEADLINE ${ARG#-only-testing:}"', self.text)
        self.assertIn('[ "$RC" -eq 0 ] || STATUS=1', self.text)

    def test_the_reboot_wait_is_bounded(self):
        self.assertIn("""perl "$GITHUB_WORKSPACE/ci/.github/scripts/run_with_deadline.pl" 300 xcrun simctl bootstatus "$UDID" -b""", self.text)



class RunWithDeadlinePathTests(unittest.TestCase):
    """Canary run 45065023067: the run step works inside src/ios, so a relative ci/ path to the wrapper did not exist."""

    def test_the_wrapper_is_called_by_an_absolute_workspace_path(self):
        with open(AUDIT_WORKFLOW) as f:
            text = f.read()
        self.assertNotRegex(text, r'perl ci/')
        self.assertIn('perl "$GITHUB_WORKSPACE/ci/.github/scripts/run_with_deadline.pl"', text)


class RunWithDeadlineScriptTests(unittest.TestCase):
    """The deadline wrapper kills the whole process group and exits 142 (canary run 45051959419)."""

    SCRIPT = os.path.join(ROOT, ".github", "scripts", "run_with_deadline.pl")

    def run_script(self, *args):
        import subprocess
        return subprocess.run(["perl", self.SCRIPT, *args], capture_output=True, text=True, timeout=60)

    def test_passes_the_command_status_through(self):
        self.assertEqual(self.run_script("10", "sh", "-c", "exit 3").returncode, 3)
        self.assertEqual(self.run_script("10", "sh", "-c", "exit 0").returncode, 0)

    def test_a_command_past_the_deadline_exits_142_and_leaves_no_child(self):
        import subprocess
        marker = "47.31"
        result = self.run_script("2", "sh", "-c", "sleep %s & sleep %s" % (marker, marker))
        self.assertEqual(result.returncode, 142)
        ps = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout
        self.assertNotIn("sleep %s" % marker, ps)


if __name__ == "__main__":
    unittest.main()
