"""Continuous receive-only P25 grant follower for taittrunk."""
import argparse
import json
from pathlib import Path
import queue
import re
import signal
import sys
import time
import tomllib
import traceback

from decoder import Parser, stream
from logfiles import RollingText
from radio import receiver, stamp, tune


DEBUG_EVENTS = {"tune", "traffic_sync", "follow", "returning",
                "outside_range", "unexpected_control", "reacquired"}


def window(lines, start, seconds, repeat=False):
    parser = Parser()
    dropped = getattr(lines, "dropped", 0)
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
            reason = getattr(lines, "decoder_error", None) or "Decoder exited"
            raise RuntimeError(f"{reason}. Check decoder.log")
        current_dropped = getattr(lines, "dropped", 0)
        if current_dropped != dropped:
            # Do not join fragments across a gap in the decoder output.
            parser = Parser()
            yield received, {"event": "decoder_overrun", "dropped": current_dropped}
            dropped = current_dropped
        if received < start:
            continue
        event = parser.parse(line)
        if event:
            yield received, event


def run(config, directory, args, emit):
    trace_mode = "rolling" if args.debug else "tail"
    with stream(config["command"], directory, trace_mode=trace_mode,
                max_pending=4096) as lines, receiver(
                    config, directory, trace_mode=trace_mode) as link:
        def move(hz):
            start = time.monotonic()
            result = tune(link, hz, probe=False)
            ready = time.monotonic()
            emit("tune", **result, serial_ms=round(1000*(ready-start), 1))
            if not result["accepted"]:
                raise RuntimeError(f"Tune failed for {hz}: {result}. Check wire.log")
            return start, ready + config["discard"]

        expected = None
        completed = 0
        recovering = False
        next_status = time.monotonic() + 300
        while True:
            sent, start = move(args.hz)
            last_control = None
            reported = False
            for received, event in window(lines, start, args.control_timeout, repeat=True):
                if event["event"] == "idle":
                    if last_control is None or received - last_control >= args.control_timeout:
                        if args.count:
                            raise RuntimeError("No matching control report within timeout")
                        emit("control_timeout", identity=expected,
                             retry_hz=args.hz, completed=completed)
                        recovering = True
                        break
                    if received >= next_status:
                        emit("status", identity=expected, completed=completed,
                             dropped_lines=lines.dropped)
                        next_status = received + 300
                    continue
                if event["event"] == "decoder_overrun":
                    last_control = None
                    emit("decoder_overrun", dropped_lines=event["dropped"])
                    continue
                if event["event"] == "control":
                    if event["hz"] != args.hz or not event.get("SITE"):
                        last_control = None
                        continue
                    identity = [event.get(k) for k in ("SYSID", "RFSS", "SITE")]
                    if expected is None:
                        expected = identity
                    if identity != expected:
                        raise RuntimeError(f"Control identity changed: {expected} -> {identity}")
                    last_control = received
                    if not reported:
                        reported = True
                        kind = "home" if completed == 0 or recovering else "reacquired"
                        emit(kind, identity=identity, elapsed_ms=round(1000*(received-sent), 1))
                        recovering = False
                        if args.count and completed >= args.count:
                            return completed
                if (last_control is None or event["event"] != "grant"
                        or received - last_control >= args.control_timeout):
                    continue
                target = event["hz"]
                if not args.low <= target <= args.high:
                    emit("outside_range", hz=target)
                    continue
                if target == args.hz or time.monotonic() - received > 0.25:
                    continue
                emit("follow", attempt=completed+1, grant=event)
                sent, start = move(target)
                syncs = 0
                voice = 0
                for arrival, item in window(lines, start, args.hold):
                    if item["event"] == "decoder_overrun":
                        emit("decoder_overrun", dropped_lines=item["dropped"])
                        continue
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
                completed += 1
                emit("returning", hz=target, syncs=syncs, voice_markers=voice)
                emit("call", count=completed, hz=target, group=event.get("Group"),
                     syncs=syncs, voice_markers=voice)
                # Continue on the validated home control channel. In finite
                # mode we still verify reacquisition after the final visit.
                break


def stop(signum, frame):
    raise KeyboardInterrupt


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", default="config.toml")
    cli.add_argument("--hz", type=int, required=True)
    cli.add_argument("--low", type=int, required=True)
    cli.add_argument("--high", type=int, required=True)
    cli.add_argument("--count", type=int, default=0,
                     help="Stop after N excursions and returning home (0 = continuous)")
    cli.add_argument("--hold", type=float, default=2.0)
    cli.add_argument("--control-timeout", type=float, default=60.0,
                     help="Seconds without a matching control report before reacquiring")
    cli.add_argument("--debug", action="store_true",
                     help="Include detailed events and rolling decoder/wire logs")
    args = cli.parse_args()
    config = tomllib.loads(Path(args.config).read_text())
    if not (100000000 <= args.low <= args.hz <= args.high <= 999999999
            and args.count >= 0 and 0 < args.hold <= 30
            and 1 <= args.control_timeout <= 600
            and 0.02 <= config["settle"] <= 10 and 0 <= config["discard"] <= 10):
        cli.error("Check frequency bounds, count, hold, timeout, settle and discard")

    directory = Path("logs") / stamp().replace(":", "-")
    directory.mkdir(parents=True)
    print(directory, flush=True)
    signal.signal(signal.SIGTERM, stop)
    with RollingText(directory / "follow.jsonl") as output:
        def emit(kind, **data):
            if not args.debug and kind in DEBUG_EVENTS:
                return
            line = json.dumps(dict(time=stamp(), event=kind, **data))
            output.write(line + "\n")
            if kind not in DEBUG_EVENTS:
                print(line, file=sys.stderr if kind == "error" else sys.stdout, flush=True)

        emit("start", hz=args.hz, count=args.count, debug=args.debug)
        try:
            completed = run(config, directory, args, emit)
        except KeyboardInterrupt:
            emit("stop", reason="interrupted")
            return 0
        except Exception as error:
            emit("error", type=type(error).__name__, message=str(error))
            if args.debug:
                traceback.print_exc()
            return 1
        emit("stop", reason="count reached", completed=completed)
        return 0


if __name__ == "__main__":
    sys.exit(main())
