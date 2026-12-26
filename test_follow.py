"""Hardware-free tests for continuous P25 following and log retention."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import queue
import os
import sys
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import tempfile
import time
import unittest

import follow
from logfiles import RollingText, trace_log


HOME = 400000000
VOICE = 400012500


def control(site="001"):
    return {"event": "control", "hz": HOME, "SYSID": "123",
            "RFSS": "001", "SITE": site}


def events(*rows):
    return iter((time.monotonic(), row) for row in rows)


class FollowerTests(unittest.TestCase):
    def run_mocked(self, windows, count=0):
        args = SimpleNamespace(hz=HOME, low=HOME, high=HOME+1000000,
                               hold=2, count=count, debug=False,
                               control_timeout=60)
        config = {"command": [], "discard": 0}
        self.emitted = []
        self.moves = []

        @contextmanager
        def decoder_stream(*args, **kwargs):
            yield SimpleNamespace(dropped=0)

        @contextmanager
        def radio_receiver(*args, **kwargs):
            yield object()

        def tune(link, hz, probe):
            self.moves.append(hz)
            return {"hz": hz, "accepted": True}

        def emit(kind, **data):
            self.emitted.append((kind, data))

        with patch.object(follow, "stream", decoder_stream), \
                patch.object(follow, "receiver", radio_receiver), \
                patch.object(follow, "tune", tune), \
                patch.object(follow, "window", side_effect=windows):
            return follow.run(config, Path("."), args, emit)

    def excursions(self, count):
        grant = {"event": "grant", "hz": VOICE, "Group": "42"}
        sync = {"event": "sync", "protocol": "P25p1", "text": "LDU1"}
        windows = []
        for _ in range(count):
            windows.extend([events(control(), grant), events(sync)])
        return windows

    def test_finite_returns_home(self):
        result = self.run_mocked(self.excursions(2) + [events(control())], count=2)
        self.assertEqual(result, 2)
        self.assertEqual(self.moves, [HOME, VOICE, HOME, VOICE, HOME])
        calls = [row for kind, row in self.emitted if kind == "call"]
        self.assertEqual([row["count"] for row in calls], [1, 2])
        self.assertEqual(calls[0]["voice_markers"], 1)

    def test_continuous_beyond_original_five(self):
        with self.assertRaisesRegex(RuntimeError, "decoder stopped"):
            self.run_mocked(self.excursions(7) + [RuntimeError("decoder stopped")])
        self.assertEqual(sum(kind == "call" for kind, _ in self.emitted), 7)

    def test_continuous_retries_missing_control(self):
        windows = [events({"event": "idle"})] + self.excursions(1)
        with self.assertRaisesRegex(RuntimeError, "decoder stopped"):
            self.run_mocked(windows + [RuntimeError("decoder stopped")])
        self.assertEqual(self.moves, [HOME, HOME, VOICE, HOME])
        self.assertIn("control_timeout", [kind for kind, _ in self.emitted])

    def test_finite_missing_control_fails(self):
        with self.assertRaisesRegex(RuntimeError, "No matching control report"):
            self.run_mocked([events({"event": "idle"})], count=1)

    def test_wrong_identity_fails(self):
        windows = self.excursions(1) + [events(control("002"))]
        with self.assertRaisesRegex(RuntimeError, "Control identity changed"):
            self.run_mocked(windows)

    def test_queue_overrun_invalidates_partial_message(self):
        class Lines:
            dropped = 0

            def __init__(self):
                self.items = iter([
                    "Group Voice Channel Grant",
                    "Group [42]",
                    "Frequency: 400.012500 MHz;",
                    None,
                ])

            def get(self, timeout):
                line = next(self.items)
                if line and line.startswith("Frequency"):
                    self.dropped = 1
                return time.monotonic(), line

        lines = Lines()
        stream = follow.window(lines, time.monotonic(), 1)
        _, event = next(stream)
        self.assertEqual(event["event"], "decoder_overrun")
        with self.assertRaisesRegex(RuntimeError, "Decoder exited"):
            next(stream)

    def test_decoder_eof(self):
        lines = queue.Queue()
        lines.decoder_error = "Decoder exited with status 7"
        start = time.monotonic()
        lines.put((start, None))
        with self.assertRaisesRegex(RuntimeError, "status 7"):
            next(follow.window(lines, start, 1))


class LoggingTests(unittest.TestCase):
    def test_tail_written_only_on_close(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "decoder.log"
            with trace_log(path, "tail") as log:
                for n in range(1500):
                    log.write(f"{n}\n")
                self.assertFalse(path.exists())
            lines = path.read_text().splitlines()
            self.assertEqual(len(lines), 1024)
            self.assertEqual(lines[-1], "1499")

    def test_rolling_retention(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "follow.jsonl"
            with RollingText(path, limit=8, backups=2) as log:
                for n in range(5):
                    log.write(f"{n:07d}\n")
            self.assertEqual({p.name for p in Path(folder).iterdir()},
                             {"follow.jsonl", "follow.jsonl.1", "follow.jsonl.2"})
            self.assertEqual(path.read_text(), "0000004\n")
            self.assertEqual(Path(f"{path}.2").read_text(), "0000002\n")


class MainTests(unittest.TestCase):
    def test_cli_defaults_and_error_logging(self):
        with tempfile.TemporaryDirectory() as folder:
            old_directory = Path.cwd()
            try:
                os.chdir(folder)
                Path("config.toml").write_text("settle = 0.3\ndiscard = 0.5\n")
                argv = ["follow.py", "--hz", str(HOME),
                        "--low", str(HOME), "--high", str(VOICE)]

                def fake_run(config, directory, args, emit):
                    self.assertEqual(args.count, 0)
                    self.assertFalse(args.debug)
                    emit("traffic_sync", text="should be suppressed")
                    emit("call", count=1)
                    raise RuntimeError("test failure")

                with patch.object(sys, "argv", argv), \
                        patch.object(follow.signal, "signal"), \
                        patch.object(follow, "run", fake_run), \
                        redirect_stdout(StringIO()), redirect_stderr(StringIO()) as error:
                    self.assertEqual(follow.main(), 1)
                content = next(Path("logs").glob("*/follow.jsonl")).read_text()
                self.assertNotIn("traffic_sync", content)
                self.assertIn('"event": "call"', content)
                self.assertIn("test failure", error.getvalue())
            finally:
                os.chdir(old_directory)
