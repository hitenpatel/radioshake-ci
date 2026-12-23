import hashlib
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

    def test_build_identity_and_evidence(self):
        commands = "\n".join(s.get("run", "") for s in self.steps)
        self.assertIn("ios_maestro.py before", commands)
        self.assertIn("ios_maestro.py after", commands)
        self.assertLess(commands.index("ios_maestro.py before"), commands.index("./gradlew"))
        self.assertLess(commands.index("ios_maestro.py after"), commands.index("xcodebuild build"))
        self.assertIn("ios_maestro.py manifest", commands)
        self.assertIn("ios_diagnostic.py scan", commands)
        upload, = [s for s in self.steps if s.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual({"key.enc", "bundle.tgz.enc"},
                         {Path(p).name for p in upload["with"]["path"].splitlines()})
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(upload["with"]["retention-days"], 14)
        self.assertIn("/v1/runs", commands)
        self.assertNotIn("/v1/suites", commands)
        self.assertNotIn(" | MAESTRO_VERSION=", commands)
        self.assertIn("simctl shutdown", commands[commands.index("maestro_runner.py"):])

    def test_manifest_records_generated_content_and_source_commit(self):
        import ios_maestro as m
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", "-C", tmp, *args], text=True).strip()
            git("init", "-q")
            plist = root / "ios/App/Info.plist"
            plist.parent.mkdir(parents=True)
            plist.write_text("original")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
            sha = git("rev-parse", "HEAD")
            scopes = ["ios", "shared"]
            before = m.snapshot(root, scopes, sha, pristine=True)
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
                      flows=[dict(id="smoke", status="passed")],
                      tiers=[dict(name="smoke", passed=1, failed=0, total=1, failed_flows=[])])
        payload = m.payload(result, False)
        self.assertEqual("simulator", payload["execution_target"])
        self.assertEqual("ios", payload["platform"])
        self.assertNotIn("half", payload)
        self.assertEqual(result["tiers"], payload["tiers"])
        self.assertEqual(9, payload["duration_seconds"])
        self.assertEqual("infra", m.payload(result, True)["tiers"][-1]["name"])
        result["flows"][0]["status"] = "flaky"
        result["tiers"][0].update(passed=0, failed=1, failed_flows=["smoke"])
        self.assertEqual(1, m.payload(result, False)["tiers"][0]["failed"])
