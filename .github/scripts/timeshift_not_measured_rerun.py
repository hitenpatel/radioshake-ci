#!/usr/bin/env python3
"""Rerun only TIMESHIFT-NOT-MEASURED unit tests once in a fresh simulator (RAD-148).

A real unit test failure, crash, truncated suite, or non-XCTest failure is never rerun.
Eligibility and rerun verification read structured xcresulttool JSON (with a suite-completion
check against the original xcodebuild log) and fail closed unless ALL of the following hold:
1. Original xcresult summary reports result == "Failed" with reconciled test counts.
2. Every failed Test Case and every testFailures entry belongs to
   RadioShakeTests / TimeshiftEngineIntegrationTests and every failure message starts
   with "failed - TIMESHIFT-NOT-MEASURED:".
3. No suite-level or non-case Failure Message exists in the test tree.
4. Rerun exits 0 and its xcresult summary + test tree confirm every requested method
   passed once with 0 failures and 0 skips.
"""
from __future__ import annotations
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ALLOWED_TARGET = "RadioShakeTests"
ALLOWED_BUNDLES = frozenset({ALLOWED_TARGET, f"{ALLOWED_TARGET}.xctest"})
ALLOWED_CLASS = "TimeshiftEngineIntegrationTests"
EXACT_PREFIX = "failed - TIMESHIFT-NOT-MEASURED:"
FILE_LINE_NOT_MEASURED_RE = re.compile(r"^[^\s:]+\.swift:[0-9]+:\s+failed - TIMESHIFT-NOT-MEASURED:")
ALLOWED_TEST_ID_RE = re.compile(
    rf"^(?:{ALLOWED_TARGET}/)?{ALLOWED_CLASS}/(?P<method>[A-Za-z0-9_]+)\(\)$"
)
METHOD_NAME_RE = re.compile(r"^(?P<method>[A-Za-z0-9_]+)(?:\(\))?$")
BUNDLE_FAILED_RE = re.compile(
    rf"^Test Suite '{ALLOWED_TARGET}\.xctest' failed at [0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}}\.[0-9]+\.$"
)
EXECUTED_SUMMARY_RE = re.compile(
    r"^\s*Executed (?P<total>[0-9]+) tests?, with (?:(?P<skipped>[0-9]+) tests? skipped and )?"
    r"(?P<failures>[0-9]+) failures? \((?P<unexpected>[0-9]+) unexpected\) in [0-9.]+ \([0-9.]+\) seconds$"
)
ABORT_MARKERS = (
    "Restarting after unexpected exit",
    "Early unexpected exit",
    "exited unexpectedly",
    "xcodebuild: error:",
    "** BUILD FAILED **",
    "** TEST BUILD FAILED **",
    "The following build commands failed:",
)


def _is_nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _is_not_measured_message(text) -> bool:
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    return stripped.startswith(EXACT_PREFIX) or bool(FILE_LINE_NOT_MEASURED_RE.match(stripped))


def _extract_allowed_method(node: dict) -> str | None:
    ident = node.get("nodeIdentifier")
    if ident is not None:
        if not isinstance(ident, str):
            return None
        m = ALLOWED_TEST_ID_RE.match(ident.strip())
        return m.group("method") if m else None
    name = node.get("name")
    if isinstance(name, str):
        m = METHOD_NAME_RE.match(name.strip())
        if m:
            return m.group("method")
    return None


def _collect_failure_messages(node: dict) -> list[dict]:
    """Recursively collect all Failure Message descendants of a Test Case node.

    Raises ValueError if any nested descendant reports Failed/Failure without its own Failure Message.
    """
    found = []
    children = node.get("children")
    if children is None:
        return found
    if not isinstance(children, list):
        raise ValueError("non-list children under Test Case")
    for child in children:
        if not isinstance(child, dict):
            raise ValueError("non-object child under Test Case")
        if child.get("nodeType") == "Failure Message":
            found.append(child)
        else:
            nested = _collect_failure_messages(child)
            if child.get("result") in ("Failed", "Failure") and not nested:
                raise ValueError(f"failed descendant {child.get('nodeType')!r} has no Failure Message")
            found.extend(nested)
    return found


def _has_unclean_rerun_descendant(node: dict) -> bool:
    """Return True if a rerun Test Case has any failure, skip, or repetition descendant."""
    children = node.get("children")
    if children is None:
        return False
    if not isinstance(children, list):
        raise ValueError("non-list children under Test Case")
    for child in children:
        if not isinstance(child, dict):
            raise ValueError("non-object child under Test Case")
        if child.get("nodeType") in ("Failure Message", "Repetition"):
            return True
        if child.get("result") in ("Failed", "Failure", "Skipped"):
            return True
        if _has_unclean_rerun_descendant(child):
            return True
    return False


def verify_original_suite_completed(
    log_text: str,
    expected_total: int,
    expected_skipped: int = 0,
    expected_failure_count: int = 1,
) -> tuple[bool, str]:
    """Independently verify from xcodebuild console output that RadioShakeTests.xctest completed cleanly to ** TEST FAILED **."""
    awaiting_summary = False
    completed_summary = None
    saw_test_failed_banner = False
    for line in log_text.splitlines():
        for marker in ABORT_MARKERS:
            if marker in line:
                return False, f"suite abort or Xcode error marker present ({marker!r}); never rerun"
        if awaiting_summary:
            m = EXECUTED_SUMMARY_RE.match(line)
            if not m:
                return False, "RadioShakeTests.xctest completion missing full Executed summary; never rerun"
            if int(m.group("unexpected")) != 0:
                return False, f"RadioShakeTests.xctest reported {m.group('unexpected')} unexpected failure(s); never rerun"
            completed_summary = (
                int(m.group("total")),
                int(m.group("skipped") or 0),
                int(m.group("failures")),
            )
            awaiting_summary = False
            continue
        if BUNDLE_FAILED_RE.match(line):
            if completed_summary is not None:
                return False, "duplicate RadioShakeTests.xctest completion; never rerun"
            awaiting_summary = True
            continue
        if line.strip() == "** TEST FAILED **":
            if completed_summary is None:
                return False, "** TEST FAILED ** appeared before RadioShakeTests.xctest completed; never rerun"
            saw_test_failed_banner = True
    if awaiting_summary or completed_summary is None:
        return False, "RadioShakeTests.xctest did not print a completed suite summary in log; never rerun"
    if not saw_test_failed_banner:
        return False, "original xcodebuild log did not reach ** TEST FAILED **; never rerun"
    c_total, c_skipped, c_failures = completed_summary
    if c_total != expected_total:
        return False, f"log suite Executed total ({c_total}) != xcresult total ({expected_total}); never rerun"
    if c_skipped != expected_skipped:
        return False, f"log suite skipped ({c_skipped}) != xcresult skipped ({expected_skipped}); never rerun"
    if c_failures != expected_failure_count:
        return False, f"log suite failures ({c_failures}) != xcresult testFailures count ({expected_failure_count}); never rerun"
    return True, "suite completed"


def load_xcresult_build_results(xcresult_path: str, runner=subprocess.run) -> dict:
    proc = runner(
        ["xcrun", "xcresulttool", "get", "build-results", "--path", xcresult_path],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise ValueError("xcresulttool build-results returned non-object JSON")
    return data


def verify_build_results_clean(build_results: dict) -> tuple[bool, str]:
    """Confirm build-results reported succeeded with 0 build/action errors."""
    if not isinstance(build_results, dict):
        return False, "malformed build-results JSON; never rerun"
    if build_results.get("status") != "succeeded":
        return False, f"build-results status is {build_results.get('status')!r}, not 'succeeded'; never rerun"
    if build_results.get("errorCount") != 0 or type(build_results.get("errorCount")) is not int:
        return False, f"build-results errorCount is {build_results.get('errorCount')!r}; never rerun"
    errors = build_results.get("errors")
    if errors is not None and (not isinstance(errors, list) or len(errors) != 0):
        return False, "build-results contains non-empty errors; never rerun"
    return True, "build-results clean"


def load_xcresult_json(xcresult_path: str, kind: str, runner=subprocess.run) -> dict:
    proc = runner(
        ["xcrun", "xcresulttool", "get", "test-results", kind, "--path", xcresult_path],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        raise ValueError(f"xcresulttool {kind} returned non-object JSON")
    return data


def _walk_test_nodes(nodes: list, bundle: str | None = None, suite: str | None = None):
    """Yield (node, bundle, suite) for every node in the testNodes tree."""
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError("non-object node in testNodes")
        ntype = node.get("nodeType")
        name = node.get("name")
        next_bundle = bundle
        next_suite = suite
        if ntype in ("Unit test bundle", "UI test bundle", "Test Bundle", "Test Target") and isinstance(name, str):
            next_bundle = name
        elif ntype in ("Test Suite", "Test Class") and isinstance(name, str):
            next_suite = name
        yield node, next_bundle, next_suite
        children = node.get("children")
        if children is not None:
            if not isinstance(children, list):
                raise ValueError("non-list children in testNodes")
            if ntype != "Test Case":
                yield from _walk_test_nodes(children, next_bundle, next_suite)


def _node_has_eligible_failed_case(node: dict, bundle: str | None, suite: str | None) -> bool:
    """Return True iff node is or contains a failed Test Case inside ALLOWED_BUNDLES/ALLOWED_CLASS."""
    ntype = node.get("nodeType")
    name = node.get("name")
    next_bundle = name if ntype in ("Unit test bundle", "UI test bundle", "Test Bundle", "Test Target") and isinstance(name, str) else bundle
    next_suite = name if ntype in ("Test Suite", "Test Class") and isinstance(name, str) else suite
    if ntype == "Test Case":
        return (
            node.get("result") in ("Failed", "Failure")
            and next_bundle in ALLOWED_BUNDLES
            and next_suite == ALLOWED_CLASS
        )
    children = node.get("children") or []
    if not isinstance(children, list):
        return False
    return any(isinstance(c, dict) and _node_has_eligible_failed_case(c, next_bundle, next_suite) for c in children)


def find_not_measured_from_xcresult(summary: dict, tests: dict):
    """Return (eligible_methods_sorted, reason). Empty list means not eligible."""
    if not isinstance(summary, dict) or not isinstance(tests, dict):
        return [], "malformed xcresult JSON; never rerun"
    if summary.get("result") != "Failed":
        return [], f"xcresult summary result is {summary.get('result')!r}, not 'Failed'; never rerun"

    total = summary.get("totalTestCount")
    passed = summary.get("passedTests")
    failed = summary.get("failedTests")
    skipped = summary.get("skippedTests")
    expected_failures = summary.get("expectedFailures", 0)
    if not all(_is_nonneg_int(v) for v in (total, passed, failed, skipped, expected_failures)):
        return [], "xcresult summary counts missing or invalid; never rerun"
    if total < 1 or failed < 1:
        return [], f"xcresult summary has total={total}, failed={failed}; never rerun"
    if passed + failed + skipped + expected_failures != total:
        return [], "xcresult summary counts do not sum to totalTestCount; never rerun"

    test_failures = summary.get("testFailures")
    if not isinstance(test_failures, list) or not test_failures:
        return [], "xcresult summary has no testFailures entries; never rerun"

    summary_failed_methods = set()
    for entry in test_failures:
        if not isinstance(entry, dict):
            return [], "malformed entry in testFailures; never rerun"
        target = entry.get("targetName")
        if target != ALLOWED_TARGET:
            return [], f"failure outside {ALLOWED_TARGET} ({target!r}); never rerun"
        ident = entry.get("testIdentifierString")
        m = ALLOWED_TEST_ID_RE.match(ident.strip()) if isinstance(ident, str) else None
        if not m:
            return [], f"failure outside {ALLOWED_CLASS} ({ident!r}); never rerun"
        if not _is_not_measured_message(entry.get("failureText")):
            return [], f"real failure in {ident}: {str(entry.get('failureText'))[:80]}; never rerun"
        summary_failed_methods.add(m.group("method"))

    root_nodes = tests.get("testNodes")
    if not isinstance(root_nodes, list) or not root_nodes:
        return [], "xcresult testNodes missing or empty; never rerun"

    case_total = case_passed = case_failed = case_skipped = case_expected = 0
    node_failed_methods = set()
    try:
        for node, bundle, suite in _walk_test_nodes(root_nodes):
            ntype = node.get("nodeType")
            if ntype == "Failure Message":
                return [], f"non-case failure message present ({str(node.get('name'))[:80]}); never rerun"
            if ntype != "Test Case":
                if node.get("result") in ("Failed", "Failure") and not _node_has_eligible_failed_case(node, bundle, suite):
                    return [], f"failed {ntype!r} node ({node.get('name')!r}) has no eligible failed Test Case; never rerun"
                continue
            case_total += 1
            res = node.get("result")
            failure_msgs = _collect_failure_messages(node)
            if res in ("Passed", "Success"):
                if failure_msgs:
                    return [], "passing Test Case has Failure Message child; never rerun"
                case_passed += 1
            elif res == "Skipped":
                if failure_msgs:
                    return [], "skipped Test Case has Failure Message child; never rerun"
                case_skipped += 1
            elif res == "Expected Failure":
                case_expected += 1
            elif res in ("Failed", "Failure"):
                if bundle not in ALLOWED_BUNDLES or suite != ALLOWED_CLASS:
                    return [], f"failed Test Case outside {ALLOWED_TARGET}.{ALLOWED_CLASS} ({bundle}/{suite}); never rerun"
                method = _extract_allowed_method(node)
                if not method:
                    return [], f"could not parse failed Test Case identifier ({node.get('nodeIdentifier')!r}); never rerun"
                if not failure_msgs:
                    return [], f"failed Test Case {method} has no Failure Message child; never rerun"
                for fm in failure_msgs:
                    if not _is_not_measured_message(fm.get("name")):
                        return [], f"real failure in {method}: {str(fm.get('name'))[:80]}; never rerun"
                if method in node_failed_methods:
                    return [], f"duplicate failed Test Case execution for {method}; never rerun"
                case_failed += 1
                node_failed_methods.add(method)
            else:
                return [], f"unrecognized Test Case result {res!r}; never rerun"
    except ValueError as exc:
        return [], f"malformed testNodes ({exc}); never rerun"

    if (case_total, case_passed, case_failed, case_skipped, case_expected) != (total, passed, failed, skipped, expected_failures):
        return [], (
            f"testNodes counts {(case_total, case_passed, case_failed, case_skipped, case_expected)} "
            f"!= summary counts {(total, passed, failed, skipped, expected_failures)}; never rerun"
        )
    if node_failed_methods != summary_failed_methods or not node_failed_methods:
        return [], f"failed test set mismatch (nodes={sorted(node_failed_methods)}, summary={sorted(summary_failed_methods)}); never rerun"
    return sorted(node_failed_methods), "all failures are TIMESHIFT-NOT-MEASURED"


def verify_rerun_from_xcresult(summary: dict, tests: dict, methods: list[str]) -> bool:
    """Confirm every requested method passed once with 0 failures and 0 skips."""
    if not methods or len(methods) != len(set(methods)):
        return False
    if not isinstance(summary, dict) or not isinstance(tests, dict):
        return False
    if summary.get("result") != "Passed":
        return False
    expected = len(methods)
    counts = (
        summary.get("totalTestCount"),
        summary.get("passedTests"),
        summary.get("failedTests"),
        summary.get("skippedTests"),
        summary.get("expectedFailures", 0),
    )
    if not all(_is_nonneg_int(v) for v in counts):
        return False
    if counts != (expected, expected, 0, 0, 0):
        return False
    tf = summary.get("testFailures")
    if tf is not None and (not isinstance(tf, list) or len(tf) != 0):
        return False
    root_nodes = tests.get("testNodes")
    if not isinstance(root_nodes, list) or not root_nodes:
        return False

    passed_methods = []
    try:
        for node, bundle, suite in _walk_test_nodes(root_nodes):
            ntype = node.get("nodeType")
            if ntype == "Failure Message":
                return False
            if node.get("result") in ("Failed", "Failure"):
                return False
            if ntype != "Test Case":
                continue
            if node.get("result") not in ("Passed", "Success"):
                return False
            if bundle not in ALLOWED_BUNDLES or suite != ALLOWED_CLASS:
                return False
            if _has_unclean_rerun_descendant(node):
                return False
            method = _extract_allowed_method(node)
            if not method:
                return False
            passed_methods.append(method)
    except ValueError:
        return False

    return len(passed_methods) == expected and set(passed_methods) == set(methods)


def write_summary(summary_path: str | None, methods: list[str], passed: bool, note: str = "", setup_failed: bool = False) -> None:
    if not summary_path:
        return
    if setup_failed:
        heading = "### Timeshift not-measured rerun (FAILED before execution)"
        intro = "Tests eligible for fresh-simulator rerun (`TIMESHIFT-NOT-MEASURED`), but fresh simulator setup failed:"
    else:
        status = "PASSED on fresh-simulator rerun" if passed else "FAILED on fresh-simulator rerun"
        heading = f"### Timeshift not-measured rerun ({status})"
        intro = "Only tests that failed solely with `TIMESHIFT-NOT-MEASURED` (CoreAudio overload) were rerun once in a fresh simulator:"
    lines = [heading, "", intro, ""]
    for m in methods:
        lines.append(f"- `{ALLOWED_TARGET}/{ALLOWED_CLASS}/{m}`")
    if note:
        lines.extend(["", note])
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def run_fresh_simulator_rerun(
    methods: list[str],
    sim_os: str,
    derived_data: str,
    rerun_log: str,
    rerun_xcresult: str,
    device_type: str = "com.apple.CoreSimulator.SimDeviceType.iPhone-17",
    runner=subprocess.run,
) -> int:
    runtime = f"com.apple.CoreSimulator.SimRuntime.iOS-{sim_os.replace('.', '-')}"
    runner(["xcrun", "simctl", "shutdown", "booted"], check=False, timeout=60)
    created = runner(
        ["xcrun", "simctl", "create", "TimeshiftNotMeasuredRerun", device_type, runtime],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    udid = created.stdout.strip()
    if not udid:
        raise RuntimeError("xcrun simctl create returned empty UDID")
    try:
        runner(["xcrun", "simctl", "boot", udid], check=False, timeout=60)
        runner(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True, timeout=300)
        xcresult_path = Path(rerun_xcresult)
        if xcresult_path.exists():
            if xcresult_path.suffix != ".xcresult":
                raise ValueError(f"refusing to delete non-.xcresult path: {xcresult_path}")
            shutil.rmtree(xcresult_path)
        cmd = [
            "xcodebuild", "test-without-building",
            "-project", "RadioShake.xcodeproj",
            "-scheme", "RadioShake",
            "-configuration", "Debug",
            "-destination", f"platform=iOS Simulator,id={udid}",
            "-derivedDataPath", derived_data,
            "-resultBundlePath", rerun_xcresult,
        ]
        for m in methods:
            cmd.append(f"-only-testing:{ALLOWED_TARGET}/{ALLOWED_CLASS}/{m}")
        cmd.append("CODE_SIGNING_ALLOWED=NO")
        Path(rerun_log).parent.mkdir(parents=True, exist_ok=True)
        with open(rerun_log, "w", encoding="utf-8") as log_file:
            try:
                proc = runner(cmd, stdout=log_file, stderr=subprocess.STDOUT, check=False, timeout=900)
            except subprocess.TimeoutExpired:
                return 124
        return proc.returncode
    finally:
        for action in ("shutdown", "delete"):
            try:
                res = runner(["xcrun", "simctl", action, udid], check=False, timeout=60)
                if getattr(res, "returncode", 0) != 0:
                    print(f"TIMESHIFT-RERUN: warning: simctl {action} {udid} exited {res.returncode}", file=sys.stderr)
            except Exception as cleanup_exc:
                print(f"TIMESHIFT-RERUN: warning: simctl {action} {udid} raised {cleanup_exc}", file=sys.stderr)


def main(argv=None, runner=subprocess.run) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--xcresult", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--rerun-log", required=True)
    parser.add_argument("--rerun-xcresult", required=True)
    parser.add_argument("--sim-os", required=True)
    parser.add_argument("--derived-data", required=True)
    parser.add_argument("--device-type", default="com.apple.CoreSimulator.SimDeviceType.iPhone-17")
    parser.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = parser.parse_args(argv)

    if not Path(args.xcresult).exists():
        print(f"TIMESHIFT-RERUN: skipped, xcresult missing: {args.xcresult}", file=sys.stderr)
        return 1
    if not Path(args.log).is_file():
        print(f"TIMESHIFT-RERUN: skipped, log missing: {args.log}", file=sys.stderr)
        return 1

    try:
        orig_build = load_xcresult_build_results(args.xcresult, runner=runner)
        orig_summary = load_xcresult_json(args.xcresult, "summary", runner=runner)
        orig_tests = load_xcresult_json(args.xcresult, "tests", runner=runner)
    except Exception as exc:
        detail = getattr(exc, "stderr", "") or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        print(f"TIMESHIFT-RERUN: not eligible (failed to read original xcresult: {exc} {detail.strip()})", file=sys.stderr)
        return 1

    build_ok, build_reason = verify_build_results_clean(orig_build)
    if not build_ok:
        print(f"TIMESHIFT-RERUN: not eligible ({build_reason})")
        return 1

    methods, reason = find_not_measured_from_xcresult(orig_summary, orig_tests)
    if not methods:
        print(f"TIMESHIFT-RERUN: not eligible ({reason})")
        return 1

    completed_ok, completed_reason = verify_original_suite_completed(
        Path(args.log).read_text(encoding="utf-8", errors="replace"),
        orig_summary["totalTestCount"],
        orig_summary["skippedTests"],
        len(orig_summary["testFailures"]),
    )
    if not completed_ok:
        print(f"TIMESHIFT-RERUN: not eligible ({completed_reason})")
        return 1

    print(f"TIMESHIFT-RERUN: rerunning {len(methods)} not-measured test(s) once in a fresh simulator: {', '.join(methods)}")
    try:
        rc = run_fresh_simulator_rerun(
            methods,
            args.sim_os,
            args.derived_data,
            args.rerun_log,
            args.rerun_xcresult,
            device_type=args.device_type,
            runner=runner,
        )
    except Exception as exc:
        detail = getattr(exc, "stderr", "") or ""
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        msg = f"{exc} {detail.strip()}".strip()
        write_summary(args.summary, methods, False, note=f"Fresh simulator setup failed: {msg}", setup_failed=True)
        print(f"TIMESHIFT-RERUN: FAILED during fresh simulator setup: {msg}", file=sys.stderr)
        return 1

    passed = False
    if rc == 0 and Path(args.rerun_xcresult).exists():
        try:
            rerun_summary = load_xcresult_json(args.rerun_xcresult, "summary", runner=runner)
            rerun_tests = load_xcresult_json(args.rerun_xcresult, "tests", runner=runner)
            passed = verify_rerun_from_xcresult(rerun_summary, rerun_tests, methods)
        except Exception as exc:
            print(f"TIMESHIFT-RERUN: failed to verify rerun xcresult: {exc}", file=sys.stderr)
            passed = False

    write_summary(args.summary, methods, passed)
    if passed:
        print(f"TIMESHIFT-RERUN: PASSED on fresh-simulator rerun for {', '.join(methods)}")
        return 0
    if Path(args.rerun_log).is_file():
        for line in Path(args.rerun_log).read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
            print(line)
    print(f"TIMESHIFT-RERUN: FAILED on fresh-simulator rerun (exit {rc}) for {', '.join(methods)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
