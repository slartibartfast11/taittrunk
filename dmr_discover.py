"""Single-receiver Connect Plus survey. Run beside taittrunk monitor.py."""
import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack
import csv
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import queue
import re
import time
import tomllib

from decoder import stream
from radio import receiver, stamp, tune

ANSI = re.compile(r"\x1b\[[0-9;]*m")
SITE = re.compile(r"SLCO Connect Plus Control Channel.*?Net ID:\s*(\d+)\s+Site ID:\s*(\d+)", re.I)
GRANT = re.compile(r"Connect Plus (?:Group|Private) Voice Channel Grant;\s*Target:\s*(\d+);\s*Source:\s*(\d+);\s*LCN:\s*(\d+);\s*TS:\s*([12])\b", re.I)
VOICE = re.compile(r"\bSLOT\s*([12])\b[^\n]*?\bTGT\s*=\s*(\d+)\s+SRC\s*=\s*(\d+)", re.I)


def mhz(value):
    try:
        number = Decimal(value) * 1000000
        if number.is_finite() and 100000000 <= number <= 999999999 and number == int(number):
            return int(number)
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("Expected MHz")


def read_window(lines, start, duration):
    end = start + duration
    while time.monotonic() < end:
        try:
            received, line = lines.get(timeout=max(0, end - time.monotonic()))
        except queue.Empty:
            return
        if line is None:
            raise RuntimeError("Decoder exited. Check decoder.log")
        if start <= received < end:
            yield received, ANSI.sub("", line).strip()


def parse(line):
    if re.search(r'CRC ERR|FEC ERR|RAS ERR|XPT|Pseudo Call', line, re.I):
        return None
    match = SITE.search(line)
    if match:
        return "site", tuple(map(int, match.groups()))
    match = GRANT.search(line)
    if match:
        target, source, lcn, slot = map(int, match.groups())
        if target and source and 1 <= lcn <= 15:
            return "grant", (slot, target, source, lcn)
    match = VOICE.search(line)
    if match and "Channel Grant" not in line:
        slot, target, source = map(int, match.groups())
        if target and source:
            return "voice", (slot, target, source)


class Survey:
    def __init__(self, args, folder, log):
        self.args = args
        self.folder = folder
        self.log = log
        self.probes = Counter()
        self.pairs = defaultdict(set)
        self.recent = {}
        self.home = args.control

    def emit(self, kind, hz, **fields):
        print(json.dumps(dict(time=stamp(), event=kind, hz=hz, **fields)), file=self.log)

    def summary(self):
        temp = self.folder / "map.tmp"
        with temp.open("w", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["network","site","lcn","MHz","distinct_target_source_pairs","status"])
            for lcn in sorted(self.probes):
                hits = [hz for key,hz in self.pairs if key == lcn]
                if not hits:
                    writer.writerow([*self.args.site,lcn,"",0,"unknown"])
                for hz in sorted(hits):
                    n = len(self.pairs[lcn,hz])
                    conflict = len(hits)>1 or any(h == hz and k != lcn for k,h in self.pairs)
                    status = "conflict" if conflict else ("corroborated" if n>=2 else "tentative")
                    writer.writerow([*self.args.site,lcn,f"{hz/1e6:.6f}",n,status])
        temp.replace(self.folder / "map.csv")

    def voice(self, t, hz, key):
        self.emit("voice", hz, slot_target_source=key)
        matches = [lcn for (call,lcn),when in self.recent.items()
                   if call == key and 0 <= t-when <= self.args.age]
        if len(matches) != 1:
            return
        lcn = matches[0]
        if hz == self.home and key[0] == 1:
            return
        pairs = self.pairs[lcn,hz]
        pair = key[1:]
        if pair in pairs:
            return
        pairs.add(pair)
        self.emit("match", hz, lcn=lcn, slot_target_source=key,
                  age_ms=round(1000*(t-self.recent[key,lcn])))
        print(f"LCN {lcn:2}  {hz/1e6:.6f} MHz  TS{key[0]}  distinct pairs {len(pairs)}",flush=True)
        self.summary()

    def move(self, hz):
        result = tune(self.link, hz, probe=False)
        self.emit("tune", hz, result=result)
        if not result["accepted"]:
            raise RuntimeError(f"Tune failed at {hz}: {result}")
        return time.monotonic() + self.config["discard"]

    def cycle(self):
        start = self.move(self.home)
        self.recent.clear()
        locked = False
        for t,line in read_window(self.lines,start,60):
            item = parse(line)
            if not item:
                continue
            kind, data = item
            if kind == "site":
                if data != self.args.site:
                    raise RuntimeError(f"Expected {self.args.site}, received {data}")
                locked = True
            elif locked and kind == "grant":
                lcn = data[3]
                self.probes[lcn] += 1
                self.recent[data[:3],lcn] = t
                self.emit("grant",self.home,slot_target_source_lcn=data)
                if self.probes[lcn] == 1:
                    self.summary()
                if t-start >= self.args.listen and time.monotonic()-t < .25:
                    break
            elif locked and kind == "voice":
                self.voice(t,self.home,data)
        else:
            if not locked:
                raise RuntimeError("No Connect Plus control identity in 60s. Check frequency and decoder.log")
            print("No eligible voice grant. Waiting…",flush=True)
            return False
        now = time.monotonic()
        active = {k for (_,k),when in self.recent.items() if now-when < 1.5}
        def score(hz):
            return (sum(self.visits[k,hz] for k in active),self.visits[0,hz])
        hz = min(self.args.candidates,key=score)
        for k in active | {0}:
            self.visits[k,hz] += 1
        print(f"Checking {hz/1e6:.6f} MHz against LCNs {sorted(active)}",flush=True)
        start = self.move(hz)
        for t,line in read_window(self.lines,start,self.args.hold):
            item = parse(line)
            if item and item[0] == "voice":
                self.voice(t,hz,item[1])
        return True

    def run(self,config,lines,link):
        self.config,self.lines,self.link = config,lines,link
        self.visits = Counter()
        completed = 0
        while not self.args.count or completed < self.args.count:
            completed += int(self.cycle())
        self.move(self.home)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("control",type=mhz,help="verified Connect Plus control MHz")
    cli.add_argument("candidates",type=mhz,nargs="*",help="traffic candidates in MHz")
    cli.add_argument("--survey",type=Path,help="add DMR hits from bandscan summary.csv")
    cli.add_argument("--site",nargs=2,type=int,required=True,metavar=("NET","SITE"))
    cli.add_argument("--listen",type=float,default=3,help="minimum control dwell in seconds")
    cli.add_argument("--hold",type=float,default=2,help="traffic dwell in seconds")
    cli.add_argument("--age",type=float,default=4,help="maximum age of matching grant in seconds")
    cli.add_argument("--count",type=int,default=0,help="number of probes, zero until Ctrl+C")
    cli.add_argument("--config",default="config.toml")
    cli.add_argument("--preview",action="store_true")
    args = cli.parse_args()
    args.site = tuple(args.site)
    if args.survey:
        with args.survey.open(newline="") as source:
            for row in csv.DictReader(source):
                if "DMR" in row["label"].upper():
                    args.candidates.append(mhz(row["MHz"]))
    args.candidates = sorted(set(args.candidates)-{args.control})
    if not args.candidates or args.count<0 or not (0<args.hold<=30 and 0<args.listen<60 and 0<args.age<=30):
        cli.error("Supply at least one other frequency and valid timing/count options")
    print("Control MHz",args.control/1e6,"site",args.site,"candidates",[x/1e6 for x in args.candidates])
    if args.preview:
        return
    config = tomllib.loads(Path(args.config).read_text())
    if not (0.02<=config["settle"]<=10 and 0<=config["discard"]<=10):
        cli.error("Check settle and discard in config")
    folder = Path("logs") / stamp().replace(":","-")
    folder.mkdir(parents=True)
    print("Output",folder,flush=True)
    with ExitStack() as stack:
        log = stack.enter_context((folder/"discover.jsonl").open("w",buffering=1))
        survey = Survey(args,folder,log)
        survey.summary()
        lines = stack.enter_context(stream(config["command"],folder))
        link = stack.enter_context(receiver(config,folder))
        survey.run(config,lines,link)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped. Current map saved.")
