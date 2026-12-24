"""Receive-only DMR Tier III follower. Place beside radio.py and decoder.py."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import queue
import re
import time
import tomllib

from decoder import stream
from radio import receiver, stamp, tune

ANSI = re.compile(r"\x1b\[[0-9;]*m")
SYSTEM = re.compile(r"(?:C_ALOHA_SYS_PARMS|SLC_C_SYS_PARMS).*?Net ID:\s*(\d+);\s*Site ID:\s*([\d.]+);.*?SYS:\s*([\da-f]+)", re.I)
DETAIL = re.compile(r"LPCN:\s*(\d+);\s*TS:\s*([12]);.*?Target:\s*(\d+)\s*-\s*Source:\s*(\d+)", re.I)
LINK = re.compile(r"\bSLOT\s*([12])\b.*?TGT\s*=\s*(\d+)\s+SRC\s*=\s*(\d+)", re.I)
BURST = re.compile(r"Sync:\s*[+-]?DMR.*?\[slot\s*([12])\].*?Color Code=\s*(\d+|XX)\s*\|\s*(\w+)", re.I)


def read(lines, deadline):
    try:
        t, raw = lines.get(timeout=max(0, deadline-time.monotonic()))
    except queue.Empty:
        return deadline, ""
    if raw is None:
        raise RuntimeError("DSD-FME stopped. Inspect decoder.log in the session directory.")
    return t, ANSI.sub("", raw).strip()


def grant(lines, start, args, emit, blocked):
    last_site = None
    pending = None
    while time.monotonic() < (last_site or start) + 30:
        t, line = read(lines, (last_site or start) + 30)
        if t < start or not line:
            continue
        identity = SYSTEM.search(line)
        if identity:
            # Display numbering may change after decoder brand detection.
            if int(identity[3], 16) != args.syscode:
                raise RuntimeError(f"Unexpected serving site: {line}")
            if last_site is None:
                emit("home", sys=identity[3], hz=args.hz)
            last_site = t
            pending = None
            continue
        if last_site is None or t-last_site > 3:
            continue
        if "Sync:" in line:
            pending = None
        if "TV_GRANT" in line and "Logical" in line:
            pending = t
        if pending is None or t-pending > .5:
            continue
        match = DETAIL.search(line)
        if not match:
            continue
        pending = None
        ch, slot, tg, src = map(int,match.groups())
        if not tg or (args.tg and tg not in args.tg) or time.monotonic()-t > .4:
            continue
        hz = args.mapping.get(ch)
        if hz is None or hz == args.hz:
            emit("skip", lpcn=ch, tg=tg)
            continue
        key = (hz, slot, tg, src)
        if t < blocked.get(key, 0):
            continue
        return dict(hz=hz, lpcn=ch, slot=slot, tg=tg, source=src)
    raise RuntimeError("No serving-site report for 30 seconds. Check control signal and decoder.log.")


def traffic(lines, start, call, args, emit):
    deadline = start + args.acquire
    limit = start + args.maximum
    confirmed = False
    last_slot = None
    contrary = None
    source_seen = None
    encryption = None
    while time.monotonic() < min(deadline, limit):
        t, line = read(lines, min(deadline,limit))
        if t < start or not line:
            continue
        if t >= min(deadline,limit):
            break
        if "Sync:" in line:
            last_slot = None
        burst = BURST.search(line)
        if burst:
            slot, colour, kind = int(burst[1]), burst[2], burst[3].upper()
            if slot != call["slot"] or (args.colour is not None and colour != "XX" and int(colour) != args.colour):
                continue
            if kind in ("TLC","TD_LC","TERMINATOR"):
                return "terminator" if confirmed else "ended_before_match"
            if kind in ("VLC","VOICE") or re.fullmatch(r"VC[1-6]",kind):
                last_slot = slot
                if confirmed:
                    deadline = t + args.hang

        # Only use explicit privacy indicators on the followed voice slot.
        pi = re.search(r"Slot\s+([12])\s+(?:DMR PI H-|DMR LE SB).*?ALG ID:\s*(\w+)", line, re.I)
        if pi and confirmed and int(pi[1]) == call["slot"] and "ERR" not in line.upper():
            algo = re.search(r"\b(AES-?(?:128|256)|ARC4|RC4|DES)\b",line,re.I)
            if algo:
                label = algo[1].upper().replace("-","")
                if encryption != label:
                    encryption = label
                    emit("encryption",tg=call["tg"],slot=call["slot"],encrypted=True,algorithm=label)
                if args.skip_encrypted:
                    return "encrypted"

        lc = LINK.search(line)
        if not lc or int(lc[1]) != last_slot:
            continue
        last_slot = None  # at most one identity per burst
        slot,tg,source = map(int,lc.groups())
        if not source or not tg or "ERR" in line.upper() or "Terminator" in line:
            contrary = None
            emit("ignored_identity",slot=slot,tg=tg,source=source)
            continue
        if tg != call["tg"]:
            if contrary == tg:
                return "different_call"
            contrary = tg
            emit("possible_change",slot=slot,tg=tg,source=source)
            continue
        contrary = None
        if not confirmed:
            if call["source"] and source != call["source"]:
                continue
            emit("matched",slot=slot,tg=tg,source=source)
            confirmed = True
        elif source != source_seen:
            emit("source_change",slot=slot,tg=tg,source=source,previous=source_seen)
        source_seen = source
        deadline = t + args.hang
        if re.search(r"\bEncrypted\b",line,re.I):
            if encryption is None:
                encryption = "unknown"
                emit("encryption",slot=slot,tg=tg,encrypted=True,algorithm=None)
            if args.skip_encrypted:
                return "encrypted"
    if not confirmed:
        return "no_match"
    return "maximum" if limit <= deadline else "voice_timeout"


def command(original, slot=None):
    # Own the audio destination and slot selection for this process.
    result = []
    skip = False
    for arg in original:
        if skip:
            skip = False
        elif arg in ("-o","-V"):
            skip = True
        elif arg.startswith(("-o","-V")):
            continue
        else:
            result.append(arg)
    result += ["-o", "pulse" if slot else "null"]
    if slot:
        result += ["-V",str(slot)]
    return result


def run(args, config, folder, emit):
    def move(hz):
        result = tune(link,hz,probe=False)
        emit("tune", **result)
        if not result["accepted"]:
            raise RuntimeError("Radio rejected tune")
        return time.monotonic()+config["discard"]

    def decoder(name,slot=None):
        if shared is not None:
            return nullcontext(shared)
        path = folder / name
        path.mkdir()
        return stream(command(config["command"],slot),path)

    persistent = nullcontext(None) if args.audio else stream(command(config["command"]),folder)
    with receiver(config,folder) as link, persistent as shared:
        blocked = {}
        count = 0
        while True:
            start = move(args.hz)
            if args.count and count >= args.count:
                return
            with decoder(f"{count:05d}-control") as lines:
                call = grant(lines,start,args,emit,blocked)
            count += 1
            emit("follow", attempt=count, **call)
            start = move(call["hz"])
            with decoder(f"{count:05d}-traffic",call["slot"]) as lines:
                reason = traffic(lines,start,call,args,emit)
            now = time.monotonic()
            blocked = {k:v for k,v in blocked.items() if v > now}
            if reason in ("encrypted","terminator","ended_before_match","different_call","voice_timeout"):
                seconds = args.encrypted_cooldown if reason == "encrypted" else args.cooldown
                key = (call["hz"],call["slot"],call["tg"],call["source"])
                blocked[key] = now + seconds
            emit("return", reason=reason)


def configure_site(args, config):
    if not 100000000 <= args.hz <= 999999999:
        raise ValueError("Expected control frequency in integer Hz")
    profile = config["tier3"][str(args.hz)]
    args.syscode = profile["syscode"]
    args.colour = profile.get("colour")
    if type(args.syscode) is not int or not 0 <= args.syscode <= 0x3fff:
        raise ValueError("Expected 14-bit integer syscode")
    if args.colour is not None and (type(args.colour) is not int or not 0 <= args.colour <= 15):
        raise ValueError("Expected colour from 0 to 15")
    channels = dict(profile.get("channels", {}))
    for override in args.map:
        key, value = override.split("=")
        channels[str(int(key))] = int(value)
    args.mapping = {}
    for key, hz in channels.items():
        channel = int(key)
        if not 1 <= channel < 4095 or type(hz) is not int or not 100000000 <= hz <= 999999999:
            raise ValueError("Invalid LPCN or traffic frequency")
        args.mapping[channel] = hz
    if not args.mapping:
        raise ValueError("Supply channels or --map LPCN=HZ")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--hz",type=int,required=True)
    cli.add_argument("--config",default="config.toml")
    cli.add_argument("--tg",type=int,action="append",help="repeat for multiple talkgroups")
    cli.add_argument("--audio",action="store_true",help="PulseAudio on granted slot during traffic probe")
    cli.add_argument("--map",action="append",default=[],metavar="LPCN=HZ")
    cli.add_argument("--count",type=int,default=0,help="attempts, 0 until Ctrl+C")
    cli.add_argument("--acquire",type=float,default=2.0)
    cli.add_argument("--hang",type=float,default=1.2)
    cli.add_argument("--maximum",type=float,default=120)
    cli.add_argument("--skip-encrypted",action="store_true",help="Leave on matching encrypted voice signalling")
    cli.add_argument("--cooldown",type=float,default=6,help="Seconds to ignore identical ended grants")
    cli.add_argument("--encrypted-cooldown",type=float,default=20,help="Seconds to ignore identical skipped grants")
    cli.add_argument("--preview", action="store_true", help="Validate site without tuning")
    args = cli.parse_args()
    if not (0 <= args.cooldown <= 3600 and 0 <= args.encrypted_cooldown <= 3600):
        cli.error("Cooldowns must be between 0 and 3600 seconds")
    config = tomllib.loads(Path(args.config).read_text())
    try:
        configure_site(args, config)
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        cli.error(f"Check [tier3.{args.hz}] and --map: {error}")
    if args.preview:
        print(f"SYS {args.syscode:04X}, {len(args.mapping)} mapped channels")
        return
    if not (0 < args.hang <= 30 and 0 < args.acquire <= args.maximum <= 3600
            and args.count >= 0 and .02 <= config["settle"] <= 10 and 0 <= config["discard"] <= 10):
        cli.error("Check timing and count options")
    folder = Path("logs") / stamp().replace(":","-")
    folder.mkdir(parents=True)
    print("Logging to",folder,flush=True)
    with (folder/"tier3.jsonl").open("w",buffering=1) as log:
        def emit(kind,**fields):
            row = json.dumps(dict(time=stamp(),event=kind,**fields))
            print(row,file=log)
            print(row,flush=True)
        run(args,config,folder,emit)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped")
