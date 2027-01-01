"""Offline profile loading and resolution regression tests."""
from argparse import Namespace, ArgumentTypeError
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from network_profile import configure, load_network, resolve
from tier3_follow_multi import self_test

EXAMPLE = Path(__file__).with_name("network.example.json")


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

    def test_decoder_and_simulated_call(self):
        self_test()


if __name__ == "__main__":
    unittest.main()
