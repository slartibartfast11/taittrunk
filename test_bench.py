import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

import decoder
import radio
from monitor import listen


class Bench(unittest.TestCase):
    def test_wire(self):
        self.assertEqual(radio.frame("R", "453200000"), b"R0945320000087\r")
        self.assertIsNone(radio.decode(b"+01R00"))

    def test_late_rejection(self):
        link = Mock(settle=0.3)
        parser = radio.Parser()
        link.exchange.side_effect = [
            list(parser.feed(radio.frame("+", "R"))),
            list(parser.feed(radio.frame("Q", "P") + radio.frame("-", "03R")))]
        self.assertFalse(radio.tune(link, 453200000)["accepted"])

    def test_neighbour(self):
        parse = decoder.Parser().parse
        parse("Adjacent Status Broadcast - Abbreviated")
        parse("RFSS [001] SITE [004]")
        parse("Up to Date (Correct) Valid RFSS Connection Active")
        row = parse("Frequency: 453.200000 MHz;")
        self.assertEqual((row["SITE"], row["hz"]), ("004", 453200000))

    def test_grant(self):
        parse = decoder.Parser().parse
        parse("Encrypted Group Voice Channel Grant")
        parse("SVC [44] CHAN [1002] Group [42]")
        self.assertEqual(parse("Frequency: 453.200000 MHz;")["Group"], "42")

    def test_live_pipe(self):
        command = [sys.executable, "-u", "-c",
                   "import time; print('Sync: +DMR'); "
                   "print('SLCO Connect Plus Control Channel - Net ID: 2 Site ID: 3'); time.sleep(5)"]
        events = []
        with tempfile.TemporaryDirectory() as folder:
            start = time.monotonic()
            with decoder.stream(command, Path(folder)) as lines:
                listen(lines, start, 0.6, events.append)
            self.assertIn("Sync:", (Path(folder) / "decoder.log").read_text())
        self.assertEqual(events[1]["site"], "3")
        self.assertEqual(events[-1]["counts"]["DMR"], 1)

    def test_startup(self):
        parse = decoder.Parser().parse
        parse("Group Voice Channel Grant Update - Implicit")
        warning = "Base Frequency Not Found - Iden: 2 or Channel not found in import file"
        self.assertEqual(parse(warning)["event"], "unresolved_frequency")
        self.assertIsNone(parse("Frequency: 453.200000 MHz;"))
        plan = "Iden: 2; Base Frequency: 453000000 Hz; Spacing: 6250 Hz;"
        self.assertEqual(parse(plan)["event"], "bandplan")
        parse("Group Voice Channel Grant Update - Implicit")
        parse("Channel 1 [2020] Group 1 [42][002A]")
        self.assertEqual(parse("Frequency: 453.200000 MHz;")["event"], "grant")

    def test_rssi_timing(self):
        from io import StringIO
        from survey_log import serial_times
        for reply, status in [(radio.frame("j", "064-1123"), "OK"),
                              (radio.frame("-", "06q"), "REJECTED")]:
            port = Mock(in_waiting=64)
            replies = iter([radio.frame("+", "R"), radio.frame("Q", "P"), reply])
            pending = []

            def write(data):
                pending.append(next(replies))
                return len(data)

            port.write.side_effect = write
            port.read.side_effect = lambda size: pending.pop() if pending else b""
            link = radio.Link(port, StringIO(), 0.2, 0.02)
            timing = {}
            result = radio.tune(link, 453200000, True, timing=timing)
            ready = time.monotonic()
            values = serial_times(timing, ready, ready + 0.5)
            self.assertEqual(result["rssi_status"], status)
            self.assertEqual(result["rssi_raw"], -1123 if status == "OK" else None)
            self.assertTrue(result["accepted"])
            self.assertLess(values["tune_reply_ms"], values["pulse_tx_ms"])
            self.assertLess(values["pulse_reply_ms"], values["rssi_tx_ms"])
            self.assertLess(values["rssi_reply_ms"], values["serial_ms"])

    def test_transition(self):
        from queue import SimpleQueue
        from survey_log import observe
        lines = SimpleQueue()
        for t in (9, 10.1, 11.2):
            lines.put((t, "Sync: +P25p1\n"))
        with tempfile.TemporaryDirectory() as folder:
            row = observe(lines, 11, 12, Path(folder), 10)
        self.assertEqual(row["transition_sync_ms"], 100)
        self.assertEqual(row["dwell_sync_ms"], 1200)
        self.assertEqual(row["counts"], {"P25p1": 1})
