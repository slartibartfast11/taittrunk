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
