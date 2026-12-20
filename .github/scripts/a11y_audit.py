#!/usr/bin/env python3
"""Helpers for ios-a11y-audit.yml: Swift audit class discovery and iPad log verification.

Runs with `python3 -I` using only the Python standard library.
"""
import argparse
import glob
import json
import os
import re
import sys

CLASS_RE = re.compile(
    r"^\s*(?:@[A-Za-z0-9_]+(?:\([^)]*\))?\s+)*final\s+class\s+(A11yAudit[A-Za-z0-9_]*UITests)\b"
)
EXT_RE = re.compile(
    r"^\s*(?:@[A-Za-z0-9_]+(?:\([^)]*\))?\s+)*extension\s+(A11yAudit[A-Za-z0-9_]*UITests)\b"
)
OTHER_CLASS_RE = re.compile(
    r"^\s*(?:@[A-Za-z0-9_]+(?:\([^)]*\))?\s+)*(?:final\s+)?class\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
PASS_RE = re.compile(r"^[A-Za-z0-9]+$")
ANY_IPAD_RE = re.compile(r"\bfunc\s+testIpad[A-Za-z0-9_]*\(")
AUDITED_RE = re.compile(r"(?:^|\s)A11Y-AUDITED\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)(?:\s|$)")


def method_name(matrix, pass_name):
    if not PASS_RE.fullmatch(pass_name):
        raise ValueError(f"unexpected pass name: {pass_name!r}")
    cap = pass_name[0].upper() + pass_name[1:]
    if matrix == "gate":
        return f"testGate{cap}"
    if matrix == "full":
        return f"testFull{cap}"
    if matrix == "ipad":
        return f"test{cap}"
    raise ValueError(f"unexpected matrix: {matrix!r}")


def _strip_comments(raw_line, in_block):
    """Remove // and /* */ comments from one line; returns (code, still_in_block)."""
    out = []
    i = 0
    while i < len(raw_line):
        if in_block:
            end = raw_line.find("*/", i)
            if end < 0:
                return "".join(out), True
            i = end + 2
            in_block = False
            continue
        if raw_line[i] == '"':
            # A string literal: copy it through (escapes included) so "//" or "/*" inside it is not a comment.
            j = i + 1
            while j < len(raw_line) and raw_line[j] != '"':
                j += 2 if raw_line[j] == "\\" else 1
            out.append(raw_line[i:j + 1])
            i = j + 1
            continue
        if raw_line.startswith("//", i):
            break
        if raw_line.startswith("/*", i):
            in_block = True
            i += 2
            continue
        out.append(raw_line[i])
        i += 1
    return "".join(out), in_block


def discover_classes(a11y_dir, method):
    """Return (sorted list of A11yAudit*UITests classes declaring `func <method>(`, has_any_ipad_method)."""
    matched, has_any_ipad, _ = discover(a11y_dir, method)
    return matched, has_any_ipad


def all_audit_classes(a11y_dir):
    """Every A11yAudit*UITests class declared in the audit files, whatever methods it has."""
    return discover(a11y_dir, "testNoSuchMethodXYZ")[2]


def discover(a11y_dir, method):
    """Return (classes declaring `func <method>(`, has_any_ipad_method, all audit classes)."""
    method_re = re.compile(r"\bfunc\s+" + re.escape(method) + r"\(")
    matched = set()
    every = set()
    has_any_ipad = False
    pattern = os.path.join(a11y_dir, "A11yAudit*UITests.swift")
    for path in sorted(glob.glob(pattern)):
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", errors="replace") as fh:
            current_class = None
            in_block = False
            for raw_line in fh:
                code, in_block = _strip_comments(raw_line, in_block)
                m_cls = CLASS_RE.match(code)
                if m_cls:
                    current_class = m_cls.group(1)
                    every.add(current_class)
                else:
                    m_ext = EXT_RE.match(code)
                    if m_ext:
                        current_class = m_ext.group(1)
                    elif OTHER_CLASS_RE.match(code):
                        current_class = None
                if current_class is not None:
                    if ANY_IPAD_RE.search(code):
                        has_any_ipad = True
                    if method_re.search(code):
                        matched.add(current_class)
    return sorted(matched), has_any_ipad, sorted(every)


CLASS_KEY_RE = re.compile(r"^A11yAudit[A-Za-z0-9_]*UITests$")
SCREEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


def inventory_declares_ipad(inventory_path):
    """True when the source inventory carries an 'ipadAudit' key (an iPad-aware ref). Only a missing inventory or a
    readable one without the key counts as pre-iPad; an unreadable or malformed inventory raises ValueError."""
    try:
        with open(inventory_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read {inventory_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{inventory_path} root must be a JSON object")
    return "ipadAudit" in data


def load_ipad_audit(inventory_path):
    """Parse ios/a11y/inventory.json key 'ipadAudit' -> {class_name: [screen, ...]}."""
    try:
        with open(inventory_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read {inventory_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{inventory_path} root must be a JSON object")
    ipad_audit = data.get("ipadAudit")
    if not isinstance(ipad_audit, dict) or not ipad_audit:
        raise ValueError(f"{inventory_path} must contain a non-empty 'ipadAudit' object")
    parsed = {}
    for cls, screens in ipad_audit.items():
        if not isinstance(cls, str) or not CLASS_KEY_RE.fullmatch(cls):
            raise ValueError("ipadAudit keys must be A11yAudit*UITests class names")
        if not isinstance(screens, list) or not screens or not all(isinstance(s, str) and SCREEN_RE.fullmatch(s) for s in screens):
            raise ValueError(f"ipadAudit[{cls!r}] must be a non-empty list of screen names")
        parsed[cls] = list(screens)
    return parsed


def write_github_output(path, values):
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def cmd_check_classes(args):
    try:
        method = method_name(args.matrix, args.pass_name)
    except ValueError as exc:
        print(f"::error::{exc}")
        return 1
    matched, has_any_ipad = discover_classes(args.a11y_dir, method)
    if args.matrix == "ipad":
        if not has_any_ipad:
            try:
                declares = inventory_declares_ipad(args.inventory)
            except ValueError as exc:
                print(f"::error::{exc}")
                return 1
            if declares:
                print(f"::error::{args.inventory} declares ipadAudit but no testIpad audit method was found")
                return 1
            write_github_output(args.github_output, {"present": "false"})
            print("::notice::no testIpad audit methods in this source ref; skipping iPad audit build")
            return 0
        try:
            ipad_audit = load_ipad_audit(args.inventory)
        except ValueError as exc:
            print(f"::error::{exc}")
            return 1
        expected = set(ipad_audit.keys())
        found = set(matched)
        if found != expected:
            missing = sorted(expected - found)
            unexpected = sorted(found - expected)
            parts = []
            if missing:
                parts.append(f"missing: {', '.join(missing)}")
            if unexpected:
                parts.append(f"unexpected: {', '.join(unexpected)}")
            print(
                f"::error::iPad audit classes for {method} do not match {args.inventory} ipadAudit ({'; '.join(parts)})"
            )
            return 1
        screens = sorted({s for screen_list in ipad_audit.values() for s in screen_list})
        write_github_output(
            args.github_output,
            {
                "present": "true",
                "ipad_screens": json.dumps(screens, separators=(",", ":")),
            },
        )
        print(f"{len(matched)} iPad audit class(es) matched ipadAudit ({len(screens)} screen(s)) for {method}")
        return 0

    # Gate and full select every audit class (the run then proves each one declared and ran the method), as before
    # the iPad matrix: discovery by method would let a class that lost its method drop out silently.
    every = all_audit_classes(args.a11y_dir)
    if every:
        write_github_output(args.github_output, {"present": "true"})
        print(f"{len(every)} audit class(es) in this source ref")
        return 0
    if os.path.isfile(args.inventory):
        print(
            f"::error::{args.inventory} exists but no A11yAudit*UITests class was found"
        )
        return 1
    write_github_output(args.github_output, {"present": "false"})
    print("0 audit class(es) in this source ref")
    return 0


def cmd_select_tests(args):
    try:
        method = method_name(args.matrix, args.pass_name)
    except ValueError as exc:
        print(f"::error::{exc}")
        return 1
    if args.matrix == "ipad":
        matched, _ = discover_classes(args.a11y_dir, method)
    else:
        matched = all_audit_classes(args.a11y_dir)
    if not matched:
        print(
            f"::error::no A11yAudit*UITests class declaring func {method}( found, though the classes step reported some"
        )
        return 1
    lines = [f"-only-testing:{args.bundle}/{cls}/{method}\n" for cls in matched]
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    else:
        sys.stdout.writelines(lines)
    return 0


def find_pass_log(evidence_dir, pass_name):
    base = os.path.join(evidence_dir, f"ios-a11y-evidence-{pass_name}")
    for rel in (os.path.join("ios-logs", "xctest.log"), "xctest.log"):
        cand = os.path.join(base, rel)
        if os.path.exists(cand):
            return cand
    return None


def verify_ipad_logs(evidence_dir, passes, screens):
    """Return (errors, missing_pairs) for all (pass, screen) pairs."""
    if not passes:
        raise ValueError("passes list must not be empty")
    if not screens:
        raise ValueError("screens list must not be empty")
    errors = []
    missing_pairs = []
    for p in passes:
        log_path = find_pass_log(evidence_dir, p)
        if log_path is None:
            errors.append(f"missing xctest.log for pass {p}")
            continue
        try:
            with open(log_path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:
            errors.append(f"unreadable xctest.log for pass {p}: {exc}")
            continue
        audited = set()
        for line in text.splitlines():
            m = AUDITED_RE.search(line)
            if not m:
                continue
            log_pass, screen, _page, types_raw = m.groups()
            if log_pass == p and "contrast" in types_raw.split(","):
                audited.add(screen)
        for s in screens:
            if s not in audited:
                missing_pairs.append((p, s))
    return errors, missing_pairs


def cmd_verify_logs(args):
    try:
        passes = json.loads(args.passes_json)
        screens = json.loads(args.screens_json)
        if not isinstance(passes, list) or not all(isinstance(x, str) and x for x in passes):
            raise ValueError("passes JSON must be a non-empty list of strings")
        if not isinstance(screens, list) or not all(isinstance(x, str) and x for x in screens):
            raise ValueError("screens JSON must be a non-empty list of strings")
        errors, missing_pairs = verify_ipad_logs(args.evidence_dir, passes, screens)
    except ValueError as exc:
        print(f"::error::{exc}")
        return 1
    for err in errors:
        print(f"::error::{err}")
    if missing_pairs:
        total = len(passes) * len(screens)
        formatted = ", ".join(f"{p}:{s}" for p, s in missing_pairs)
        print(
            f"::error::missing A11Y-AUDITED contrast coverage for {len(missing_pairs)}/{total} "
            f"(pass, screen) pair(s): {formatted}"
        )
    if errors or missing_pairs:
        return 1
    total = len(passes) * len(screens)
    print(f"OK - all {total} (pass, screen) pairs audited with contrast")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check-classes")
    p_check.add_argument("--a11y-dir", required=True)
    p_check.add_argument("--inventory", required=True)
    p_check.add_argument("--matrix", required=True)
    p_check.add_argument("--pass", dest="pass_name", required=True)
    p_check.add_argument("--github-output", required=True)
    p_check.set_defaults(func=cmd_check_classes)

    p_sel = sub.add_parser("select-tests")
    p_sel.add_argument("--a11y-dir", required=True)
    p_sel.add_argument("--matrix", required=True)
    p_sel.add_argument("--pass", dest="pass_name", required=True)
    p_sel.add_argument("--bundle", default="RadioShakeUITests")
    p_sel.add_argument("--out", default="")
    p_sel.set_defaults(func=cmd_select_tests)

    p_ver = sub.add_parser("verify-logs")
    p_ver.add_argument("--evidence-dir", required=True)
    p_ver.add_argument("--passes-json", required=True)
    p_ver.add_argument("--screens-json", required=True)
    p_ver.set_defaults(func=cmd_verify_logs)

    ns = parser.parse_args(argv)
    return ns.func(ns)


if __name__ == "__main__":
    sys.exit(main())
