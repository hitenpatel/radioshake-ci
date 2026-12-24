"""Recognise the two observed iPhone runner startup failures before any test starts."""
import re
import sys
from pathlib import Path


def startup_only(log):
    before, marker, summary = log.partition("Testing failed:\n")
    if not marker or "encountered an error" in before:
        return False
    if re.search(r"(?i)\btest (case|suite)\b|\bexecuted \d+ tests?\b|\berror:", before):
        return False
    return re.fullmatch(
        r"\s*RadioShakeUITests-Runner \(\d+\) encountered an error "
        r"\(The test runner failed to initialize for UI testing\. \(Underlying Error: "
        r"(?:Timed out waiting for AX loaded notification|Timed out while loading Accessibility\.)"
        r"\)\)\s+\*\* TEST FAILED \*\*\s+(?:Testing started\s*)?", summary,
    ) is not None


if __name__ == "__main__":
    sys.exit(0 if startup_only(Path(sys.argv[1]).read_text(encoding="utf-8")) else 1)
