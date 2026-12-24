"""Survey advertised control frequencies from one prior events.jsonl."""
import argparse
from collections import Counter
import json
from pathlib import Path
from queue import Empty
import time
import tomllib

from decoder import Parser, stream
from radio import receiver, stamp, tune


def candidates(path):
    channels = {}
    with path.open() as source:
        for line in source:
            row = json.loads(line)
            kind = row["event"]
            if kind in ("control", "secondary", "neighbour"):
                channels.setdefault(kind, {})[row["hz"]] = row.get("SITE")
    ordered = {}
    for kind in ("control", "secondary", "neighbour"):
        for hz, site in sorted(channels.get(kind, {}).items()):
            ordered.setdefault(hz, (kind, site))
    if not channels.get("control"):
        raise ValueError("No primary control broadcast in this capture")
    return list(ordered.items())


def observe(lines, start, end, folder):
    parser = Parser()
    counts = Counter()
    sites = set()
    first = None
    with (folder / "decoder.log").open("w", buffering=1) as raw, \
            (folder / "events.jsonl").open("w", buffering=1) as events:
        while True:
            try:
                received, line = lines.get(timeout=max(0, end - time.monotonic()))
            except Empty:
                break
            if line is None:
                raise RuntimeError("Decoder stopped. Inspect the combined decoder.log")
            if received >= end:
                break
            if received < start:
                continue
            raw.write(line)
            event = parser.parse(line)
            if not event:
                continue
            elapsed = round(received - start, 3)
            print(json.dumps(dict(seconds=elapsed, **event)), file=events)
            kind = event["event"]
            counts[event.get("protocol", kind)] += 1
            if kind in ("control", "dmr_site"):
                if first is None:
                    first = elapsed
                if kind == "control":
                    sites.add(f'{event.get("SYSID")}/{event.get("SITE")}@{event["hz"]}')
                else:
                    sites.add(f'DMR {event["network"]}/{event["site"]}')
    return dict(counts=dict(counts), observed=sorted(sites), first_site_seconds=first)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("capture", type=Path)
    cli.add_argument("--config", default="config.toml")
    cli.add_argument("--preview", action="store_true")
    args = cli.parse_args()
    plan = candidates(args.capture)
    plan.append((plan[0][0], ("recheck", plan[0][1][1])))
    if args.preview:
        for hz, (role, site) in plan:
            print(hz, role, site)
        return
    with open(args.config, "rb") as source:
        config = tomllib.load(source)
    if not (0 < config["dwell"] <= 3600 and 0 <= config["discard"] <= 60
            and 0.02 <= config["settle"] <= 10):
        cli.error("Check dwell, discard and settle")
    root = Path("logs") / stamp().replace(":", "-")
    root.mkdir(parents=True)
    print("Logging to", root, flush=True)
    with (root / "summary.jsonl").open("w", buffering=1) as report, \
            stream(config["command"], root) as lines, receiver(config, root) as link:
        for index, (hz, (role, site)) in enumerate(plan, 1):
            folder = root / f"{index:02d}-{hz}"
            folder.mkdir()
            print(folder.name, role, site, flush=True)
            row = dict(time=stamp(), role=role, advertised_site=site,
                       **tune(link, hz, config["probe_rssi"]))
            if row["accepted"]:
                start = time.monotonic() + config["discard"]
                row.update(observe(lines, start, start + config["dwell"], folder))
            print(json.dumps(row), file=report)
            print(json.dumps(row), flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
