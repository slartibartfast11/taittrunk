"""Receive-only DSD-FME band survey. Run alongside taittrunk's monitor.py."""
import argparse
from collections import Counter
from contextlib import ExitStack
import csv
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
import queue
import re
import time
import tomllib

from decoder import stream
from radio import receiver, stamp, tune

ANSI = re.compile(r"\x1b\[[0-9;]*m")
SYNC = re.compile(r"Sync:\s*[+-]?([\w.-]+)", re.I)


def frequency(value):
    try:
        hz = Decimal(value) * 1000000
        if hz.is_finite() and 100000000 <= hz <= 999999999 and hz == int(hz):
            return int(hz)
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("Expected MHz with whole-Hz precision")


class Evidence:
    def __init__(self):
        self.syncs = Counter()
        self.roles = Counter()
        self.current = None

    def feed(self, line):
        match = SYNC.search(line)
        if not match:
            if "no sync" in line.lower():
                self.current = None
            if self.current == "DMR" and "SLCO Connect Plus Control Channel" in line:
                self.roles["DMR control"] += 1
                self.current = None
            return False
        name = match[1].upper()
        if name == "NO":
            self.current = None
            return False
        self.current = name
        self.syncs[name] += 1
        if name == "P25P1":
            if re.search(r"\bTSBK\b", line):
                self.roles["P25 control"] += 1
            elif re.search(r"\bLDU[12]\b", line):
                self.roles["P25 voice"] += 1
        elif name == "DMR":
            if re.search(r"\|\s*(?:VC[1-6]|VLC|VOICE(?! CACH))\b", line, re.I):
                self.roles["DMR voice"] += 1
        return True

    def label(self):
        labels = []
        for name, count in self.syncs.most_common():
            prefix = {"P25P1": "P25", "DMR": "DMR"}.get(name)
            matches = [role for role, n in self.roles.items()
                       if n >= 2 and role.split()[0] == prefix]
            labels.extend(matches or [name + (" sync" if count > 1 else " single sync")])
        return " + ".join(labels) or "no sync"


def observe(lines, start, dwell, hz, sweep, output):
    evidence = Evidence()
    end = start + dwell
    while True:
        try:
            received, raw = lines.get(timeout=max(0, end - time.monotonic()))
        except queue.Empty:
            break
        if raw is None:
            raise RuntimeError("DSD-FME exited. Check decoder.log")
        if received < start:
            continue
        if received >= end:
            break
        line = ANSI.sub("", raw).strip()
        if evidence.feed(line) or "SLCO Connect Plus Control Channel" in line:
            print(json.dumps(dict(sweep=sweep, hz=hz, ms=round((received-start)*1000, 1),
                                  line=line)), file=output)
    return evidence


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("start", type=frequency, help="first frequency in MHz")
    cli.add_argument("stop", type=frequency, help="inclusive upper limit in MHz")
    cli.add_argument("--step", type=int, default=12500, help="step in Hz")
    cli.add_argument("--dwell", type=float, default=1.0, help="seconds after discard")
    cli.add_argument("--passes", type=int, default=1)
    cli.add_argument("--config", default="config.toml")
    cli.add_argument("--preview", action="store_true")
    cli.add_argument("--all", action="store_true", help="print quiet channels too")
    args = cli.parse_args()
    if args.start > args.stop or args.step <= 0 or args.passes < 1:
        cli.error("Check range, step and pass count")
    if not math.isfinite(args.dwell) or args.dwell <= 0:
        cli.error("Dwell must be finite and positive")
    channels = range(args.start, args.stop+1, args.step)
    print(f"{len(channels)} channels, {channels[0]/1e6:.6f} to {channels[-1]/1e6:.6f} MHz,"
          f" step {args.step} Hz, {args.passes} pass(es)", flush=True)
    if args.preview:
        return
    config = tomllib.loads(Path(args.config).read_text())
    if not (0.02 <= config["settle"] <= 10 and 0 <= config["discard"] <= 10):
        cli.error("Check config settle and discard")
    directory = Path("logs") / stamp().replace(":", "-")
    directory.mkdir(parents=True)
    print("Logging to", directory, flush=True)
    with ExitStack() as stack:
        output = stack.enter_context((directory / "sync.jsonl").open("w", buffering=1))
        summary = stack.enter_context((directory / "summary.csv").open("w", newline="", buffering=1))
        writer = csv.writer(summary)
        writer.writerow(["time", "pass", "hz", "MHz", "status", "label", "syncs", "evidence"])
        lines = stack.enter_context(stream(config["command"], directory))
        link = stack.enter_context(receiver(config, directory))
        for sweep in range(1, args.passes+1):
            for index, hz in enumerate(channels, 1):
                when = stamp()
                result = tune(link, hz, probe=False)
                evidence = Evidence()
                label = "tune failed: " + result["status"] + " pulse " + str(result["pulse"])
                if result["accepted"]:
                    start = time.monotonic() + config["discard"]
                    evidence = observe(lines, start, args.dwell, hz, sweep, output)
                    label = evidence.label()
                mhz = f"{hz/1e6:.6f}"
                writer.writerow([when, sweep, hz, mhz, result["status"], label,
                                 json.dumps(evidence.syncs), json.dumps(evidence.roles)])
                if args.all or label != "no sync":
                    print(f"{mhz} - {label}  ({sum(evidence.syncs.values())} syncs)", flush=True)
                if index % 25 == 0 or index == len(channels):
                    print(f"Pass {sweep}: {index}/{len(channels)} at {mhz} MHz", flush=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped")
