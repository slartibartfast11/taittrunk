"""Continuous receive-only, conventional DMR voice scanner."""
import argparse
import json
import math
from pathlib import Path
import queue
import re
import signal
import sys
import time
import tomllib

from bandscan import frequency
from decoder import stream
from logfiles import RollingText
from radio import receiver, stamp, tune


ANSI = re.compile(r"\x1b\[[0-9;]*m")
DMR_SYNC = re.compile(r"\bSync:\s*[+-]?DMR\b", re.I)
# VLC is a voice link-control header, not a voice payload. CSBK, idle,
# GPS/data and VOICE CACH are deliberately not triggers.
VOICE = re.compile(r"^[^|]*\|\s*(?:Color Code=\s*(?:\d+|XX)\s*\|\s*)?"
                   r"(VC[1-6]|VOICE(?!\s+CACH\b))\b", re.I)
SLOT = re.compile(r"\[\s*slot\s*([12])\s*\]", re.I)
COLOUR = re.compile(r"\bColor Code=\s*(\d+)", re.I)


def voice_burst(raw):
    line = ANSI.sub("", raw)
    if not DMR_SYNC.search(line):
        return None
    match = VOICE.search(line)
    if not match:
        return None
    slot = SLOT.search(line)
    colour = COLOUR.search(line)
    return dict(burst=match[1].upper(),
                slot=int(slot[1]) if slot else None,
                colour=int(colour[1]) if colour else None)


def decoder_command(original, mute=False):
    """Keep input and gain, own protocol selection, audio and tuning mode."""
    if not isinstance(original, list) or not original:
        raise ValueError("command must be a nonempty array")
    result = [original[0]]
    output = "pulse"
    index = 1
    # Ignore settings incompatible with an externally tuned scanner, plus
    # recording options: this tool writes metadata and diagnostic text only.
    value_options = ("-f", "-o", "-V", "-6", "-7", "-w", "-c", "-d", "-Q", "-J", "-L")
    flag_options = ("-N", "-T", "-Y", "-P", "-Z", "-8", "-q")
    while index < len(original):
        arg = original[index]
        index += 1
        if arg in flag_options:
            continue
        prefix = next((option for option in value_options if arg.startswith(option)), None)
        if prefix:
            value = arg[len(prefix):]
            if not value:
                if index >= len(original):
                    raise ValueError(f"Missing value for {arg}")
                value = original[index]
                index += 1
            if prefix == "-o" and value != "null":
                output = value
            continue
        result.append(arg)

    # Both slots, with DSD-FME's normal encrypted-voice muting.
    return result + ["-fs", "-V", "3", "-o", "null" if mute else output]


def configured_frequencies(config, supplied):
    values = supplied or config.get("scan", {}).get("frequencies") or config.get("frequencies", [])
    if not isinstance(values, list) or not values:
        raise ValueError("Supply frequencies in MHz or [scan].frequencies in integer Hz")
    if any(type(hz) is not int or not 100000000 <= hz <= 999999999 for hz in values):
        raise ValueError("Configured frequencies must be nine-digit integer Hz")
    return list(dict.fromkeys(values))


def probe(lines, start, dwell):
    """Return the first fresh voice burst or None when the dwell ends."""
    deadline = start + dwell
    dmr_syncs = 0
    while time.monotonic() < deadline:
        try:
            received, line = lines.get(timeout=max(0, deadline-time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            reason = getattr(lines, "decoder_error", None) or "Decoder exited"
            raise RuntimeError(f"{reason}. Check decoder.log")
        if received < start:
            continue
        if received >= deadline:
            break
        if DMR_SYNC.search(ANSI.sub("", line)):
            dmr_syncs += 1
            burst = voice_burst(line)
            if burst:
                return burst, dmr_syncs
    return None, dmr_syncs


def hold(lines, seconds):
    # Stay until seconds have elapsed without a voice payload on either
    # slot. Data, idle and link-control headers never extend the deadline.
    deadline = time.monotonic() + seconds
    count = 0
    while True:
        try:
            received, line = lines.get(timeout=max(0, deadline-time.monotonic()))
        except queue.Empty:
            break
        if line is None:
            reason = getattr(lines, "decoder_error", None) or "Decoder exited"
            raise RuntimeError(f"{reason}. Check decoder.log")
        if received >= deadline:
            break
        if voice_burst(line):
            count += 1
            deadline = max(deadline, received + seconds)
    return count


def run(config, directory, args, channels, command, emit):
    trace_mode = "rolling" if args.debug else "tail"
    visits = 0
    hits = 0
    passes = 0
    next_status = time.monotonic() + 300
    with stream(command, directory, trace_mode=trace_mode,
                max_pending=4096) as lines, receiver(
                    config, directory, trace_mode=trace_mode) as link:
        while not args.passes or passes < args.passes:
            for hz in channels:
                result = tune(link, hz, probe=False)
                if not result["accepted"]:
                    raise RuntimeError(f"Radio rejected tune: {result}. Check wire.log")
                visits += 1
                start = time.monotonic() + config["discard"]
                burst, syncs = probe(lines, start, args.dwell)
                if burst:
                    hits += 1
                    emit("voice", hz=hz, hang_seconds=args.hold, **burst)
                    voice_count = hold(lines, args.hold)
                    emit("resume", hz=hz, additional_voice_bursts=voice_count)
                else:
                    emit("skip", hz=hz, dmr_syncs=syncs)
                now = time.monotonic()
                if now >= next_status:
                    emit("status", visits=visits, hits=hits, passes=passes,
                         dropped_lines=lines.dropped)
                    next_status = now + 300
            passes += 1
    return dict(passes=passes, visits=visits, hits=hits)


def stop(signum, frame):
    raise KeyboardInterrupt


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("frequencies", type=frequency, nargs="*", metavar="MHz",
                     help="Optional frequency list in MHz, overriding config")
    cli.add_argument("--config", default="config.toml")
    cli.add_argument("--dwell", type=float, default=0.6,
                     help="Seconds to look for voice after tune/discard (default 0.6)")
    cli.add_argument("--hold", "--hang", dest="hold", type=float, default=4,
                     help="Seconds without voice before resuming (default 4)")
    cli.add_argument("--passes", type=int, default=0,
                     help="Number of complete passes (0 = continuous)")
    cli.add_argument("--mute", action="store_true", help="Disable audio output")
    cli.add_argument("--debug", action="store_true", help="Log quiet/data visits and live raw traces")
    cli.add_argument("--preview", action="store_true", help="Validate frequency list without tuning")
    args = cli.parse_args()

    config = tomllib.loads(Path(args.config).read_text())
    try:
        channels = configured_frequencies(config, args.frequencies)
        command = decoder_command(config["command"], args.mute)
        if not (math.isfinite(args.dwell) and 0 < args.dwell <= 30
                and math.isfinite(args.hold) and 0 < args.hold <= 300
                and args.passes >= 0 and .02 <= config["settle"] <= 10
                and 0 <= config["discard"] <= 10):
            raise ValueError("Check dwell, hold, pass count, settle and discard")
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        cli.error(str(error))

    if args.preview:
        for hz in channels:
            print(f"{hz / 1000000:.6f} MHz")
        print(f"{len(channels)} channels; dwell {args.dwell:g}s; hang {args.hold:g}s")
        return 0

    directory = Path("logs") / stamp().replace(":", "-")
    directory.mkdir(parents=True)
    print("Logging to", directory, flush=True)
    signal.signal(signal.SIGTERM, stop)
    with RollingText(directory / "scan.jsonl") as output:
        def emit(kind, **fields):
            if kind in ("skip", "resume") and not args.debug:
                return
            row = json.dumps(dict(time=stamp(), event=kind, **fields))
            output.write(row + "\n")
            if kind not in ("skip", "resume"):
                print(row, file=sys.stderr if kind == "error" else sys.stdout, flush=True)

        emit("start", channels=len(channels), dwell=args.dwell, hold=args.hold, muted=args.mute)
        try:
            totals = run(config, directory, args, channels, command, emit)
        except KeyboardInterrupt:
            emit("stop", reason="interrupted")
            return 0
        except Exception as error:
            emit("error", type=type(error).__name__, message=str(error))
            return 1
        emit("stop", reason="passes complete", **totals)
        return 0


if __name__ == "__main__":
    sys.exit(main())
