import queue
import time
import unittest
from types import SimpleNamespace

import bandscan
import dmr_discover
import tier3_follow


class TrackingTests(unittest.TestCase):
    def test_repeated_voice(self):
        evidence = bandscan.Evidence()
        for n in (1, 2):
            evidence.feed(f"Sync: +DMR [slot1] slot2 | Color Code=01 | VC{n}")
        self.assertEqual(evidence.label(), "DMR voice")

    def test_connect_plus(self):
        line = "Connect Plus Group Voice Channel Grant; Target: 42; Source: 123; LCN: 7; TS: 2;"
        self.assertEqual(dmr_discover.parse(line), ("grant", (2, 42, 123, 7)))

    def get_grant(self, identity):
        args = SimpleNamespace(hz=400000000, syscode=0x3405, tg=[], mapping={7: 400012500})
        start = time.monotonic()
        lines = queue.SimpleQueue()
        for line in [
            "C_ALOHA_SYS_PARMS: Huge; " + identity,
            "Talkgroup Voice Channel Grant (TV_GRANT) - Logical",
            "LPCN: 0007; TS: 2; LPCN+TS: 0016; Target: 42 - Source: 123",
            None,
        ]:
            lines.put((time.monotonic(), line))
        return tier3_follow.grant(lines, start, args, lambda *a, **kw: None, {})

    def test_same_system_during_startup(self):
        generic = self.get_grant("Net ID: 2; Site ID: 1.6; Cat: AB; SYS: 3405;")
        branded = self.get_grant("Net ID: 1; Site ID: 5; SYS: 3405; Capacity Max")
        self.assertEqual(generic, branded)
        self.assertEqual(generic["hz"], 400012500)

    def test_wrong_system(self):
        with self.assertRaisesRegex(RuntimeError, "Unexpected serving site"):
            self.get_grant("Net ID: 1; Site ID: 6; SYS: 3406;")

    def test_local_profiles(self):
        args = SimpleNamespace(hz=400000000, map=["7=400025000"])
        profile = {"syscode": 0x3405, "colour": 7, "channels": {"7": 400012500}}
        config = {"tier3": {str(args.hz): profile}}
        tier3_follow.configure_site(args, config)
        self.assertEqual(args.mapping, {7: 400025000})
        self.assertEqual(args.colour, 7)
        args.hz += 12500
        with self.assertRaises(KeyError):
            tier3_follow.configure_site(args, config)
