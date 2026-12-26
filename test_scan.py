from contextlib import contextmanager
from pathlib import Path
import queue
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import scan


def line(kind, slot=1):
    return f"Sync: +DMR [SLOT{slot}] | Color Code=01 | {kind}"


class ScanTests(unittest.TestCase):
    def test_payload_bursts_on_both_slots(self):
        for slot in (1, 2):
            for kind in ("VC1", "VC2", "VC3", "VC4", "VC5", "VC6", "VC1*", "VOICE"):
                self.assertEqual(scan.voice_burst(line(kind, slot))["slot"], slot)
        self.assertEqual(scan.voice_burst("\x1b[31m"+line("VC3")+"\x1b[0m")["burst"], "VC3")

    def test_data_headers_and_idle_never_hold(self):
        for kind in ("CSBK", "IDLE", "DATA", "GPS", "DATA HEADER", "VLC",
                     "TLC", "VOICE CACH", "IDLE | VOICE", "VC10"):
            self.assertIsNone(scan.voice_burst(line(kind)), kind)
        self.assertIsNone(scan.voice_burst("Sync: +P25p1 | VC1"))
        self.assertIsNone(scan.voice_burst("Activity Update TS1: Group Voice"))

    def test_probe_skips_data_and_stale_voice(self):
        now = time.monotonic()
        lines = queue.Queue()
        for timestamp, value in [(now-1, line("VC1")), (now, line("GPS")),
                                 (now+.001, line("IDLE")), (now+.002, line("VC2", 2))]:
            lines.put((timestamp, value))
        voice, count = scan.probe(lines, now, .1)
        self.assertEqual(voice["slot"], 2)
        self.assertEqual(count, 3)

    def test_only_data_times_out(self):
        now = time.monotonic()
        lines = queue.Queue()
        lines.put((now, line("CSBK")))
        lines.put((now, line("GPS")))
        voice, count = scan.probe(lines, now, .01)
        self.assertIsNone(voice)
        self.assertEqual(count, 2)

    def test_eof_is_error(self):
        now = time.monotonic()
        lines = queue.Queue()
        lines.decoder_error = "Decoder exited with status 7"
        lines.put((now, None))
        with self.assertRaisesRegex(RuntimeError, "status 7"):
            scan.probe(lines, now, .1)
        lines.put((now, None))
        with self.assertRaisesRegex(RuntimeError, "status 7"):
            scan.hold(lines, .1)

    def simulate_hold(self, schedule):
        # Queue and clock advance together, without real-time sleeps.
        clock = [100.0]
        pending = [(100.0 + offset, value) for offset, value in schedule]

        def get(timeout):
            end = clock[0] + timeout
            if not pending or pending[0][0] >= end:
                clock[0] = end
                raise queue.Empty
            received, value = pending.pop(0)
            clock[0] = max(clock[0], received)
            return received, value

        with patch.object(scan.time, "monotonic", side_effect=lambda: clock[0]):
            count = scan.hold(SimpleNamespace(get=get), 4)
        return clock[0] - 100.0, count

    def test_hold_resets_on_voice_on_both_slots(self):
        elapsed, count = self.simulate_hold([
            (3, line("VC1", 1)),
            (6, line("VC2", 2)),
            (9, line("VC3", 1)),
            (12, line("IDLE")),
            (13.1, line("VC4")),
        ])
        self.assertEqual((elapsed, count), (13, 3))

    def test_data_does_not_extend_hang(self):
        elapsed, count = self.simulate_hold([
            (1, line("GPS")),
            (2, line("VLC")),
            (3, line("CSBK")),
            (4.1, line("VC1")),
        ])
        self.assertEqual((elapsed, count), (4, 0))

    def test_stale_voice_does_not_shorten_hang(self):
        elapsed, count = self.simulate_hold([(-2, line("VC1"))])
        self.assertEqual((elapsed, count), (4, 1))

    def test_decoder_preserves_gain_and_input(self):
        command = ["dsd-fme", "-i", "pulse:3", "-g", "10", "-o", "null",
                   "-ft", "-V2", "-N", "-T", "-6", "raw.wav", "-P", "-q"]
        self.assertEqual(scan.decoder_command(command),
                         ["dsd-fme", "-i", "pulse:3", "-g", "10", "-fs",
                          "-V", "3", "-o", "pulse"])
        self.assertEqual(scan.decoder_command(["dsd-fme", "-opulse:3"])[-1], "pulse:3")
        self.assertEqual(scan.decoder_command(command, mute=True)[-1], "null")

    def test_channel_list_override_and_validation(self):
        config = {"frequencies": [400000000], "scan": {"frequencies": [401000000, 401000000]}}
        self.assertEqual(scan.configured_frequencies(config, []), [401000000])
        self.assertEqual(scan.configured_frequencies(config, [402000000]), [402000000])
        with self.assertRaisesRegex(ValueError, "integer Hz"):
            scan.configured_frequencies(config, [401.0])

    def test_run_continues_past_data_and_holds_voice(self):
        moves = []
        events = []
        channels = [400000000, 400012500, 400025000]
        config = {"discard": 0}
        args = SimpleNamespace(debug=False, passes=1, dwell=.6, hold=4)

        @contextmanager
        def fake_stream(*args, **kwargs):
            yield SimpleNamespace(dropped=0)

        @contextmanager
        def fake_receiver(*args, **kwargs):
            yield object()

        def tune(link, hz, probe):
            moves.append(hz)
            return {"accepted": True, "hz": hz}

        burst = scan.voice_burst(line("VC2"))
        with patch.object(scan, "stream", fake_stream), \
                patch.object(scan, "receiver", fake_receiver), \
                patch.object(scan, "tune", tune), \
                patch.object(scan, "probe", side_effect=[(None, 10), (burst, 4), (None, 0)]), \
                patch.object(scan, "hold", return_value=50) as hold:
            result = scan.run(config, Path("."), args, channels, ["dsd-fme"],
                              lambda kind, **fields: events.append(kind))
        self.assertEqual(moves, channels)
        hold.assert_called_once()
        self.assertEqual(hold.call_args.args[1], 4)
        self.assertEqual(events, ["skip", "voice", "resume", "skip"])
        self.assertEqual(result, {"passes": 1, "visits": 3, "hits": 1})
