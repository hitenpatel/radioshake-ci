import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))
import ios_hang_watch as w


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class HangWatchTests(unittest.TestCase):
    def test_parse_args_defaults(self):
        args = w.parse_args(["--log", "/tmp/test.log", "--out", "/tmp/hang", "--stop-file", "/tmp/stop"])
        self.assertEqual(args.log, Path("/tmp/test.log"))
        self.assertEqual(args.out, Path("/tmp/hang"))
        self.assertEqual(args.stop_file, Path("/tmp/stop"))
        self.assertEqual(args.stall, 240.0)
        self.assertEqual(args.interval, 15.0)
        self.assertEqual(args.max_samples, 3)
        self.assertEqual(args.gap, 120.0)
        self.assertEqual(args.process_pattern, "/RadioShake\\.app/RadioShake( |$)")

    def test_stall_triggers_sample(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("starting tests\n")

            clock = FakeClock(0.0)
            calls = []

            def runner(argv, timeout):
                calls.append((list(argv), timeout))
                if argv[0] == "pgrep":
                    return SimpleNamespace(returncode=0, stdout="4242\n")
                return SimpleNamespace(returncode=0, stdout="")

            ticks = {"n": 0}

            def sleep(dt):
                clock.advance(dt)
                ticks["n"] += 1
                if ticks["n"] >= 3:
                    stop.touch()

            rc = w.watch_loop(
                log_path=log,
                out_dir=out,
                stop_file=stop,
                stall=30.0,
                interval=15.0,
                max_samples=3,
                gap=120.0,
                clock=clock,
                sleep=sleep,
                runner=runner,
                self_pid=99999,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], ["pgrep", "-f", "/RadioShake\\.app/RadioShake( |$)"])
            self.assertEqual(calls[1][0], ["sample", "4242", "5", "-file", str(out / "sample-1-4242.txt")])
            self.assertEqual(calls[1][1], 60)

            events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["reason"], "stall")
            self.assertEqual(events[0]["pids"], [4242])
            self.assertEqual(events[0]["files"], ["sample-1-4242.txt"])
            self.assertEqual(events[0]["rc"], 0)
            self.assertEqual(events[0]["t"], 30.0)

    def test_all_hang_patterns_trigger_sample(self):
        for pattern in w.TRIGGER_PATTERNS:
            with self.subTest(pattern=pattern), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                log = root / "test.log"
                out = root / "hang"
                stop = root / "stop"
                log.write_text(f"2026-12-21 warning: {pattern} detected\n")

                clock = FakeClock(10.0)
                calls = []

                def runner(argv, timeout):
                    calls.append(list(argv))
                    if argv[0] == "pgrep":
                        return SimpleNamespace(returncode=0, stdout="111\n222\n")
                    return SimpleNamespace(returncode=0, stdout="")

                def sleep(dt):
                    clock.advance(dt)
                    stop.touch()

                rc = w.watch_loop(
                    log_path=log,
                    out_dir=out,
                    stop_file=stop,
                    stall=240.0,
                    interval=15.0,
                    clock=clock,
                    sleep=sleep,
                    runner=runner,
                    self_pid=99999,
                )
                self.assertEqual(rc, 0)
                events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["reason"], f"pattern:{pattern}")
                self.assertEqual(events[0]["pids"], [111, 222])
                self.assertEqual(events[0]["files"], ["sample-1-111.txt", "sample-1-222.txt"])
                self.assertEqual(events[0]["rc"], 0)

    def test_gap_and_max_samples_respected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("main thread busy\n")

            clock = FakeClock(0.0)
            sample_calls = []

            def runner(argv, timeout):
                if argv[0] == "pgrep":
                    return SimpleNamespace(returncode=0, stdout="555\n")
                sample_calls.append(list(argv))
                return SimpleNamespace(returncode=0, stdout="")

            def sleep(dt):
                clock.advance(dt)
                # Append a trigger line every tick to stress gap and max_samples.
                with log.open("a") as fh:
                    fh.write("App is not idle\n")
                if clock.now >= 400.0:
                    stop.touch()

            rc = w.watch_loop(
                log_path=log,
                out_dir=out,
                stop_file=stop,
                stall=240.0,
                interval=30.0,
                max_samples=2,
                gap=120.0,
                clock=clock,
                sleep=sleep,
                runner=runner,
                self_pid=99999,
            )
            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(events), 2)
            self.assertEqual([e["t"] for e in events], [0.0, 120.0])
            self.assertEqual(len(sample_calls), 2)
            self.assertTrue(sample_calls[0][-1].endswith("sample-1-555.txt"))
            self.assertTrue(sample_calls[1][-1].endswith("sample-2-555.txt"))

    def test_attempts_without_an_app_process_keep_the_sample_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("App is not idle\n")

            clock = FakeClock(0.0)
            sample_calls = []

            def runner(argv, timeout):
                if argv[0] == "pgrep":
                    # No app until t=240 (still building), then one process.
                    return SimpleNamespace(returncode=0, stdout="555\n") if clock.now >= 240.0 else SimpleNamespace(returncode=1, stdout="")
                sample_calls.append(list(argv))
                return SimpleNamespace(returncode=0, stdout="")

            def sleep(dt):
                clock.advance(dt)
                with log.open("a") as fh:
                    fh.write("App is not idle\n")
                if clock.now >= 400.0:
                    stop.touch()

            w.watch_loop(log_path=log, out_dir=out, stop_file=stop, stall=240.0, interval=30.0, max_samples=1,
                         gap=120.0, clock=clock, sleep=sleep, runner=runner, self_pid=99999)
            events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
            self.assertEqual([e["pids"] for e in events][-1], [555])
            self.assertTrue(all(e["pids"] == [] for e in events[:-1]))
            self.assertEqual(events[-1]["t"], 240.0)
            self.assertEqual(len(sample_calls), 1)
            self.assertTrue(sample_calls[0][-1].endswith("sample-1-555.txt"))

    def test_missing_pid_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("Failed to get matching snapshot\n")

            clock = FakeClock(5.0)

            def runner(argv, timeout):
                self.assertEqual(argv[0], "pgrep")
                return SimpleNamespace(returncode=1, stdout="")

            def sleep(dt):
                stop.touch()

            rc = w.watch_loop(
                log_path=log,
                out_dir=out,
                stop_file=stop,
                clock=clock,
                sleep=sleep,
                runner=runner,
                self_pid=99999,
            )
            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["pids"], [])
            self.assertEqual(events[0]["files"], [])
            self.assertEqual(events[0]["rc"], 1)

    def test_stop_file_ends_loop_without_creating_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            out.mkdir()
            stop = root / "stop"
            log.write_text("normal progress\n")

            clock = FakeClock(0.0)
            slept = []

            def sleep(dt):
                slept.append(dt)
                clock.advance(dt)
                with log.open("a") as fh:
                    fh.write("more progress\n")
                if len(slept) >= 2:
                    stop.touch()

            def runner(argv, timeout):
                self.fail("runner should not be called when log is growing normally")

            rc = w.watch_loop(
                log_path=log,
                out_dir=out,
                stop_file=stop,
                stall=240.0,
                interval=15.0,
                clock=clock,
                sleep=sleep,
                runner=runner,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(len(slept), 2)
            self.assertEqual(list(out.iterdir()), [])

    def test_runner_exceptions_do_not_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("main thread busy\n")

            clock = FakeClock(0.0)
            phase = {"step": 0}

            def runner(argv, timeout):
                if phase["step"] == 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if argv[0] == "pgrep":
                    return SimpleNamespace(returncode=0, stdout="777\n")
                raise OSError("sample binary failed")

            def sleep(dt):
                clock.advance(dt)
                phase["step"] += 1
                if phase["step"] == 1:
                    with log.open("a") as fh:
                        fh.write("Timed out while evaluating UI query\n")
                else:
                    stop.touch()

            rc = w.watch_loop(
                log_path=log,
                out_dir=out,
                stop_file=stop,
                interval=120.0,
                gap=120.0,
                max_samples=3,
                clock=clock,
                sleep=sleep,
                runner=runner,
                self_pid=99999,
            )
            self.assertEqual(rc, 0)
            events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["pids"], [])
            self.assertEqual(events[0]["rc"], -1)
            self.assertEqual(events[1]["pids"], [777])
            self.assertEqual(events[1]["files"], [])
            self.assertEqual(events[1]["rc"], -1)

    def test_find_pids_filters_self_pid(self):
        def runner(argv, timeout):
            return SimpleNamespace(returncode=0, stdout="100\n200\nnot-a-pid\n")

        pids, rc = w.find_pids("/RadioShake\\.app/RadioShake( |$)", runner=runner, self_pid=100)
        self.assertEqual(rc, 0)
        self.assertEqual(pids, [200])


if __name__ == "__main__":
    unittest.main()


class TermSignalTest(unittest.TestCase):
    def test_sigterm_kills_a_running_sample_child(self):
        import signal as _signal, subprocess as _sp, sys as _sys, time as _time  # noqa: E401
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = Path(tmp) / "child.pid"
            code = (
                "import sys, subprocess, signal, os; sys.path.insert(0, %r); import ios_hang_watch as w; "
                "signal.signal(signal.SIGTERM, w._exit_on_term); "
                "subprocess.run(['sh', '-c', 'echo $$ > %s; exec sleep 30'])"
            ) % (str(Path(w.__file__).parent), pidfile)
            proc = _sp.Popen([_sys.executable, "-c", code])
            for _ in range(100):
                if pidfile.exists() and pidfile.read_text().strip():
                    break
                _time.sleep(0.05)
            child = int(pidfile.read_text().strip())
            proc.send_signal(_signal.SIGTERM)
            proc.wait(timeout=10)
            _time.sleep(0.2)
            try:
                os.kill(child, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            self.assertFalse(alive)


class StartAtEndTest(unittest.TestCase):
    def test_start_at_end_ignores_old_trigger_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "test.log"
            out = root / "hang"
            stop = root / "stop"
            log.write_text("Timed out while evaluating UI query\n")
            calls = []

            def runner(argv, timeout):
                calls.append(list(argv))
                return SimpleNamespace(returncode=0, stdout="555\n")

            clock = [0.0]

            def sleep(dt):
                clock[0] += dt
                with log.open("a") as fh:
                    fh.write("progress\n")
                if clock[0] >= 60:
                    stop.touch()

            w.watch_loop(log_path=log, out_dir=out, stop_file=stop, stall=240.0, interval=15.0, clock=lambda: clock[0],
                         sleep=sleep, runner=runner, self_pid=1, start_at_end=True)
            self.assertEqual(calls, [])
            self.assertFalse((out / "events.jsonl").exists())
