import hashlib
import json
import os
from unittest.mock import patch
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

import yaml


class MaestroWorkflow(unittest.TestCase):
    def setUp(self):
        self.workflow = Path(__file__).parents[1] / "workflows/ios-maestro-e2e.yml"
        self.steps = yaml.safe_load(self.workflow.read_text())["jobs"]["ios-maestro"]["steps"]

    def test_manual_intel_runner_uses_the_host_homebrew_prefix(self):
        workflow = yaml.safe_load(self.workflow.read_text())
        triggers = workflow.get("on", workflow.get(True))
        self.assertEqual(list(triggers), ["workflow_dispatch"])
        intel = triggers["workflow_dispatch"]["inputs"]["intel"]
        self.assertEqual(intel["type"], "boolean")
        self.assertIs(intel["default"], False)
        job = workflow["jobs"]["ios-maestro"]
        self.assertEqual(job["runs-on"], "${{ inputs.intel && 'macos-26-intel' || 'macos-26' }}")
        self.assertEqual(job["timeout-minutes"], "${{ inputs.intel && 180 || 90 }}")
        self.assertEqual(job["env"]["BREW_BIN"], "${{ inputs.intel && '/usr/local/bin' || '/opt/homebrew/bin' }}")
        commands = "\n".join(s.get("run", "") for s in self.steps)
        self.assertEqual(commands.count('export PATH="$BREW_BIN:/usr/bin:/bin:/usr/sbin:/sbin"'), 2)

    def test_focused_recheck_is_manual_and_never_publishes_a_full_pass(self):
        workflow = yaml.safe_load(self.workflow.read_text())
        option = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["flow_ids"]
        self.assertEqual(option["default"], "")
        run, = [step for step in self.steps if step.get("id") == "run"]
        self.assertEqual(run["env"]["FLOW_IDS"], "${{ inputs.flow_ids }}")
        self.assertIn('if [ -n "$FLOW_IDS" ]; then set -- --flow-ids="$FLOW_IDS"; fi', run["run"])
        self.assertIn('maestro_runner.py "$@"', run["run"])
        self.assertNotIn("inputs.flow_ids", run["run"])
        publish, = [step for step in self.steps if "/v1/runs" in step.get("run", "")]
        self.assertIn("inputs.flow_ids != '' ||", publish["env"]["INCOMPLETE"])
        self.assertIn("partial", workflow["jobs"]["ios-maestro"]["name"])

    def test_build_identity_and_evidence(self):
        commands = "\n".join(s.get("run", "") for s in self.steps)
        self.assertIn("ios_maestro.py before", commands)
        self.assertIn("ios_maestro.py after", commands)
        self.assertLess(commands.index("ios_maestro.py before"), commands.index("./gradlew"))
        self.assertLess(commands.index("ios_maestro.py after"), commands.index("xcodebuild build"))
        self.assertIn("ios_maestro.py manifest", commands)
        self.assertIn('run_module("ios_diagnostic"', commands)
        upload, = [s for s in self.steps if s.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual({"key.enc", "bundle.tgz.enc"},
                         {Path(p).name for p in upload["with"]["path"].splitlines()})
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(upload["with"]["retention-days"], 14)
        self.assertIn("/v1/runs", commands)
        publish, = [s for s in self.steps if "/v1/runs" in s.get("run", "")]
        self.assertNotIn("job.status", str(publish["env"]))
        self.assertIn("steps.upload.outcome", str(publish["env"]))
        self.assertIn("steps.collect.outcome", str(publish["env"]))
        self.assertNotIn("/v1/suites", commands)
        self.assertNotIn(" | MAESTRO_VERSION=", commands)
        self.assertIn("simctl shutdown", commands[commands.index("maestro_runner.py"):])

    def test_manifest_records_generated_content_and_source_commit(self):
        import ios_maestro as m
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "work"
            root.mkdir()
            link = root.parent / "link"
            link.symlink_to(root, target_is_directory=True)
            def git(*args):
                return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()
            git("init", "-q")
            plist = root / "ios/App/Info.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text("original")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
            sha = git("rev-parse", "HEAD")
            scopes = ["ios", "shared"]
            before = m.snapshot(link, scopes, sha, pristine=True)
            extra = root / "ios/extra.swift"
            extra.write_text("unexpected")
            with self.assertRaises(ValueError):
                m.snapshot(root, scopes, sha, pristine=True)
            extra.unlink()
            plist.write_text("generated")
            with self.assertRaises(ValueError):
                m.snapshot(root, scopes, sha, pristine=True)
            after = m.snapshot(root, scopes, sha)
            with self.assertRaises(ValueError):
                m.snapshot(root, scopes, "0" * 40)
            runner = SimpleNamespace(BUILD_INPUT_PATHS=scopes, tree_digest=lambda path: path.name)
            doc = m.manifest(runner, root, root / "App.app", sha, "app.debug", before, after, {})
            self.assertEqual(sha, doc["verifiedSha"])
            self.assertEqual("App.app", doc["bundleDigest"])
            self.assertEqual("ios", doc["flowTreeDigest"])
            self.assertEqual(scopes, doc["buildInputs"]["paths"])
            self.assertEqual([["ios/App/Info.plist", hashlib.sha256(b"generated").hexdigest()]],
                             doc["buildInputs"]["generatedOutputs"])
            plist.unlink()
            plist.symlink_to("/dev/null")
            with self.assertRaises(ValueError):
                m.snapshot(root, scopes, sha)

    def test_dashboard_payload_reports_missing_flaky_and_failed_stages(self):
        import ios_maestro as m
        self.assertGreater(m.payload({}, False)["tiers"][0]["failed"], 0)
        result = dict(verifiedSha="a" * 40, durationSeconds=9,
                      flows=[dict(id="smoke", tier="smoke", status="passed")],
                      tiers=[dict(name="smoke", passed=1, failed=0, total=1, failed_flows=[])])
        payload = m.payload(result, False)
        self.assertEqual("simulator", payload["execution_target"])
        self.assertEqual("ios", payload["platform"])
        self.assertNotIn("half", payload)
        self.assertEqual(result["tiers"], payload["tiers"])
        self.assertEqual(9, payload["duration_seconds"])
        self.assertEqual("infra", m.payload(result, True)["tiers"][-1]["name"])
        result["flows"][0]["status"] = "flaky"
        self.assertEqual(1, m.payload(result, False)["tiers"][0]["failed"])
        self.assertEqual(1, len(m.payload(result, False)["tiers"]))
        result["infrastructureFailures"] = ["simulator-unavailable"]
        self.assertEqual(["simulator-unavailable"], m.payload(result, False)["tiers"][-1]["failed_flows"])

    def test_publisher_handles_missing_or_invalid_results(self):
        import ios_maestro as m
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, EVIDENCE=tmp,
                COMMIT_SHA="unknown", RUN_URL="", INCOMPLETE="false", SUITE_ID="ios-42"):
            file = Path(tmp) / "evidence/results.json"
            file.parent.mkdir()
            for text in [None, "", "null", "[]", '{"tiers":null}', '{"flows":[null]}']:
                if text is not None:
                    file.write_text(text)
                with patch("builtins.print") as output:
                    m.main("publish")
                doc = json.loads(output.call_args.args[0])
                self.assertEqual(0, doc["duration_seconds"])
                self.assertEqual(1, doc["tiers"][0]["failed"])
