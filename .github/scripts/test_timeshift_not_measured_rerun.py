from __future__ import annotations
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timeshift_not_measured_rerun as mod


def _make_failure_entry(method: str, text: str, target: str = "RadioShakeTests", cls: str = "TimeshiftEngineIntegrationTests") -> dict:
    return {
        "targetName": target,
        "testIdentifierString": f"{cls}/{method}()",
        "failureText": text,
    }


def _make_case(method: str, result: str = "Passed", cls: str = "TimeshiftEngineIntegrationTests", failure_messages: list[str] | None = None) -> dict:
    node = {
        "nodeType": "Test Case",
        "name": f"{method}()",
        "nodeIdentifier": f"{cls}/{method}()",
        "result": result,
    }
    if failure_messages:
        node["children"] = [{"nodeType": "Failure Message", "name": msg, "result": "Failed"} for msg in failure_messages]
    return node


def _make_tree(suites: list[tuple[str, list[dict]]], bundle: str = "RadioShakeTests", extra_nodes: list[dict] | None = None) -> dict:
    suite_nodes = [{"nodeType": "Test Suite", "name": sname, "children": cases} for sname, cases in suites]
    if extra_nodes:
        suite_nodes.extend(extra_nodes)
    return {
        "testNodes": [
            {
                "nodeType": "Test Plan",
                "name": "RadioShake",
                "children": [
                    {
                        "nodeType": "Unit test bundle",
                        "name": bundle,
                        "children": suite_nodes,
                    }
                ],
            }
        ]
    }


class TimeshiftNotMeasuredRerunTests(unittest.TestCase):
    def test_eligible_single_not_measured_with_passing_and_skipped_siblings(self):
        msg = "failed - TIMESHIFT-NOT-MEASURED: cbr128 skip back 15 starved (ratio 0.27)"
        summary = {
            "result": "Failed",
            "totalTestCount": 3,
            "passedTests": 1,
            "failedTests": 1,
            "skippedTests": 1,
            "expectedFailures": 0,
            "testFailures": [_make_failure_entry("test_skipBack", msg)],
        }
        tests = _make_tree([
            ("OtherTests", [_make_case("test_ok", "Passed", cls="OtherTests"), _make_case("test_skip", "Skipped", cls="OtherTests")]),
            ("TimeshiftEngineIntegrationTests", [_make_case("test_skipBack", "Failed", failure_messages=[f"TimeshiftEngineIntegrationTests.swift:617: {msg}"])]),
        ])
        methods, _ = mod.find_not_measured_from_xcresult(summary, tests)
        self.assertEqual(methods, ["test_skipBack"])

    def test_eligible_multiple_not_measured_diagnostics_on_one_test_and_multiple_methods_sorted(self):
        msg1 = "failed - TIMESHIFT-NOT-MEASURED: playback failed to refill (ratio 0.25)"
        msg2 = "failed - TIMESHIFT-NOT-MEASURED: second capture starved (ratio 0.30)"
        summary = {
            "result": "Failed",
            "totalTestCount": 2,
            "passedTests": 0,
            "failedTests": 2,
            "skippedTests": 0,
            "expectedFailures": 0,
            "testFailures": [
                _make_failure_entry("test_b", msg1),
                _make_failure_entry("test_b", msg2),
                _make_failure_entry("test_a", msg1),
            ],
        }
        tests = _make_tree([
            ("TimeshiftEngineIntegrationTests", [
                _make_case("test_b", "Failed", failure_messages=[msg1, msg2]),
                _make_case("test_a", "Failed", failure_messages=[msg1]),
            ]),
        ])
        methods, _ = mod.find_not_measured_from_xcresult(summary, tests)
        self.assertEqual(methods, ["test_a", "test_b"])

    def test_ineligible_on_real_assertion_substring_or_other_class_or_target(self):
        real_msg = "XCTAssertEqual failed - not TIMESHIFT-NOT-MEASURED: real bug"
        summary = {
            "result": "Failed",
            "totalTestCount": 1,
            "passedTests": 0,
            "failedTests": 1,
            "skippedTests": 0,
            "expectedFailures": 0,
            "testFailures": [_make_failure_entry("test_a", real_msg)],
        }
        tests = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[real_msg])])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests)[0], [])

        # Wrong class
        nm = "failed - TIMESHIFT-NOT-MEASURED: fake"
        summary_other_cls = dict(summary, testFailures=[_make_failure_entry("test_a", nm, cls="OtherTests")])
        tests_other_cls = _make_tree([("OtherTests", [_make_case("test_a", "Failed", cls="OtherTests", failure_messages=[nm])])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary_other_cls, tests_other_cls)[0], [])

        # Wrong target
        summary_other_target = dict(summary, testFailures=[_make_failure_entry("test_a", nm, target="OtherTarget")])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary_other_target, tests)[0], [])

    def test_ineligible_on_suite_level_crash_or_count_mismatch_or_mixed_failures(self):
        nm = "failed - TIMESHIFT-NOT-MEASURED: starved"
        summary = {
            "result": "Failed",
            "totalTestCount": 1,
            "passedTests": 0,
            "failedTests": 1,
            "skippedTests": 0,
            "expectedFailures": 0,
            "testFailures": [_make_failure_entry("test_a", nm)],
        }
        # Suite-level Failure Message (e.g. crash / setUp)
        tests_crash = _make_tree(
            [("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm])])],
            extra_nodes=[{"nodeType": "Failure Message", "name": "Restarting after unexpected exit"}],
        )
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_crash)[0], [])

        # Count mismatch (truncated run)
        summary_mismatch = dict(summary, totalTestCount=2, passedTests=1)
        tests_one = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm])])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary_mismatch, tests_one)[0], [])

        # One real failure + one not-measured failure on same test
        tests_mixed = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm, "XCTAssertEqual failed"])])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_mixed)[0], [])

        # Nested Failure Message inside a Test Case repetition/configuration child
        nested_case = _make_case("test_a", "Failed", failure_messages=[nm])
        nested_case["children"].append({
            "nodeType": "Repetition",
            "name": "Run 2",
            "children": [{"nodeType": "Failure Message", "name": "XCTAssertEqual failed"}],
        })
        tests_nested = _make_tree([("TimeshiftEngineIntegrationTests", [nested_case])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_nested)[0], [])

        # Nested failed Repetition with NO Failure Message child
        nested_no_msg = _make_case("test_a", "Failed", failure_messages=[nm])
        nested_no_msg["children"].append({"nodeType": "Repetition", "name": "Run 2", "result": "Failed"})
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, _make_tree([("TimeshiftEngineIntegrationTests", [nested_no_msg])]))[0], [])

        # Failed sibling suite without a direct Failure Message
        tests_failed_suite = _make_tree([
            ("OtherTests", []),
            ("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm])]),
        ])
        tests_failed_suite["testNodes"][0]["children"][0]["children"][0]["result"] = "Failed"
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_failed_suite)[0], [])

        # Failed unknown/configuration container without any eligible failed Test Case
        tests_failed_cfg = _make_tree(
            [("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm])])],
            extra_nodes=[{"nodeType": "Test Plan Configuration", "name": "OtherConfig", "result": "Failed", "children": []}],
        )
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_failed_cfg)[0], [])

        # Conflicting nodeIdentifier must not fall back to display name
        bad_id_case = _make_case("test_a", "Failed", failure_messages=[nm])
        bad_id_case["nodeIdentifier"] = "OtherTests/test_a()"
        tests_bad_id = _make_tree([("TimeshiftEngineIntegrationTests", [bad_id_case])])
        self.assertEqual(mod.find_not_measured_from_xcresult(summary, tests_bad_id)[0], [])

        # Duplicate failed Test Case executions for the same method must be rejected
        dup_summary = dict(summary, totalTestCount=2, failedTests=2, testFailures=[_make_failure_entry("test_a", nm), _make_failure_entry("test_a", nm)])
        dup_tests = _make_tree([("TimeshiftEngineIntegrationTests", [
            _make_case("test_a", "Failed", failure_messages=[nm]),
            _make_case("test_a", "Failed", failure_messages=[nm]),
        ])])
        self.assertEqual(mod.find_not_measured_from_xcresult(dup_summary, dup_tests)[0], [])

    def test_verify_original_suite_completed_rejects_truncated_or_aborted_logs(self):
        ok_log = (
            "Test Suite 'RadioShakeTests.xctest' failed at 2026-12-29 12:20:16.394.\n"
            "\t Executed 30 tests, with 1 failure (0 unexpected) in 740.0 (740.1) seconds\n"
            "Failing tests:\n"
            "\tTimeshiftEngineIntegrationTests.test_a()\n"
            "\n"
            "** TEST FAILED **\n"
        )
        self.assertTrue(mod.verify_original_suite_completed(ok_log, 30)[0])
        self.assertFalse(mod.verify_original_suite_completed(ok_log, 31)[0])
        self.assertFalse(mod.verify_original_suite_completed("truncated log\n", 30)[0])
        self.assertFalse(mod.verify_original_suite_completed(ok_log.replace("** TEST FAILED **\n", ""), 30)[0])
        self.assertFalse(mod.verify_original_suite_completed(ok_log + "Restarting after unexpected exit\n", 30)[0])
        self.assertFalse(mod.verify_original_suite_completed(ok_log + "Test runner exited unexpectedly\n", 30)[0])
        self.assertFalse(mod.verify_original_suite_completed(
            "Test Suite 'RadioShakeTests.xctest' failed at 2026-12-29 12:20:16.394.\n"
            "\t Executed 30 tests, with 2 failures (1 unexpected) in 740.0 (740.1) seconds\n"
            "** TEST FAILED **\n",
            30,
        )[0])
        self.assertFalse(mod.verify_original_suite_completed(
            "Test Suite 'RadioShakeTests.xctest' failed at 2026-12-29 12:20:16.394.\n"
            "\t Executed 30 tests, with \n"
            "** TEST FAILED **\n",
            30,
        )[0])
        self.assertFalse(mod.verify_original_suite_completed(
            ok_log + "xcodebuild: error: Failed to write result bundle\n",
            30,
        )[0])
        self.assertFalse(mod.verify_original_suite_completed(ok_log, 30, expected_skipped=1, expected_failure_count=1)[0])
        two_fail_log = (
            "Test Suite 'RadioShakeTests.xctest' failed at 2026-12-29 12:20:16.394.\n"
            "\t Executed 30 tests, with 2 failures (0 unexpected) in 740.0 (740.1) seconds\n"
            "** TEST FAILED **\n"
        )
        self.assertFalse(mod.verify_original_suite_completed(two_fail_log, 30, expected_skipped=0, expected_failure_count=1)[0])
        self.assertTrue(mod.verify_original_suite_completed(two_fail_log, 30, expected_skipped=0, expected_failure_count=2)[0])
        self.assertTrue(mod.verify_build_results_clean({"status": "succeeded", "errorCount": 0, "errors": []})[0])
        self.assertFalse(mod.verify_build_results_clean({"status": "failed", "errorCount": 1, "errors": [{"message": "err"}]})[0])

    def test_verify_rerun_from_xcresult_strict_checks(self):
        ok_summary = {
            "result": "Passed",
            "totalTestCount": 1,
            "passedTests": 1,
            "failedTests": 0,
            "skippedTests": 0,
            "expectedFailures": 0,
            "testFailures": [],
        }
        ok_tests = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Passed")])])
        self.assertTrue(mod.verify_rerun_from_xcresult(ok_summary, ok_tests, ["test_a"]))
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, ok_tests, []))
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, ok_tests, ["test_a", "test_b"]))
        self.assertFalse(mod.verify_rerun_from_xcresult(dict(ok_summary, skippedTests=1, passedTests=0), ok_tests, ["test_a"]))
        self.assertFalse(mod.verify_rerun_from_xcresult(dict(ok_summary, result="Failed"), ok_tests, ["test_a"]))
        self.assertFalse(mod.verify_rerun_from_xcresult(dict(ok_summary, testFailures={}), ok_tests, ["test_a"]))
        wrong_bundle = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Passed")])], bundle="OtherTests")
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, wrong_bundle, ["test_a"]))
        wrong_case = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_b", "Passed")])])
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, wrong_case, ["test_a"]))
        nested_failed_rep = _make_case("test_a", "Passed")
        nested_failed_rep["children"] = [{"nodeType": "Repetition", "name": "Run 1", "result": "Failed"}]
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, _make_tree([("TimeshiftEngineIntegrationTests", [nested_failed_rep])]), ["test_a"]))
        nested_passed_reps = _make_case("test_a", "Passed")
        nested_passed_reps["children"] = [
            {"nodeType": "Repetition", "name": "Run 1", "result": "Passed"},
            {"nodeType": "Repetition", "name": "Run 2", "result": "Passed"},
        ]
        self.assertFalse(mod.verify_rerun_from_xcresult(ok_summary, _make_tree([("TimeshiftEngineIntegrationTests", [nested_passed_reps])]), ["test_a"]))

    def test_run_fresh_simulator_rerun_shuts_down_booted_runs_and_cleans_up(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            rerun_log = Path(tmp) / "rerun.log"
            rerun_xc = Path(tmp) / "rerun.xcresult"
            rerun_xc.mkdir()

            def fake_runner(cmd, **kwargs):
                calls.append((cmd, kwargs.get("timeout")))
                if cmd[:3] == ["xcrun", "simctl", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="UDID-123\n", stderr="")
                if cmd[0] == "xcodebuild":
                    kwargs["stdout"].write("ok\n")
                    return subprocess.CompletedProcess(cmd, 0)
                return subprocess.CompletedProcess(cmd, 0)

            rc = mod.run_fresh_simulator_rerun(["test_a"], "26.5", "/tmp/dd", str(rerun_log), str(rerun_xc), runner=fake_runner)
            self.assertEqual(rc, 0)
            cmds = [c for c, _ in calls]
            self.assertIn(["xcrun", "simctl", "shutdown", "booted"], cmds)
            self.assertIn(["xcrun", "simctl", "boot", "UDID-123"], cmds)
            self.assertIn(["xcrun", "simctl", "bootstatus", "UDID-123", "-b"], cmds)
            self.assertIn(["xcrun", "simctl", "shutdown", "UDID-123"], cmds)
            self.assertIn(["xcrun", "simctl", "delete", "UDID-123"], cmds)
            xb = [(c, t) for c, t in calls if c[0] == "xcodebuild"]
            self.assertEqual(len(xb), 1)
            self.assertIn("test-without-building", xb[0][0])
            self.assertIn("-only-testing:RadioShakeTests/TimeshiftEngineIntegrationTests/test_a", xb[0][0])
            self.assertEqual(xb[0][1], 900)

    def test_cleanup_runs_delete_even_when_bootstatus_and_shutdown_raise(self):
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            def failing_runner(cmd, **kwargs):
                calls.append(cmd)
                if cmd[:3] == ["xcrun", "simctl", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="UDID-ERR\n", stderr="")
                if cmd[:3] == ["xcrun", "simctl", "bootstatus"]:
                    raise subprocess.TimeoutExpired(cmd, 300)
                if cmd[:3] == ["xcrun", "simctl", "shutdown"] and cmd[3] == "UDID-ERR":
                    raise RuntimeError("shutdown failed")
                return subprocess.CompletedProcess(cmd, 0)

            with self.assertRaises(subprocess.TimeoutExpired):
                mod.run_fresh_simulator_rerun(["test_a"], "26.5", "/tmp/dd", str(Path(tmp) / "r.log"), str(Path(tmp) / "r.xcresult"), runner=failing_runner)
            self.assertIn(["xcrun", "simctl", "delete", "UDID-ERR"], calls)

    def test_main_end_to_end_pass_setup_failure_and_nonzero_rerun_exit(self):
        nm = "failed - TIMESHIFT-NOT-MEASURED: starved"
        orig_summary = {
            "result": "Failed", "totalTestCount": 1, "passedTests": 0, "failedTests": 1,
            "skippedTests": 0, "expectedFailures": 0, "testFailures": [_make_failure_entry("test_a", nm)],
        }
        orig_tests = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Failed", failure_messages=[nm])])])
        rerun_summary = {
            "result": "Passed", "totalTestCount": 1, "passedTests": 1, "failedTests": 0,
            "skippedTests": 0, "expectedFailures": 0, "testFailures": [],
        }
        rerun_tests = _make_tree([("TimeshiftEngineIntegrationTests", [_make_case("test_a", "Passed")])])

        with tempfile.TemporaryDirectory() as tmp:
            orig_xc = Path(tmp) / "orig.xcresult"
            orig_xc.mkdir()
            orig_log = Path(tmp) / "orig.log"
            orig_log.write_text(
                "Test Suite 'RadioShakeTests.xctest' failed at 2026-12-29 12:20:16.394.\n"
                "\t Executed 1 test, with 1 failure (0 unexpected) in 10.0 (10.1) seconds\n"
                "** TEST FAILED **\n",
                encoding="utf-8",
            )
            rerun_xc = Path(tmp) / "rerun.xcresult"
            summary = Path(tmp) / "summary.md"

            def ok_runner(cmd, **kwargs):
                if cmd[:2] == ["xcrun", "xcresulttool"]:
                    if cmd[3] == "build-results":
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"status": "succeeded", "errorCount": 0, "errors": []}), stderr="")
                    kind = cmd[4]
                    path = cmd[6]
                    payload = (orig_summary if kind == "summary" else orig_tests) if path == str(orig_xc) else (rerun_summary if kind == "summary" else rerun_tests)
                    return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
                if cmd[:3] == ["xcrun", "simctl", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="UDID-999\n", stderr="")
                if cmd[0] == "xcodebuild":
                    rerun_xc.mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 0)
                return subprocess.CompletedProcess(cmd, 0)

            rc = mod.main([
                "--xcresult", str(orig_xc), "--log", str(orig_log), "--rerun-log", str(Path(tmp) / "r.log"),
                "--rerun-xcresult", str(rerun_xc), "--sim-os", "26.5", "--derived-data", "/tmp/dd", "--summary", str(summary),
            ], runner=ok_runner)
            self.assertEqual(rc, 0)
            self.assertIn("PASSED on fresh-simulator rerun", summary.read_text(encoding="utf-8"))

            # Truncated original log must reject rerun even when xcresult counts self-agree
            trunc_log = Path(tmp) / "trunc.log"
            trunc_log.write_text("incomplete output\n", encoding="utf-8")
            rc_trunc = mod.main([
                "--xcresult", str(orig_xc), "--log", str(trunc_log), "--rerun-log", str(Path(tmp) / "r.log"),
                "--rerun-xcresult", str(rerun_xc), "--sim-os", "26.5", "--derived-data", "/tmp/dd", "--summary", str(summary),
            ], runner=ok_runner)
            self.assertEqual(rc_trunc, 1)

            # Nonzero xcodebuild exit must fail even if rerun xcresult looks passed
            def nonzero_xb_runner(cmd, **kwargs):
                if cmd[0] == "xcodebuild":
                    rerun_xc.mkdir(exist_ok=True)
                    return subprocess.CompletedProcess(cmd, 65)
                return ok_runner(cmd, **kwargs)

            rc_nz = mod.main([
                "--xcresult", str(orig_xc), "--log", str(orig_log), "--rerun-log", str(Path(tmp) / "r.log"),
                "--rerun-xcresult", str(rerun_xc), "--sim-os", "26.5", "--derived-data", "/tmp/dd", "--summary", str(summary),
            ], runner=nonzero_xb_runner)
            self.assertEqual(rc_nz, 1)

            # Setup failure writes clear pre-execution summary
            summary_setup = Path(tmp) / "summary_setup.md"
            def fail_create(cmd, **kwargs):
                if cmd[:3] == ["xcrun", "simctl", "create"]:
                    raise subprocess.CalledProcessError(1, cmd, stderr="Unable to create device")
                return ok_runner(cmd, **kwargs)

            rc_setup = mod.main([
                "--xcresult", str(orig_xc), "--log", str(orig_log), "--rerun-log", str(Path(tmp) / "r.log"),
                "--rerun-xcresult", str(rerun_xc), "--sim-os", "26.5", "--derived-data", "/tmp/dd", "--summary", str(summary_setup),
            ], runner=fail_create)
            self.assertEqual(rc_setup, 1)
            text = summary_setup.read_text(encoding="utf-8")
            self.assertIn("FAILED before execution", text)
            self.assertIn("Unable to create device", text)


if __name__ == "__main__":
    unittest.main()
