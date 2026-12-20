"""Unit tests for a11y_audit.py (class discovery, ipadAudit check, and iPad log verification)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(SCRIPT_DIR, "a11y_audit.py")
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import a11y_audit


IPAD_PASSES = [
    "ipadDefaultLight",
    "ipadAx5DarkBold",
    "ipadLandscapeDefaultLight",
    "ipadLandscapeAx5DarkBold",
]

FIVE_CLASSES = {
    "A11yAuditHomeUITests": ["home", "favorites"],
    "A11yAuditBrowseUITests": ["browse", "search"],
    "A11yAuditPlayerUITests": ["player", "queue"],
    "A11yAuditPodcastsUITests": ["podcasts", "episodes"],
    "A11yAuditSettingsUITests": ["settings"],
}


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-I", SCRIPT, *args],
        capture_output=True,
        text=True,
    )


class MethodNameTests(unittest.TestCase):
    def test_method_names_by_matrix(self):
        self.assertEqual(a11y_audit.method_name("gate", "defaultLight"), "testGateDefaultLight")
        self.assertEqual(a11y_audit.method_name("gate", "ax5DarkBold"), "testGateAx5DarkBold")
        self.assertEqual(a11y_audit.method_name("full", "defaultDark"), "testFullDefaultDark")
        self.assertEqual(a11y_audit.method_name("ipad", "ipadDefaultLight"), "testIpadDefaultLight")
        self.assertEqual(a11y_audit.method_name("ipad", "ipadLandscapeAx5DarkBold"), "testIpadLandscapeAx5DarkBold")

    def test_rejects_bad_matrix_or_pass(self):
        with self.assertRaises(ValueError):
            a11y_audit.method_name("other", "defaultLight")
        with self.assertRaises(ValueError):
            a11y_audit.method_name("ipad", "ipad-bad")


class DiscoverClassesTests(unittest.TestCase):
    def _write_files(self, d, files):
        for name, body in files.items():
            with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
                fh.write(body + "\n")

    def test_selects_only_classes_declaring_method(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_files(tmp, {
                "A11yAuditHomeUITests.swift": (
                    "@MainActor final class A11yAuditHomeUITests: XCTestCase {\n"
                    "    func testGateDefaultLight() {}\n"
                    "    func testIpadDefaultLight() {}\n"
                    "}\n"
                ),
                "A11yAuditPhoneOnlyUITests.swift": (
                    "final class A11yAuditPhoneOnlyUITests: XCTestCase {\n"
                    "    func testGateDefaultLight() {}\n"
                    "}\n"
                ),
                "A11yAuditCommentedUITests.swift": (
                    "final class A11yAuditCommentedUITests: XCTestCase {\n"
                    "    // func testIpadDefaultLight() {}\n"
                    "}\n"
                ),
                "A11yAuditNonFinalUITests.swift": (
                    "class A11yAuditNonFinalUITests: XCTestCase {\n"
                    "    func testIpadDefaultLight() {}\n"
                    "}\n"
                ),
                "A11yAuditHelperUITests.swift": (
                    "final class A11yAuditHelperUITests: XCTestCase {\n"
                    "    func testGateDefaultLight() {}\n"
                    "}\n"
                    "final class Helper {\n"
                    "    func testIpadDefaultLight() {}\n"
                    "}\n"
                ),
            })
            matched_ipad, has_ipad = a11y_audit.discover_classes(tmp, "testIpadDefaultLight")
            self.assertEqual(matched_ipad, ["A11yAuditHomeUITests"])
            self.assertTrue(has_ipad)
            matched_gate, _ = a11y_audit.discover_classes(tmp, "testGateDefaultLight")
            self.assertEqual(
                matched_gate,
                ["A11yAuditHelperUITests", "A11yAuditHomeUITests", "A11yAuditPhoneOnlyUITests"],
            )

    def test_supports_attributes_and_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_files(tmp, {
                "A11yAuditExtUITests.swift": (
                    "  @available(iOS 17, *) @MainActor\n"
                    "  final class A11yAuditExtUITests: XCTestCase {}\n"
                    "  extension A11yAuditExtUITests {\n"
                    "      func testIpadAx5DarkBold() async throws {}\n"
                    "  }\n"
                ),
            })
            matched, has_ipad = a11y_audit.discover_classes(tmp, "testIpadAx5DarkBold")
            self.assertEqual(matched, ["A11yAuditExtUITests"])
            self.assertTrue(has_ipad)


class CheckClassesCliTests(unittest.TestCase):
    def _setup_tree(self, tmp, swift_files, inventory=None):
        a11y_dir = os.path.join(tmp, "a11y_tests")
        os.makedirs(a11y_dir)
        for name, body in swift_files.items():
            with open(os.path.join(a11y_dir, name), "w", encoding="utf-8") as fh:
                fh.write(body + "\n")
        inv_path = os.path.join(tmp, "inventory.json")
        if inventory is not None:
            with open(inv_path, "w", encoding="utf-8") as fh:
                if isinstance(inventory, str):
                    fh.write(inventory)
                else:
                    json.dump(inventory, fh)
        out_path = os.path.join(tmp, "github_output")
        return a11y_dir, inv_path, out_path

    def test_ipad_without_testIpad_sets_present_false_with_notice_even_when_inventory_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                "A11yAuditHomeUITests.swift": (
                    "final class A11yAuditHomeUITests: XCTestCase {\n"
                    "    func testGateDefaultLight() {}\n"
                    "}\n"
                ),
            }
            a11y_dir, inv_path, out_path = self._setup_tree(tmp, files, inventory={"screens": []})
            r = run_cli(
                "check-classes",
                "--a11y-dir", a11y_dir,
                "--inventory", inv_path,
                "--matrix", "ipad",
                "--pass", "ipadDefaultLight",
                "--github-output", out_path,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("::notice::", r.stdout)
            self.assertEqual(open(out_path, encoding="utf-8").read().strip(), "present=false")

    def test_ipad_matching_five_classes_sets_present_true_and_screens(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                f"{cls}.swift": (
                    f"@MainActor final class {cls}: XCTestCase {{\n"
                    "    func testIpadDefaultLight() {}\n"
                    "    func testIpadAx5DarkBold() {}\n"
                    "}\n"
                )
                for cls in FIVE_CLASSES
            }
            # Include an extra phone-only class that should be ignored.
            files["A11yAuditPhoneOnlyUITests.swift"] = (
                "final class A11yAuditPhoneOnlyUITests: XCTestCase {\n"
                "    func testGateDefaultLight() {}\n"
                "}\n"
            )
            a11y_dir, inv_path, out_path = self._setup_tree(
                tmp, files, inventory={"ipadAudit": FIVE_CLASSES}
            )
            r = run_cli(
                "check-classes",
                "--a11y-dir", a11y_dir,
                "--inventory", inv_path,
                "--matrix", "ipad",
                "--pass", "ipadDefaultLight",
                "--github-output", out_path,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            lines = dict(line.split("=", 1) for line in open(out_path, encoding="utf-8").read().splitlines())
            self.assertEqual(lines["present"], "true")
            expected_screens = sorted({s for sc in FIVE_CLASSES.values() for s in sc})
            self.assertEqual(json.loads(lines["ipad_screens"]), expected_screens)

    def test_ipad_fails_on_missing_or_extra_class_or_missing_pass_method(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                f"{cls}.swift": (
                    f"final class {cls}: XCTestCase {{\n"
                    "    func testIpadDefaultLight() {}\n"
                    "}\n"
                )
                for cls in list(FIVE_CLASSES)[:4]
            }
            a11y_dir, inv_path, out_path = self._setup_tree(
                tmp, files, inventory={"ipadAudit": FIVE_CLASSES}
            )
            r = run_cli(
                "check-classes",
                "--a11y-dir", a11y_dir,
                "--inventory", inv_path,
                "--matrix", "ipad",
                "--pass", "ipadDefaultLight",
                "--github-output", out_path,
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("::error::", r.stdout)
            self.assertIn("missing:", r.stdout)

            # A pass method missing from all classes when another testIpad exists must fail, not skip.
            r2 = run_cli(
                "check-classes",
                "--a11y-dir", a11y_dir,
                "--inventory", inv_path,
                "--matrix", "ipad",
                "--pass", "ipadLandscapeAx5DarkBold",
                "--github-output", out_path,
            )
            self.assertEqual(r2.returncode, 1)
            self.assertIn("::error::", r2.stdout)

    def test_ipad_fails_on_unexpected_extra_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                f"{cls}.swift": f"final class {cls}: XCTestCase {{ func testIpadDefaultLight() {{}} }}\n"
                for cls in list(FIVE_CLASSES) + ["A11yAuditExtraUITests"]
            }
            a11y_dir, inv_path, out_path = self._setup_tree(
                tmp, files, inventory={"ipadAudit": FIVE_CLASSES}
            )
            r = run_cli(
                "check-classes",
                "--a11y-dir", a11y_dir,
                "--inventory", inv_path,
                "--matrix", "ipad",
                "--pass", "ipadDefaultLight",
                "--github-output", out_path,
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("unexpected: A11yAuditExtraUITests", r.stdout)

    def test_ipad_fails_when_inventory_or_ipadAudit_key_is_missing_or_bad(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                "A11yAuditHomeUITests.swift": (
                    "final class A11yAuditHomeUITests: XCTestCase { func testIpadDefaultLight() {} }\n"
                ),
            }
            for bad_inv in (None, {}, {"ipadAudit": {}}, {"ipadAudit": {"A": []}}, "not json"):
                sub = tempfile.mkdtemp(dir=tmp)
                a11y_dir, inv_path, out_path = self._setup_tree(sub, files, inventory=bad_inv)
                r = run_cli(
                    "check-classes",
                    "--a11y-dir", a11y_dir,
                    "--inventory", inv_path,
                    "--matrix", "ipad",
                    "--pass", "ipadDefaultLight",
                    "--github-output", out_path,
                )
                self.assertEqual(r.returncode, 1, bad_inv)
                self.assertIn("::error::", r.stdout, bad_inv)


class VerifyLogsCliTests(unittest.TestCase):
    SCREENS = sorted({s for sc in FIVE_CLASSES.values() for s in sc})

    def _write_pass_log(self, evidence_dir, pass_name, lines, nested=True):
        base = os.path.join(evidence_dir, f"ios-a11y-evidence-{pass_name}")
        target_dir = os.path.join(base, "ios-logs") if nested else base
        os.makedirs(target_dir, exist_ok=True)
        path = os.path.join(target_dir, "xctest.log")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return path

    def _all_good_lines(self, pass_name):
        return [
            f"2026-12-20 01:00:00.000 Runner[1:2] A11Y-AUDITED {pass_name} {s} 1 dynamicType,contrast,hitRegion"
            for s in self.SCREENS
        ]

    def test_passes_when_all_36_pairs_have_contrast(self):
        self.assertEqual(len(IPAD_PASSES) * len(self.SCREENS), 36)
        with tempfile.TemporaryDirectory() as tmp:
            for idx, p in enumerate(IPAD_PASSES):
                self._write_pass_log(tmp, p, self._all_good_lines(p), nested=(idx != 0))
            r = run_cli(
                "verify-logs",
                "--evidence-dir", tmp,
                "--passes-json", json.dumps(IPAD_PASSES),
                "--screens-json", json.dumps(self.SCREENS),
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("OK - all 36 (pass, screen) pairs audited with contrast", r.stdout)

    def test_fails_when_one_pair_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for p in IPAD_PASSES:
                lines = self._all_good_lines(p)
                if p == "ipadLandscapeAx5DarkBold":
                    lines = [l for l in lines if " settings " not in l]
                self._write_pass_log(tmp, p, lines)
            r = run_cli(
                "verify-logs",
                "--evidence-dir", tmp,
                "--passes-json", json.dumps(IPAD_PASSES),
                "--screens-json", json.dumps(self.SCREENS),
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("ipadLandscapeAx5DarkBold:settings", r.stdout)

    def test_fails_when_types_lack_exact_contrast_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            for p in IPAD_PASSES:
                lines = self._all_good_lines(p)
                if p == "ipadDefaultLight":
                    lines = [
                        l.replace("dynamicType,contrast,hitRegion", "dynamicType,highcontrast,hitRegion")
                        if " home " in l else l
                        for l in lines
                    ]
                self._write_pass_log(tmp, p, lines)
            r = run_cli(
                "verify-logs",
                "--evidence-dir", tmp,
                "--passes-json", json.dumps(IPAD_PASSES),
                "--screens-json", json.dumps(self.SCREENS),
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("ipadDefaultLight:home", r.stdout)

    def test_fails_when_log_records_wrong_pass_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            for p in IPAD_PASSES:
                wrong = "ipadDefaultLight" if p == "ipadAx5DarkBold" else p
                self._write_pass_log(tmp, p, self._all_good_lines(wrong))
            r = run_cli(
                "verify-logs",
                "--evidence-dir", tmp,
                "--passes-json", json.dumps(IPAD_PASSES),
                "--screens-json", json.dumps(self.SCREENS),
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn("ipadAx5DarkBold:home", r.stdout)

    def test_fails_on_missing_log_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            for p in IPAD_PASSES[:-1]:
                self._write_pass_log(tmp, p, self._all_good_lines(p))
            r = run_cli(
                "verify-logs",
                "--evidence-dir", tmp,
                "--passes-json", json.dumps(IPAD_PASSES),
                "--screens-json", json.dumps(self.SCREENS),
            )
            self.assertEqual(r.returncode, 1)
            self.assertIn(f"missing xctest.log for pass {IPAD_PASSES[-1]}", r.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root can read mode 000 files")
    def test_fails_on_unreadable_log_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = None
            for p in IPAD_PASSES:
                path = self._write_pass_log(tmp, p, self._all_good_lines(p))
                if p == "ipadDefaultLight":
                    os.chmod(path, 0)
                    bad = path
            try:
                r = run_cli(
                    "verify-logs",
                    "--evidence-dir", tmp,
                    "--passes-json", json.dumps(IPAD_PASSES),
                    "--screens-json", json.dumps(self.SCREENS),
                )
            finally:
                if bad:
                    os.chmod(bad, stat.S_IRUSR | stat.S_IWUSR)
            self.assertEqual(r.returncode, 1)
            self.assertIn("unreadable xctest.log for pass ipadDefaultLight", r.stdout)


if __name__ == "__main__":
    unittest.main()


class StripCommentsTests(unittest.TestCase):
    def test_comment_markers_inside_strings_are_kept(self):
        from a11y_audit import _strip_comments
        code, block = _strip_comments('let mime = "audio/*" // trailing\n', False)
        self.assertEqual((code.strip(), block), ('let mime = "audio/*"', False))
        code, block = _strip_comments('let url = "https://x" /* open\n', False)
        self.assertEqual((code.strip(), block), ('let url = "https://x"', True))

    def test_escaped_quote_does_not_end_the_string(self):
        from a11y_audit import _strip_comments
        code, _ = _strip_comments('let s = "a\\"/*b" // c\n', False)
        self.assertEqual(code.strip(), 'let s = "a\\"/*b"')

    def test_missing_inventory_is_pre_ipad_and_a_directory_is_an_error(self):
        import tempfile
        from a11y_audit import inventory_declares_ipad
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(inventory_declares_ipad(d + "/none.json"))
            with self.assertRaises(ValueError):
                inventory_declares_ipad(d)
