"""Regression tests for dual-slot filtering, mapping evidence, and display."""
from contextlib import contextmanager, redirect_stdout
import csv
import io
import queue
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

from follower_display import Display, GrantLog, grant_outcome
from network_profile import Site
from tier3_follow_multi import traffic_visit, main

SITE = Site(451000000, 0x1001, 1, 1)
CALL = dict(hz=451250000, control_hz=451000000, site=1, syscode="1001",
            target=421, source=1001, slot=1, lpcn=100, grant_type="TV_GRANT",
            map_method="inferred_bandplan", attempt=1, frequency="451.250000")
VOICE = "Sync: +DMR [slot1] slot2 | Color Code=01 | VC1"
END = "Sync: +DMR [slot1] slot2 | Color Code=01 | TLC"
MATCH = "SLOT 1 TGT=421 SRC=1001"


class FakeLink:
    def __init__(self, cd):
        self.port = SimpleNamespace(cd=cd)

    def check_late(self):
        pass


def simulate(raw=(), cd=True, skip_encrypted=False, discard=0, link=None):
    lines = queue.SimpleQueue()
    events = []
    ready = time.monotonic()
    for line in raw:
        lines.put((ready+discard,line))
    args = SimpleNamespace(discard=discard, acquire=.04, maximum=.3,
                           hang=.04, carrier_drop=.02, skip_encrypted=skip_encrypted)
    result = traffic_visit(lines, link or FakeLink(cd), SITE, CALL, ready, args,
                           lambda event, **details: events.append((event,details)))
    return result, events


class FollowerTests(unittest.TestCase):
    def test_other_slot_encryption_does_not_abort_clear_call(self):
        result, events = simulate([
            VOICE, MATCH,
            "Sync: +DMR slot1 [slot2] | Color Code=01 | VLC",
            "SLOT 2 TGT=999 SRC=2002 Encrypted", END
        ], skip_encrypted=True)
        self.assertTrue(result["target_match"])
        self.assertEqual(result["reason"], "terminator")
        self.assertNotIn("encryption", [kind for kind, _ in events])

    def test_granted_call_encryption_can_abort(self):
        result, events = simulate([VOICE, MATCH+" Encrypted"], skip_encrypted=True)
        self.assertEqual(result["reason"], "encrypted")
        self.assertEqual(grant_outcome(result), "confirmed")
        self.assertIn("encryption", [kind for kind, _ in events])

    def test_same_slot_different_target_encryption_does_not_abort(self):
        result, _ = simulate([VOICE, MATCH, VOICE,
                              "SLOT 1 TGT=999 SRC=2002 Encrypted", END],
                             skip_encrypted=True)
        self.assertEqual(result["reason"], "terminator")

    def test_crc_error_invalidates_pending_identity(self):
        result, events = simulate([VOICE,
            "Sync: +DMR [slot1] slot2 | Color Code=01 | VLC CRC ERR",
            MATCH, END])
        self.assertFalse(result["target_match"])
        self.assertEqual(grant_outcome(result), "slot_activity")
        self.assertNotIn("matched_call", [kind for kind, _ in events])

    def test_crc_detail_invalidates_pending_identity(self):
        result, _ = simulate([VOICE, "CRC ERR", MATCH, END])
        self.assertFalse(result["target_match"])

    def test_other_slot_lc_clears_pending_identity(self):
        result, _ = simulate([VOICE, "SLOT 2 TGT=999 SRC=2002", MATCH, END])
        self.assertFalse(result["target_match"])

    def test_outcome_no_carrier(self):
        result, _ = simulate(cd=False)
        self.assertEqual(grant_outcome(result), "no_carrier")
        self.assertFalse(result["carrier_at_tune"])

    def test_dcd_release_during_discard_not_traffic(self):
        class Port:
            def __init__(self):
                self.samples = 0
            @property
            def cd(self):
                self.samples += 1
                return self.samples == 1
        link = FakeLink(False)
        link.port = Port()
        result, _ = simulate(link=link, discard=.02)
        self.assertTrue(result["carrier_at_tune"])
        self.assertFalse(result["carrier_seen"])
        self.assertEqual(grant_outcome(result), "no_carrier")

    def test_outcome_carrier_only_and_confirmed(self):
        result, _ = simulate()
        self.assertEqual(grant_outcome(result), "carrier_only")
        result, _ = simulate([VOICE, MATCH, END])
        self.assertEqual(grant_outcome(result), "confirmed")

    def test_wrong_site_never_confirms(self):
        result, _ = simulate([VOICE, MATCH,
            "SLC_P_SYS_PARMS: Large; Net ID: 1; Site ID: 2; SYS: 1002;"])
        self.assertTrue(result["target_match"])
        self.assertEqual(grant_outcome(result), "wrong_site")

    def test_csv_preserves_result_and_display_counts(self):
        result, _ = simulate([VOICE, MATCH, END])
        event = dict(CALL, **result, outcome=grant_outcome(result))
        buffer = io.StringIO()
        GrantLog(buffer).record("test-time", event)
        buffer.seek(0)
        row, = csv.DictReader(buffer)
        self.assertEqual(row["outcome"], "confirmed")
        self.assertEqual(row["control_mhz"], "451.000000")
        self.assertEqual(row["traffic_mhz"], "451.250000")
        self.assertEqual(row["lpcn"], "100")
        display = Display("Fictional test", "/tmp/test", True)
        display.event("control_tune", dict(site=1, syscode="1001", frequency="451.000000"))
        display.event("site", {})
        display.event("traffic_tune", CALL)
        self.assertIn("SYS 1001", display.control_line())
        self.assertIn("TG: 421", display.call_line())
        display.event("traffic_result", event)
        self.assertIn("Matched 1", display.stats_line())
        self.assertIn("CONFIRMED", display.recent[0])
        display.event("control_tune", dict(site=2, syscode="1002", frequency="452.000000"))
        self.assertEqual(display.call_line(), "TG / TARGET: --")


    def test_main_writes_one_row_for_each_attempt(self):
        lines = queue.SimpleQueue()
        site_codes = {451000000: "1001", 452000000: "1002"}

        class Receiver(FakeLink):
            def fast_tune(self, hz, settle):
                self.port.cd = hz != 451250000
                if hz in site_codes:
                    raw = [
                        f"C_ALOHA_SYS_PARMS: Large; Net ID: 1; Site ID: 1; SYS: {site_codes[hz]};",
                        "Talkgroup Voice Channel Grant (TV_GRANT) - Logical",
                        "LPCN: 0100; TS: 1; LPCN+TS: 0199; Target: 00000421 - Source: 00001001",
                    ]
                elif hz == 451275000:
                    raw = [VOICE, MATCH, END]
                else:
                    raw = []
                # Fake future timestamps represent new decoded console lines
                # arriving just after the receiver returns from its tune.
                for line in raw:
                    lines.put((time.monotonic()+.001, line))
                return {"ack_ms": 17.0, "tune_ms": 47.0}

        @contextmanager
        def fake_receiver(*args):
            yield Receiver(True)

        @contextmanager
        def fake_stream(*args):
            yield lines

        with TemporaryDirectory() as d:
            d = Path(d)
            config = d/"config.toml"
            config.write_text('device = "fake"\ncommand = ["fake"]\n')
            output = d/"session"
            argv = ["tier3_follow_multi.py", "--config", str(config),
                    "--network", str(Path(__file__).with_name("network.example.json")),
                    "--output", str(output), "--no-tui", "--visits", "2",
                    "--discard", "0", "--acquire", ".1", "--cc-dwell", ".1",
                    "--hang", ".1", "--maximum", ".5"]
            with patch("tier3_follow_multi.receiver", fake_receiver), \
                 patch("tier3_follow_multi.stream", fake_stream), \
                 patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()):
                self.assertEqual(main(), 0)
            with (output/"grant_outcomes.csv").open() as file:
                rows = list(csv.DictReader(file))
            self.assertEqual([r["outcome"] for r in rows], ["confirmed", "no_carrier"])
            self.assertEqual([r["traffic_mhz"] for r in rows], ["451.275000", "451.250000"])
            self.assertEqual([r["site"] for r in rows], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
