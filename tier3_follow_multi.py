#!/usr/bin/env python3
"""Experimental receive-only multisite DMR Tier III / Capacity Max scanner.

Load an independent network JSON profile with --network. Uses a single continuously running DSD-FME decoder with audio.
No TG filter: follows any eligible voice or data grant on the monitored
configured network. All CLI frequencies, including bandplan step, are MHz.

Stop other radio controllers, park the TM8100 on a fixed channel, disable
scanning and prevent PTT. Ctrl-C exits CCR and verifies normal CCDI.
"""
from collections import Counter
from pathlib import Path
import argparse
import json
import math
import os
import queue
import re
import sys
import time
import tomllib

from decoder import stream
from radio import stamp
from fast_ccr import mhz_to_hz, mhz, receiver
from network_profile import Site, configure, resolve
from follower_display import Display, GrantLog, grant_outcome
from tier3_follow import ANSI, SYSTEM, DETAIL, BURST, LINK


GRANT_HEADER = re.compile(r"\((TV_GRANT|PV_GRANT(?:_DX)?|BTV_GRANT|TD_GRANT|PD_GRANT(?:_DX)?)\)\s*-\s*(Logical|Absolute)\b",re.I)
ABS_APCN = re.compile(r"\bRX APCN:\s*(\d+)\b",re.I)
ABS_FREQ = re.compile(r"\bFrequency:\s*(\d+\.\d{1,6})\s*MHz\b",re.I)
TRAFFIC_SYSTEM = re.compile(r"SLC_P_SYS_PARMS.*?Net ID:\s*(\d+);\s*Site ID:\s*([\d.]+);.*?SYS:\s*([\da-f]+)",re.I)
ERROR = re.compile(r"\b(?:CRC|FEC|RAS)\s*(?:ERR(?:OR)?|FAIL(?:ED|URE)?)\b", re.I)
VOICE = re.compile(r"^(?:VC[1-6]|VLC|VOICE|VOICE_HEADER|VOICE_LC)$",re.I)
DATA = re.compile(r"\b(?:DATA|PDU|MBC|RATE\s*[1374/]+|[13]/[24])\b",re.I)
TERMINATORS = {"TLC","TD_LC","TERMINATOR","TERMINATOR_LC"}


def audio_command(original, output):
    # Keep all input/decoder options but own the destination and slot selection.
    # Both slots remain enabled: this first version is an all-traffic scanner.
    result=[]
    skip=False
    for option in original:
        if skip:
            skip=False
        elif option in ("-o","-V"):
            skip=True
        elif option.startswith(("-o","-V")) and len(option)>2:
            continue
        else:
            result.append(option)
    if skip:
        raise ValueError("Incomplete -o or -V argument in decoder command")
    return result+["-o",output]


class ControlParser:
    """Per-tune state, so old site identity/grants cannot survive a retune."""
    def __init__(self,site):
        self.site=site
        self.last_identity=None
        self.pending=None
        self.locked=False

    def feed(self,t,line):
        if ERROR.search(line):
            self.pending=None
            return None
        identity=SYSTEM.search(line)
        if identity:
            code=int(identity[3],16)
            was_locked=self.locked
            self.locked=code==self.site.syscode
            self.last_identity=t if self.locked else None
            self.pending=None
            if self.locked and not was_locked:
                return "identity",dict(syscode=identity[3].upper(),network=int(identity[1]),site=identity[2])
            if not self.locked:
                return "wrong_site",dict(expected=f"{self.site.syscode:04X}",received=f"{code:04X}")
            return None
        if not self.locked or self.last_identity is None or t-self.last_identity>3:
            self.pending=None
            return None
        if "Sync:" in line:
            self.pending=None
        header=GRANT_HEADER.search(line)
        if header:
            self.pending={"kind":header[1].upper(),"mode":header[2].lower(),
                          "time":t,"call":None}
        if self.pending is None or t-self.pending["time"]>.5:
            self.pending=None
            return None
        detail=DETAIL.search(line)
        if detail:
            n,slot,target,source=map(int,detail.groups())
            if not target or not 1<=slot<=2:
                self.pending=None
                return None
            call=dict(lpcn=n,slot=slot,target=target,source=source,
                      grant_type=self.pending["kind"])
            if self.pending["mode"]=="logical" and 1<=n<4095:
                self.pending=None
                return "grant",call
            if self.pending["mode"]=="absolute" and n==4095:
                self.pending["call"]=call
            else:
                self.pending=None
                return None
        if self.pending and self.pending["mode"]=="absolute" and self.pending["call"]:
            apcn=ABS_APCN.search(line)
            if apcn:
                self.pending["call"]["apcn"]=int(apcn[1])
            freq=ABS_FREQ.search(line)
            if freq:
                call=self.pending["call"]
                self.pending=None
                try:
                    call["absolute_hz"]=mhz_to_hz(freq[1])
                except argparse.ArgumentTypeError:
                    return None
                return "grant",call
        return None


def next_line(lines,link,deadline,poll=None):
    """Short queue wait lets us detect CCR late errors and carrier loss."""
    if poll is not None:
        poll()
    link.check_late()
    remaining=deadline-time.monotonic()
    if remaining<=0:
        return None
    try:
        received,raw=lines.get(timeout=min(.025,remaining))
    except queue.Empty:
        return None
    if raw is None:
        raise RuntimeError("DSD-FME stopped. Inspect decoder.log")
    return received,ANSI.sub("",raw).strip()


def voice_grant(kind):
    return kind in {"TV_GRANT","PV_GRANT","PV_GRANT_DX","BTV_GRANT"}


def control_visit(lines,link,site,ready,args,shared,global_map,all_controls,blocked,emit,poll=None):
    if not link.port.cd:
        emit("control_result",site=site.label,control=mhz(site.hz),reason="no_carrier")
        return None
    cutoff=ready+args.discard
    end=cutoff+args.cc_dwell
    parser=ControlParser(site)
    wrong_seen=set()
    grants=0
    while time.monotonic()<end:
        item=next_line(lines,link,end,poll)
        if item is None:
            continue
        received,line=item
        if not cutoff<=received<end:
            continue
        parsed=parser.feed(received,line)
        if not parsed:
            continue
        kind,data=parsed
        if kind=="identity":
            emit("site",control=mhz(site.hz),**data)
        elif kind=="wrong_site":
            if data["received"] not in wrong_seen:
                wrong_seen.add(data["received"])
                emit("wrong_site",control=mhz(site.hz),**data)
        elif kind=="grant":
            grants+=1
            target_hz,method=resolve(data,site,args,shared,global_map)
            call=dict(data,hz=target_hz,map_method=method,control_hz=site.hz,
                      syscode=f"{site.syscode:04X}")
            reason=None
            if not args.follow_data and not voice_grant(call["grant_type"]):
                reason="data_disabled"
            elif target_hz is None:
                reason="unmapped"
            elif not args.low<=target_hz<=args.high:
                reason="outside_receive_range"
            elif target_hz in all_controls:
                reason="target_is_known_control"
            elif time.monotonic()-received>args.grant_age:
                reason="stale"
            elif blocked.get(grant_key(call),0)>time.monotonic():
                reason="cooldown"
            if reason:
                emit("skip_grant",reason=reason,**call)
                continue
            emit("grant",**call)
            return call

    emit("control_result",site=site.label,control=mhz(site.hz),
         reason="timeout" if parser.locked else "no_verified_identity",grants=grants)
    return None


def grant_key(call):
    return (call["control_hz"],call["hz"],call["slot"],call["target"],call["source"])


def traffic_visit(lines,link,site,call,ready,args,emit,poll=None):
    """Follow the granted RF carrier. Audio is already on, including other slot.

    Track slot activity separately from actual target+source match, so a
    plausible inferred frequency is not silently promoted to a verified map.
    """
    cutoff=ready+args.discard
    acquire_until=cutoff+args.acquire
    limit=ready+args.maximum
    last_activity=None
    down_since=None
    last_voice_slot=None
    matching=False
    wrong_targets=set()
    seen_site=None
    counts=Counter()
    carrier_at_tune=bool(link.port.cd)
    # A delayed DCD release from the control channel is not traffic evidence.
    had_carrier=False
    first_activity=None
    unexpected_controls=Counter()

    def finish(reason):
        return dict(reason=reason,site_match=seen_site==site.syscode,
                    target_match=matching,slot_active=last_activity is not None,
                    carrier_seen=had_carrier,carrier_at_tune=carrier_at_tune,
                    observed_syscode=f"{seen_site:04X}" if seen_site is not None else None,
                    burst_counts=dict(counts),
                    other_targets=sorted(wrong_targets),
                    acquire_ms=round((first_activity-ready)*1000,1) if first_activity else None,
                    seconds=round(time.monotonic()-ready,3))

    while True:
        now=time.monotonic()
        cd=bool(link.port.cd)
        if cd and now>=cutoff:
            had_carrier=True
        if now>=limit:
            return finish("maximum")
        if last_activity is None and now>=acquire_until:
            return finish("no_traffic_on_granted_slot")
        if last_activity is not None and now>=last_activity+args.hang:
            return finish("hang_timeout")

        if cd:
            down_since=None
        elif down_since is None:
            down_since=now
        if last_activity is not None and down_since is not None and now-down_since>=args.carrier_drop:
            return finish("carrier_lost")

        deadline=min(limit,acquire_until if last_activity is None else last_activity+args.hang)
        item=next_line(lines,link,deadline,poll)
        if item is None:
            continue
        received,line=item
        if not cutoff<=received<deadline:
            continue
        if ERROR.search(line):
            last_voice_slot=None
            continue
        if SYSTEM.search(line):
            # One late buffered report from the home CC can leak over a hop.
            # Require repeated serving-control reports before aborting.
            identity=SYSTEM.search(line)
            code=identity[3].upper()
            unexpected_controls[code]+=1
            emit("unexpected_control",frequency=mhz(call["hz"]),syscode=code,
                 observations=unexpected_controls[code])
            if unexpected_controls[code]>=2:
                return finish("unexpected_control")
            continue
        traffic_site=TRAFFIC_SYSTEM.search(line)
        if traffic_site:
            actual=int(traffic_site[3],16)
            if seen_site!=actual:
                seen_site=actual
                emit("traffic_site",frequency=mhz(call["hz"]),syscode=f"{actual:04X}",
                     expected=f"{site.syscode:04X}")
            if actual!=site.syscode:
                return finish("different_site")
        if "Sync:" in line:
            last_voice_slot=None
        burst=BURST.search(line)
        if burst:
            slot,colour,kind=int(burst[1]),burst[2],burst[3].upper()
            if slot!=call["slot"] or (site.colour is not None and colour.upper()!="XX" and int(colour)!=site.colour):
                continue
            counts[kind]+=1
            if kind in TERMINATORS:
                if last_activity is not None:
                    return finish("terminator")
                continue
            is_voice=bool(VOICE.fullmatch(kind))
            is_data=not voice_grant(call["grant_type"]) and bool(DATA.search(line.split("|")[-1]))
            if is_voice or is_data:
                last_activity=received
                if first_activity is None:
                    first_activity=received
                    emit("traffic_acquired",frequency=mhz(call["hz"]),slot=slot,
                         burst=kind,grant_type=call["grant_type"],
                         elapsed_ms=round((received-ready)*1000,1))
                if is_voice:
                    last_voice_slot=slot
        lc=LINK.search(line)
        if lc and last_voice_slot is not None:
            slot,target,source=map(int,lc.groups())
            expected_slot=last_voice_slot
            last_voice_slot=None
            if slot!=expected_slot:
                continue
            if "Terminator" in line or not target or not source:
                continue
            if target==call["target"] and (not call["source"] or source==call["source"]):
                last_activity=received
                if not matching:
                    matching=True
                    emit("matched_call",frequency=mhz(call["hz"]),slot=slot,target=target,source=source)
                # Only a valid LC for the granted slot and matching call can
                # attribute an encryption indication to this excursion.
                if re.search(r"\bEncrypted\b",line,re.I):
                    emit("encryption",frequency=mhz(call["hz"]),slot=slot,target=target,source=source)
                    if args.skip_encrypted:
                        return finish("encrypted")
            elif target!=call["target"]:
                if target not in wrong_targets:
                    wrong_targets.add(target)
                    emit("other_call",frequency=mhz(call["hz"]),slot=slot,target=target,
                         expected_target=call["target"])



def run(args,config,sites,shared,global_map,all_controls,folder,emit,display):
    command=audio_command(config["command"],"null" if args.mute else args.audio_output)
    blocked={}
    visits=excursions=completed_passes=0

    def scan(lines,link):
        nonlocal blocked,visits,excursions,completed_passes
        while (not args.count or excursions<args.count) and (not args.visits or visits<args.visits):
            for site in sites:
                display.poll()
                if (args.count and excursions>=args.count) or (args.visits and visits>=args.visits):
                    break
                visits+=1
                now=time.monotonic()
                blocked={k:expiry for k,expiry in blocked.items() if expiry>now}
                timing=link.fast_tune(site.hz,args.settle_ms/1000)
                ready=time.monotonic()
                emit("control_tune",site=site.label,frequency=mhz(site.hz),
                     syscode=f"{site.syscode:04X}",**timing)
                call=control_visit(lines,link,site,ready,args,shared,global_map,
                                   all_controls,blocked,emit,display.poll)
                if call is None:
                    continue
                excursions+=1
                attempt_fields=dict(call,attempt=excursions,site=site.label,frequency=mhz(call["hz"]))
                stage="tune"
                started=time.monotonic()
                try:
                    timing=link.fast_tune(call["hz"],args.settle_ms/1000)
                    ready=time.monotonic()
                    stage="traffic"
                    emit("traffic_tune",**attempt_fields,**timing)
                    result=traffic_visit(lines,link,site,call,ready,args,emit,display.poll)
                except (Exception,KeyboardInterrupt) as exc:
                    reason=("interrupted" if isinstance(exc,KeyboardInterrupt)
                            else "tune_error" if stage=="tune" else "receiver_error")
                    emit("traffic_result",**attempt_fields,reason=reason,outcome=reason,
                         carrier_seen=None,slot_active=None,target_match=None,site_match=None,
                         seconds=round(time.monotonic()-started,3),error=str(exc))
                    raise
                emit("traffic_result",**attempt_fields,**result,outcome=grant_outcome(result))
                blocked[grant_key(call)]=time.monotonic()+args.cooldown
                # Always rotate to the next control after an excursion.
            completed_passes+=1
            if visits and completed_passes%10==0:
                link.heartbeat()
        emit("summary",control_visits=visits,traffic_excursions=excursions,
             completed_passes=completed_passes)

    with stream(command,folder) as lines, receiver(args,config,folder) as link:
        display.run(lambda: scan(lines,link))


def self_test():
    from types import SimpleNamespace
    args=SimpleNamespace(infer=True,base=450000000,step=12500)
    site=Site(451000000,0x1001,1,1,{100:451250000})
    assert resolve({"lpcn":100},site,args,{}, {})==(451250000,"site_profile_map")
    assert resolve({"lpcn":101},site,args,{}, {101:451300000})==(451300000,"network_profile_map")
    assert resolve({"lpcn":102},site,args,{}, {})==(451275000,"inferred_bandplan")
    assert resolve({"lpcn":100},site,args,{100:451500000},{})==(451500000,"global_override")
    assert resolve({"lpcn":4095,"absolute_hz":451250000},site,args,{}, {})==(451250000,"absolute_broadcast")
    assert resolve({"lpcn":4095},site,args,{}, {})==(None,"invalid_lpcn")
    args.infer=False
    assert resolve({"lpcn":102},site,args,{}, {})==(None,"unmapped")
    assert audio_command(["dsd-fme","-i","pulse","-o","null","-V","1"],"pulse")==["dsd-fme","-i","pulse","-o","pulse"]
    assert voice_grant("BTV_GRANT") and not voice_grant("TD_GRANT")

    p=ControlParser(site)
    header="Talkgroup Voice Channel Grant (TV_GRANT) - Logical"
    detail="LPCN: 101; TS: 2; LPCN+TS: 202; Target: 00000421 - Source: 00001001"
    assert p.feed(1,header) is None and p.feed(1.1,detail) is None
    assert p.feed(1.2,"C_ALOHA_SYS_PARMS: Large; Net ID: 1; Site ID: 2; SYS: 1002; Capacity Max")[0]=="wrong_site"
    assert p.feed(1.3,header) is None
    assert p.feed(1.4,"C_ALOHA_SYS_PARMS: Large; Net ID: 1; Site ID: 1; SYS: 1001; Capacity Max")[0]=="identity"
    assert p.feed(1.5,header) is None
    kind,call=p.feed(1.6,detail)
    assert kind=="grant" and call==dict(lpcn=101,slot=2,target=421,source=1001,grant_type="TV_GRANT")
    assert p.feed(1.7,"Private Data Channel Grant: Single Item (PD_GRANT) - Logical") is None
    assert p.feed(1.8,detail)[1]["grant_type"]=="PD_GRANT"
    assert p.feed(1.9,"Private Voice Channel Grant (PV_GRANT) - Absolute") is None
    assert p.feed(2.0,detail.replace("101","4095")) is None
    assert p.feed(2.1,"RX APCN: 101; RX INT: 451; RX STEP: 2100;") is None
    assert p.feed(2.2,"Frequency: 451.262500 MHz")[1]["absolute_hz"]==451262500
    assert p.feed(2.3,header) is None
    assert p.feed(2.4,"CRC ERR "+detail) is None
    assert p.feed(2.5,detail) is None  # rejected context cannot leak
    assert p.feed(2.6,header) is None
    assert p.feed(2.7,"Sync: +DMR") is None
    assert p.feed(2.8,detail) is None

    # Simulate the real control -> mapped traffic -> granted slot -> terminator
    # path, not just independent regular-expression tests.
    test_args=SimpleNamespace(discard=0,cc_dwell=.3,grant_age=.4,follow_data=True,
          infer=True,base=450000000,step=12500,low=450000000,high=510000000,
          acquire=.25,maximum=1,hang=.15,carrier_drop=.1,skip_encrypted=False)
    class FakeLink:
        port=SimpleNamespace(cd=True)
        def check_late(self): pass
    link=FakeLink()
    site=Site(451000000,0x1001,1,1,{100:451250000})
    lines=queue.SimpleQueue()
    logged=[]
    def emit(kind,**data): logged.append((kind,data))
    def feed_lines(ready,raw):
        for i,line in enumerate(raw):
            lines.put((ready+i*.001,line))
    ready=time.monotonic()
    feed_lines(ready,[
        "C_ALOHA_SYS_PARMS: Large; Net ID: 1; Site ID: 1; SYS: 1001; Capacity Max",
        "Talkgroup Voice Channel Grant (TV_GRANT) - Logical",
        "LPCN: 0100; TS: 1; LPCN+TS: 0199; Target: 00000421 - Source: 00001001"])
    call=control_visit(lines,link,site,ready,test_args,{},{},{451000000,452000000},{},emit)
    assert call and call["hz"]==451250000 and call["map_method"]=="site_profile_map"
    ready=time.monotonic()
    feed_lines(ready,[
        "C_ALOHA_SYS_PARMS: Large; Net ID: 1; Site ID: 1; SYS: 1001; Capacity Max",
        "SLC_P_SYS_PARMS: Large; Net ID: 1; Site ID: 1; SYS: 1001;",
        "Sync: +DMR [slot1] slot2 | Color Code=01 | VC1",
        "SLOT 1 TGT=421 SRC=1001",
        "Sync: +DMR [slot1] slot2 | Color Code=01 | TLC"])
    result=traffic_visit(lines,link,site,call,ready,test_args,emit)
    assert result["site_match"] and result["target_match"] and result["slot_active"]
    assert result["reason"]=="terminator"
    print("Bandplan, identities, voice/data/absolute grants, stale/error filtering and simulated traffic tests passed.")


def main():
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config",default="config.toml")
    cli.add_argument("--port",help="serial device override")
    cli.add_argument("--baud",type=int)
    cli.add_argument("--network",type=Path,help="local network JSON profile (required)")
    cli.add_argument("--site",type=mhz_to_hz,action="append",metavar="CONTROL_MHZ",
                     help="repeat to select controls from the profile (default all)")
    cli.add_argument("--infer",action=argparse.BooleanOptionalAction,default=None,
                     help="override the profile's bandplan inference setting")
    cli.add_argument("--map",action="append",default=[],metavar="[CONTROL_MHZ:]LPCN=MHz",
                     help="temporary explicit map override, global or per site")
    cli.add_argument("--settle-ms",type=float,default=30)
    cli.add_argument("--timeout",type=float,default=1.5,help="CCR ACK timeout")
    cli.add_argument("--discard",type=float,help="ignore decoder output immediately after tune (default config or .15s)")
    cli.add_argument("--cc-dwell",type=float,default=1.2,help="maximum grant-listening window per control (seconds)")
    cli.add_argument("--grant-age",type=float,default=.4,help="reject buffered grants older than this (seconds)")
    cli.add_argument("--acquire",type=float,default=2.0,help="traffic acquisition timeout (seconds)")
    cli.add_argument("--hang",type=float,default=1.2,help="return after no activity on granted slot (seconds)")
    cli.add_argument("--carrier-drop",type=float,default=.35,help="return after continuous DCD low during acquired traffic")
    cli.add_argument("--maximum",type=float,default=30,help="maximum traffic excursion (seconds)")
    cli.add_argument("--cooldown",type=float,default=2,help="suppress recently followed identical grants (seconds)")
    cli.add_argument("--count",type=int,default=0,help="traffic excursions (0 forever)")
    cli.add_argument("--visits",type=int,default=0,help="control-channel visits (0 forever)")
    cli.add_argument("--follow-data",action=argparse.BooleanOptionalAction,default=True)
    cli.add_argument("--skip-encrypted",action="store_true")
    cli.add_argument("--mute",action="store_true",help="disable audio output")
    cli.add_argument("--audio-output",default="pulse",help="DSD-FME output device, default pulse")
    cli.add_argument("--tui",action=argparse.BooleanOptionalAction,default=None,
                     help="curses display (default interactive terminal); --no-tui for line output")
    cli.add_argument("--wire-log",action="store_true")
    cli.add_argument("--output",type=Path,help="new log directory")
    cli.add_argument("--preview",action="store_true",help="show selected controls, no hardware or decoder")
    cli.add_argument("--self-test",action="store_true")
    args=cli.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.network is None:
        cli.error("--network is required unless using --self-test")
    try:
        network,sites,shared,all_controls=configure(args)
        file=Path(args.config)
        config=tomllib.loads(file.read_text()) if file.exists() else {}
        args.discard=float(config.get("discard",.15)) if args.discard is None else args.discard
        timing=(args.settle_ms,args.timeout,args.discard,args.cc_dwell,args.grant_age,args.acquire,
                args.hang,args.carrier_drop,args.maximum,args.cooldown)
        if not all(math.isfinite(n) for n in timing) or not (
                10<=args.settle_ms<=1000 and .1<=args.timeout<=30 and 0<=args.discard<=10
                and .1<=args.cc_dwell<=30 and .01<=args.grant_age<=3
                and .1<=args.acquire<=30 and .1<=args.hang<=30 and .05<=args.carrier_drop<=10
                and args.acquire+args.discard<=args.maximum<=3600 and 0<=args.cooldown<=3600
                and args.count>=0 and args.visits>=0
                and 100000000<=args.low<=args.high<=999999999):
            raise ValueError("Invalid timing, frequency bounds or count")
        print(f"Network: {network.name}")
        print(f"Receive range: {mhz(args.low)}–{mhz(args.high)} MHz")
        if args.segments:
            print(f"Bandplan segments (inference {'enabled' if args.infer else 'disabled'}):")
            for segment in args.segments:
                print(f"  {segment.name}: LPCN {segment.first}–{segment.last} | "
                      f"{mhz(segment.base)} + LPCN * {mhz(segment.step)} MHz")
        elif args.base is not None:
            print(f"Bandplan: {mhz(args.base)} + LPCN * {mhz(args.step)} MHz"
                  f" (inference {'enabled' if args.infer else 'disabled'})")
        else:
            print("Explicit maps and absolute grants only; no inferred bandplan")
        for site in sites:
            print(f"  {mhz(site.hz)} MHz | SYS {site.syscode:04X} | site {site.label}"
                  f" | colour {site.colour} | {len(site.configured)} site mappings")
        if args.preview:
            return 0
        if not args.port and "device" not in config:
            raise ValueError("Set --port or config.toml device")
        if ("command" not in config or not isinstance(config["command"],list)
                or not config["command"] or not all(isinstance(x,str) for x in config["command"])):
            raise ValueError("Set existing DSD-FME command in config.toml")
        terminal=sys.stdin.isatty() and sys.stdout.isatty() and os.environ.get("TERM","") not in {"","dumb"}
        if args.tui is True and not terminal:
            raise ValueError("--tui requires an interactive terminal with TERM set")
        interactive=terminal if args.tui is None else args.tui
        folder=args.output or Path("logs")/stamp().replace(":","-")
        folder.mkdir(parents=True,exist_ok=False)
        print(f"Logs: {folder}; audio {'muted' if args.mute else args.audio_output} (both slots)",flush=True)
        print("Receive only: stop controller, disable radio scanning and prevent TX.",flush=True)
        display=Display(network.name,folder,interactive,args.mute)
        with (folder/"tier3_multi.jsonl").open("x",buffering=1) as log, \
                (folder/"grant_outcomes.csv").open("x",newline="") as csv_file:
            grants=GrantLog(csv_file)
            def emit(kind,**data):
                timestamp=stamp()
                print(json.dumps(dict(time=timestamp,event=kind,**data)),file=log,flush=True)
                if kind=="traffic_result":
                    grants.record(timestamp,data)
                display.event(kind,data)
            emit("run",network=network.name,profile=str(args.network),
                 base_mhz=mhz(args.base) if args.base is not None else None,
                 step_mhz=mhz(args.step) if args.step is not None else None,
                 bandplan_segments=[segment.as_dict() for segment in args.segments],
                 sites=[{"frequency_mhz":mhz(s.hz),"syscode":f"{s.syscode:04X}"} for s in sites],
                 discard_s=args.discard,cc_dwell_s=args.cc_dwell, inferred=args.infer)
            run(args,config,sites,shared,network.channels,all_controls,folder,emit,display)
    except KeyboardInterrupt:
        print("\nStopped.",flush=True)
        return 130
    except (OSError,RuntimeError,ValueError,KeyError,TypeError,ImportError,argparse.ArgumentTypeError) as exc:
        print(f"ERROR: {exc}",file=sys.stderr,flush=True)
        return 1
    return 0


if __name__=="__main__":
    sys.exit(main())
