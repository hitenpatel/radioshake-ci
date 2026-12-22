#!/usr/bin/env python3
"""Watch a diagnostic test log and sample the simulator app process on hang."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

DEFAULT_STALL_SECONDS = 240.0
DEFAULT_INTERVAL_SECONDS = 15.0
DEFAULT_MAX_SAMPLES = 3
DEFAULT_GAP_SECONDS = 120.0
DEFAULT_PROCESS_PATTERN = "/RadioShake\\.app/RadioShake( |$)"
SAMPLE_DURATION_SECONDS = 5
SAMPLE_TIMEOUT_SECONDS = 60
PGREP_TIMEOUT_SECONDS = 15

TRIGGER_PATTERNS = (
    "main thread busy",
    "Timed out while evaluating UI query",
    "Failed to get matching snapshot",
    "App is not idle",
)


def default_runner(argv: Sequence[str], timeout: float):
    return subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def read_log_delta(log_path: Path, offset: int) -> tuple[int, str, bool]:
    """Read bytes appended to log_path since offset.

    Returns (new_offset, newly_appended_text, grew).
    Never raises.
    """
    try:
        size = log_path.stat().st_size
    except OSError:
        return offset, "", False

    if size == offset:
        return offset, "", False

    read_from = 0 if size < offset else offset
    try:
        with log_path.open("rb") as fh:
            fh.seek(read_from)
            data = fh.read(size - read_from)
    except OSError:
        return offset, "", False

    return read_from + len(data), data.decode("utf-8", errors="replace"), True


def find_trigger_pattern(text: str, patterns: Sequence[str] = TRIGGER_PATTERNS) -> Optional[str]:
    if not text:
        return None
    for pattern in patterns:
        if pattern in text:
            return pattern
    return None


def find_pids(
    process_pattern: str,
    runner: Callable = default_runner,
    self_pid: Optional[int] = None,
) -> tuple[list[int], int]:
    """Return (pids, pgrep_returncode). Never raises."""
    own_pid = os.getpid() if self_pid is None else self_pid
    try:
        proc = runner(["pgrep", "-f", process_pattern], timeout=PGREP_TIMEOUT_SECONDS)
    except Exception:
        return [], -1

    rc = int(getattr(proc, "returncode", -1))
    stdout = getattr(proc, "stdout", "") or ""
    if rc != 0:
        return [], rc

    pids: list[int] = []
    for line in stdout.splitlines():
        token = line.strip()
        if token.isdigit():
            pid = int(token)
            if pid != own_pid:
                pids.append(pid)
    return pids, rc


def capture_sample(
    out_dir: Path,
    sample_index: int,
    reason: str,
    timestamp: float,
    process_pattern: str,
    runner: Callable = default_runner,
    self_pid: Optional[int] = None,
) -> dict:
    """Find matching PIDs, run `sample` on each, and return the event dict.

    Never raises.
    """
    pids, pgrep_rc = find_pids(process_pattern, runner=runner, self_pid=self_pid)
    files: list[str] = []

    if not pids:
        rc = pgrep_rc if pgrep_rc != 0 else 1
    else:
        rc = 0
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            rc = -1
        for pid in pids:
            out_file = out_dir / f"sample-{sample_index}-{pid}.txt"
            try:
                proc = runner(
                    ["sample", str(pid), str(SAMPLE_DURATION_SECONDS), "-file", str(out_file)],
                    timeout=SAMPLE_TIMEOUT_SECONDS,
                )
                sample_rc = int(getattr(proc, "returncode", -1))
            except Exception:
                sample_rc = -1
            if sample_rc == 0:
                files.append(out_file.name)
            elif rc == 0:
                rc = sample_rc

    event = {
        "t": timestamp,
        "reason": reason,
        "pids": pids,
        "files": files,
        "rc": rc,
    }
    record_event(out_dir, event)
    return event


def record_event(out_dir: Path, event: dict) -> None:
    """Append a single JSON event line to <out_dir>/events.jsonl. Never raises."""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        with (out_dir / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=False) + "\n")
    except Exception:
        pass


def watch_loop(
    log_path: Path,
    out_dir: Path,
    stop_file: Path,
    stall: float = DEFAULT_STALL_SECONDS,
    interval: float = DEFAULT_INTERVAL_SECONDS,
    max_samples: int = DEFAULT_MAX_SAMPLES,
    gap: float = DEFAULT_GAP_SECONDS,
    process_pattern: str = DEFAULT_PROCESS_PATTERN,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    runner: Callable = default_runner,
    self_pid: Optional[int] = None,
    start_at_end: bool = False,
) -> int:
    """Poll log_path until stop_file exists, sampling on stall or hang patterns."""
    offset = 0
    if start_at_end:
        # A log shared by several runs: only text written after the watcher starts counts.
        try:
            offset = log_path.stat().st_size
        except OSError:
            offset = 0
    last_growth_time = clock()
    last_sample_time: Optional[float] = None
    samples_taken = 0

    while not stop_file.exists():
        try:
            now = clock()
            offset, delta, grew = read_log_delta(log_path, offset)
            if grew:
                last_growth_time = now

            reason: Optional[str] = None
            matched = find_trigger_pattern(delta)
            if matched is not None:
                reason = f"pattern:{matched}"
            elif now - last_growth_time >= stall:
                reason = "stall"

            if reason is not None and samples_taken < max_samples:
                if last_sample_time is None or (now - last_sample_time) >= gap:
                    event = capture_sample(
                        out_dir=out_dir,
                        sample_index=samples_taken + 1,
                        reason=reason,
                        timestamp=now,
                        process_pattern=process_pattern,
                        runner=runner,
                        self_pid=self_pid,
                    )
                    # An attempt that found no app process (still building or launching) keeps the budget for a real hang.
                    # Only a real sample starts the cooldown, so the next trigger can sample at once after a failed lookup.
                    if event.get("pids"):
                        samples_taken += 1
                        last_sample_time = now
        except Exception:
            pass

        if stop_file.exists():
            break
        try:
            sleep(interval)
        except Exception:
            pass

    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sample the iOS simulator app process when a diagnostic UI test hangs."
    )
    parser.add_argument("--log", required=True, type=Path, help="Path to xcodebuild test log.")
    parser.add_argument("--out", required=True, type=Path, help="Output directory for samples and events.")
    parser.add_argument("--stop-file", required=True, type=Path, help="Stop watching once this file exists.")
    parser.add_argument("--stall", type=float, default=DEFAULT_STALL_SECONDS)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS)
    parser.add_argument("--max-samples", type=int, default=DEFAULT_MAX_SAMPLES)
    parser.add_argument("--gap", type=float, default=DEFAULT_GAP_SECONDS)
    parser.add_argument("--process-pattern", default=DEFAULT_PROCESS_PATTERN)
    parser.add_argument("--start-at-end", action="store_true", help="Ignore text already in the log at start.")
    return parser.parse_args(argv)


def _exit_on_term(signum, frame):
    # SystemExit unwinds through subprocess.run, which kills a running `sample` child instead of orphaning it.
    raise SystemExit(0)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    signal.signal(signal.SIGTERM, _exit_on_term)
    return watch_loop(
        log_path=args.log,
        out_dir=args.out,
        stop_file=args.stop_file,
        stall=args.stall,
        interval=args.interval,
        max_samples=args.max_samples,
        gap=args.gap,
        process_pattern=args.process_pattern,
        start_at_end=args.start_at_end,
    )


if __name__ == "__main__":
    sys.exit(main())
