"""Offline profile loading and resolution regression tests."""
from argparse import Namespace, ArgumentTypeError
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from network_profile import configure, load_network, resolve
from tier3_follow_multi import self_test

EXAMPLE = Path(__file__).with_name("network.example.json")
SPLIT_EXAMPLE = Path(__file__).with_name("network.split.example.json")


class ProfileTests(unittest.TestCase):
    def args(self, **kw):
        return Namespace(**dict(dict(network=EXAMPLE, site=None, infer=None, map=[]), **kw))

    def test_selection_and_all_controls(self):
        args = self.args(site=[451000000])
        network, sites, overrides, controls = configure(args)
        self.assertEqual([s.label for s in sites], [1])
        self.assertEqual(controls, {451000000, 452000000})
        self.assertFalse(args.infer)
        self.assertEqual(resolve({"lpcn": 100}, sites[0], args, overrides, network.channels),
                         (451275000, "site_profile_map"))
        self.assertEqual(resolve({"lpcn": 101}, sites[0], args, overrides, network.channels),
                         (451262500, "network_profile_map"))
        self.assertEqual(resolve({"lpcn": 102}, sites[0], args, overrides, network.channels),
                         (None, "unmapped"))

    def test_override_precedence_and_inference(self):
        args = self.args(infer=True, map=["100=451.500", "451:100=451.600"])
        network, sites, overrides, _ = configure(args)
        self.assertEqual(resolve({"lpcn": 100}, sites[0], args, overrides, network.channels),
                         (451600000, "site_override"))
        self.assertEqual(resolve({"lpcn": 100}, sites[1], args, overrides, network.channels),
                         (451500000, "global_override"))
        self.assertEqual(resolve({"lpcn": 102}, sites[0], args, overrides, network.channels),
                         (451275000, "inferred_bandplan"))

    def test_no_bandplan(self):
        raw = json.loads(EXAMPLE.read_text())
        del raw["bandplan"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "network.json"
            path.write_text(json.dumps(raw))
            network = load_network(path)
            self.assertFalse(network.infer)
            self.assertIsNone(network.base)
            with self.assertRaises(ValueError):
                configure(self.args(network=path, infer=True))

    def test_invalid_profiles(self):
        for change in (
            lambda r: r["sites"].append(r["sites"][0]),
            lambda r: r["sites"][0].update(colour=16),
            lambda r: r["sites"][0].update(control_mhz="999"),
            lambda r: r["sites"][0].update(syscode="FFFF"),
            lambda r: r["bandplan"].update(step_mhz="0"),
            lambda r: r["lcn_map"].update({"4095": "451.4"}),
        ):
            raw = json.loads(EXAMPLE.read_text())
            change(raw)
            with TemporaryDirectory() as folder:
                path = Path(folder) / "network.json"
                path.write_text(json.dumps(raw))
                with self.assertRaises((ValueError, ArgumentTypeError)):
                    load_network(path)

    def test_unknown_control(self):
        with self.assertRaises(ValueError):
            configure(self.args(site=[454000000]))

    def test_segment_resolution_and_boundaries(self):
        args = self.args(network=SPLIT_EXAMPLE)
        network, sites, overrides, controls = configure(args)
        self.assertTrue(args.infer)
        self.assertIsNone(network.base)
        self.assertEqual(controls, {451000000, 454500000})
        # A segment is selected by LPCN, not by which site's CC sent it.
        for site in sites:
            for lpcn, hz, method in (
                (80, 451000000, "inferred_bandplan:lower"),
                (160, 452000000, "inferred_bandplan:lower"),
                (280, 454500000, "inferred_bandplan:upper"),
                (300, 454750000, "inferred_bandplan:upper"),
                (360, 455500000, "inferred_bandplan:upper"),
                (79, None, "unmapped_bandplan_segment"),
                (161, None, "unmapped_bandplan_segment"),
                (279, None, "unmapped_bandplan_segment"),
                (361, None, "unmapped_bandplan_segment"),
            ):
                with self.subTest(site=site.label, lpcn=lpcn):
                    self.assertEqual(resolve({"lpcn": lpcn}, site, args, overrides,
                                             network.channels), (hz, method))

    def test_segment_override_precedence_and_no_infer(self):
        args = self.args(network=SPLIT_EXAMPLE, map=["200=452.6", "451:300=454.8"])
        network, sites, overrides, _ = configure(args)
        for call, expected in (
            ({"lpcn": 100}, (451275000, "site_profile_map")),
            ({"lpcn": 101}, (451262500, "network_profile_map")),
            ({"lpcn": 200}, (452600000, "global_override")),
            ({"lpcn": 300}, (454800000, "site_override")),
            ({"lpcn": 4095, "absolute_hz": 454900000}, (454900000, "absolute_broadcast")),
        ):
            self.assertEqual(resolve(call, sites[0], args, overrides, network.channels),
                             expected)
        args = self.args(network=SPLIT_EXAMPLE, infer=False)
        network, sites, overrides, _ = configure(args)
        self.assertEqual(resolve({"lpcn": 300}, sites[0], args, overrides,
                                 network.channels), (None, "unmapped"))
        self.assertEqual(resolve({"lpcn": 100}, sites[0], args, overrides,
                                 network.channels), (451275000, "site_profile_map"))

    def test_invalid_segments(self):
        for change in (
            lambda r: r["bandplan"].update(segments=[]),
            lambda r: r["bandplan"].update(base_mhz="450"),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[80, 280]),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[160, 80]),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[0, 160]),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[80, 4095]),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[True, 160]),
            lambda r: r["bandplan"]["segments"][0].update(lpcn_range=[80.0, 160]),
            lambda r: r["bandplan"]["segments"][0].update(step_mhz="0"),
            lambda r: r["bandplan"]["segments"][0].update(name="upper"),
        ):
            raw = json.loads(SPLIT_EXAMPLE.read_text())
            change(raw)
            with TemporaryDirectory() as folder:
                path = Path(folder) / "network.json"
                path.write_text(json.dumps(raw))
                with self.assertRaises((ValueError, ArgumentTypeError)):
                    load_network(path)

    def test_segment_sorting_and_default_name(self):
        raw = json.loads(SPLIT_EXAMPLE.read_text())
        raw["bandplan"]["segments"].reverse()
        del raw["bandplan"]["segments"][0]["name"]
        with TemporaryDirectory() as folder:
            path = Path(folder) / "network.json"
            path.write_text(json.dumps(raw))
            network = load_network(path)
            self.assertEqual([segment.name for segment in network.segments],
                             ["lower", "280-360"])

    def test_decoder_and_simulated_call(self):
        self_test()


if __name__ == "__main__":
    unittest.main()
