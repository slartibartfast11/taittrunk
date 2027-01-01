"""Local JSON definitions of Tier III networks. All file frequencies are MHz."""
from dataclasses import dataclass, field
from pathlib import Path
import json

from fast_ccr import mhz_to_hz


@dataclass
class Site:
    hz: int
    syscode: int
    label: int | str
    colour: int | None = None
    configured: dict = field(default_factory=dict)
    overrides: dict = field(default_factory=dict)


@dataclass
class Network:
    name: str
    sites: list[Site]
    low: int
    high: int
    base: int | None
    step: int | None
    infer: bool
    channels: dict


def frequency(value):
    hz = mhz_to_hz(value)
    if not 100_000_000 <= hz <= 999_999_999:
        raise ValueError("Receive frequencies must be between 100 and 999.999999 MHz")
    return hz


def channel_map(values, low, high):
    if not isinstance(values, dict):
        raise ValueError("lcn_map must be an object of LPCN: MHz pairs")
    mapping = {}
    for key, value in values.items():
        n = int(key)
        hz = frequency(value)
        if not 1 <= n <= 4094 or n in mapping or not low <= hz <= high:
            raise ValueError(f"Invalid, duplicate or out-of-range LPCN mapping: {key}")
        mapping[n] = hz
    return mapping


def load_network(path):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key: {key}")
            obj[key] = value
        return obj

    raw = json.loads(Path(path).read_text(), object_pairs_hook=unique_object)
    if not isinstance(raw, dict):
        raise ValueError("Network profile must be a JSON object")
    name = raw["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Network name required")
    low, high = map(frequency, raw["receive_range_mhz"])
    if low > high:
        raise ValueError("Receive range reversed")
    plan = raw.get("bandplan")
    base = step = None
    infer = False
    if plan is not None:
        base = frequency(plan["base_mhz"])
        step = mhz_to_hz(plan["step_mhz"])
        infer = plan.get("infer", False)
        if type(infer) is not bool:
            raise ValueError("bandplan.infer must be a boolean")
    channels = channel_map(raw.get("lcn_map", {}), low, high)
    sites = []
    for entry in raw["sites"]:
        hz = frequency(entry["control_mhz"])
        code = entry["syscode"]
        if not isinstance(code, str):
            raise ValueError("syscode must be a hexadecimal string")
        syscode = int(code, 16)
        label = entry["id"]
        colour = entry.get("colour")
        if not isinstance(label, (str, int)) or isinstance(label, bool) or label == "":
            raise ValueError("Site id must be a nonempty string or integer")
        if not low <= hz <= high or not 0 <= syscode <= 0x3fff:
            raise ValueError("Control frequency or SYS code out of range")
        if colour is not None and (type(colour) is not int or not 0 <= colour <= 15):
            raise ValueError("Colour must be null or 0–15")
        sites.append(Site(hz, syscode, label, colour,
                          channel_map(entry.get("lcn_map", {}), low, high)))
    if not sites or len({s.hz for s in sites}) != len(sites):
        raise ValueError("At least one site and unique control frequencies required")
    return Network(name, sites, low, high, base, step, infer, channels)


def configure(args):
    network = load_network(args.network)
    all_controls = {site.hz for site in network.sites}
    sites = network.sites
    if args.site:
        requested = set(args.site)
        if not requested <= all_controls:
            raise ValueError("--site references a control not present in profile")
        sites = [s for s in sites if s.hz in requested]
    args.low, args.high = network.low, network.high
    args.base, args.step = network.base, network.step
    args.infer = network.infer if args.infer is None else args.infer
    if args.infer and network.base is None:
        raise ValueError("Inference enabled but no bandplan provided")
    shared_overrides = {}
    for value in args.map:
        key, freq = value.split("=", 1)
        mapping = shared_overrides
        if ":" in key:
            control, key = key.split(":", 1)
            hz = frequency(control)
            site = next((s for s in sites if s.hz == hz), None)
            if site is None:
                raise ValueError("Map override references unselected control")
            mapping = site.overrides
        mapping.update(channel_map({key: freq}, network.low, network.high))
    return network, sites, shared_overrides, all_controls


def resolve(call, site, args, shared, global_map):
    """Explicit on-air frequency, CLI overrides, site/global map, then hypothesis."""
    if call.get("absolute_hz") is not None:
        return call["absolute_hz"], "absolute_broadcast"
    n = call["lpcn"]
    if not 1 <= n <= 4094:
        return None, "invalid_lpcn"
    for mapping, method in ((site.overrides, "site_override"),
                            (shared, "global_override"),
                            (site.configured, "site_profile_map"),
                            (global_map, "network_profile_map")):
        if n in mapping:
            return mapping[n], method
    if args.infer:
        return args.base + n * args.step, "inferred_bandplan"
    return None, "unmapped"
