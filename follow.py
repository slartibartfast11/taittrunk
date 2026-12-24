"""Receive-only grant excursion test for taittrunk. Run beside monitor.py."""
import argparse
import json
from pathlib import Path
import queue
import re
import time
import tomllib

from decoder import Parser, stream
from radio import receiver, stamp, tune


def window(lines, start, seconds, repeat=False):
    parser = Parser()
    end = start + seconds
    while True:
        if time.monotonic() >= end:
            if not repeat:
                return
            yield time.monotonic(), {"event": "idle"}
            end = time.monotonic() + seconds
        try:
            received, line = lines.get(timeout=max(0, end - time.monotonic()))
        except queue.Empty:
            continue
        if line is None:
            raise RuntimeError("Decoder exited. Check decoder.log")
        if received < start:
            continue
        event = parser.parse(line)
        if event:
            yield received, event


def run(config, directory, args, emit):
    with stream(config["command"], directory) as lines, receiver(config, directory) as link:
        def move(hz):
            start = time.monotonic()
            result = tune(link, hz, probe=False)
            ready = time.monotonic()
            emit("tune", **result, serial_ms=round(1000*(ready-start), 1))
            if not result["accepted"]:
                raise RuntimeError("Tune failed. Check wire.log")
            return start, ready + config["discard"]

        expected = None
        for attempt in range(args.count + 1):
            sent, start = move(args.hz)
            locked = False
            reported = False
            for received, event in window(lines, start, 60, repeat=True):
                if event["event"] == "idle":
                    if not locked:
                        raise RuntimeError("No matching control report in 60s")
                    emit("waiting", identity=expected)
                    locked = False
                    continue
                if event["event"] == "control":
                    if event["hz"] != args.hz or not event.get("SITE"):
                        locked = False
                        continue
                    identity = [event.get(k) for k in ("SYSID", "RFSS", "SITE")]
                    if expected is None:
                        expected = identity
                    if identity != expected:
                        raise RuntimeError("Control identity changed")
                    locked = True
                    if not reported:
                        reported = True
                        emit("home", identity=identity, report=event,
                             elapsed_ms=round(1000*(received-sent), 1))
                        locked = True
                        if attempt == args.count:
                            return
                if not locked or event["event"] != "grant":
                    continue
                target = event["hz"]
                if not args.low <= target <= args.high:
                    emit("outside_range", hz=target)
                    continue
                if target == args.hz:
                    continue
                if time.monotonic() - received > 0.25:
                    continue
                emit("follow", attempt=attempt+1, grant=event)
                sent, start = move(target)
                syncs = 0
                voice = 0
                for arrival, item in window(lines, start, args.hold):
                    if item["event"] == "control":
                        emit("unexpected_control", report=item)
                        break
                    if item["event"] != "sync" or not item["protocol"].startswith("P25"):
                        continue
                    syncs += 1
                    if re.search(r"\b(?:LDU[12]|[24]V)\b", item["text"], re.I):
                        voice += 1
                    emit("traffic_sync", hz=target, text=item["text"],
                         since_grant_ms=round(1000*(arrival-received), 1))
                emit("returning", hz=target, syncs=syncs, voice_markers=voice)
                break


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", default="config.toml")
    cli.add_argument("--hz", type=int, required=True)
    cli.add_argument("--low", type=int, required=True)
    cli.add_argument("--high", type=int, required=True)
    cli.add_argument("--count", type=int, default=5)
    cli.add_argument("--hold", type=float, default=2.0)
    args = cli.parse_args()
    config = tomllib.loads(Path(args.config).read_text())
    if not (100000000 <= args.low <= args.hz <= args.high <= 999999999
            and args.count > 0 and 0 < args.hold <= 30
            and 0.02 <= config["settle"] <= 10 and 0 <= config["discard"] <= 10):
        cli.error("Check frequency bounds, count, hold, settle and discard")
    directory = Path("logs") / stamp().replace(":", "-")
    directory.mkdir(parents=True)
    print(directory, flush=True)
    with (directory / "follow.jsonl").open("w", buffering=1) as output:
        def emit(kind, **data):
            line = json.dumps(dict(time=stamp(), event=kind, **data))
            print(line, file=output)
            if kind != "traffic_sync":
                print(line, flush=True)
        run(config, directory, args, emit)


if __name__ == "__main__":
    main()
