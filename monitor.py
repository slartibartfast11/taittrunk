"""Camp on the current channel, tune one frequency or replay a decoder log."""
import argparse
from collections import Counter
from contextlib import nullcontext
import json
from pathlib import Path
import queue
import time
import tomllib

from decoder import Parser, stream
from radio import receiver, stamp, tune


def listen(lines, start, duration, emit):
    parser = Parser()
    counts = Counter()
    while True:
        timeout = None
        if duration:
            timeout = start + duration - time.monotonic()
            if timeout <= 0:
                break
        try:
            received, line = lines.get(timeout=timeout)
        except queue.Empty:
            break
        if line is None:
            raise RuntimeError("Decoder exited. Check decoder.log")
        if received < start:
            continue
        event = parser.parse(line)
        if event:
            counts[event.get("protocol", event["event"])] += 1
            emit(event)
    emit(dict(event="summary", counts=dict(counts)))


def main(survey=False):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", default="config.toml")
    if not survey:
        mode = cli.add_mutually_exclusive_group()
        mode.add_argument("--hz", type=int)
        mode.add_argument("--replay", type=Path)
    args = cli.parse_args()
    if not survey and args.replay:
        parser = Parser()
        with args.replay.open(errors="replace") as source:
            for line in source:
                event = parser.parse(line)
                if event:
                    print(json.dumps(event))
        return

    with open(args.config, "rb") as source:
        config = tomllib.load(source)
    channels = config["frequencies"] if survey else [args.hz]
    if not channels:
        cli.error("Add integer Hz values to frequencies in config.toml")
    if not (0 < config["dwell"] and 0 <= config["discard"] and 0.02 <= config["settle"] <= 10):
        cli.error("Check dwell, discard and settle seconds")
    directory = Path("logs") / stamp().replace(":", "-")
    directory.mkdir(parents=True)
    print("Logging to", directory, flush=True)
    hardware = receiver(config, directory) if channels != [None] else nullcontext()
    with open(directory / "events.jsonl", "w", buffering=1) as output, \
            stream(config["command"], directory) as lines, hardware as link:
        for hz in channels:
            def emit(event):
                row = dict(time=stamp(), tuned_hz=hz, **event)
                print(json.dumps(row), file=output)
                if event["event"] != "sync":
                    print(json.dumps(row), flush=True)

            if link:
                result = tune(link, hz, config["probe_rssi"])
                emit(dict(event="tune", **result))
                if not result["accepted"]:
                    if not survey:
                        raise RuntimeError("Tune failed")
                    continue
            start = time.monotonic() + (config["discard"] if link else 0)
            listen(lines, start, config["dwell"] if survey else None, emit)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
