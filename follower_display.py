"""Dependency-free terminal status display and per-grant evidence log."""
from collections import Counter, deque
import csv
import curses
import time

from fast_ccr import mhz


def grant_outcome(result):
    """Carrier alone is not evidence of a correct LPCN-to-frequency mapping."""
    if result["reason"] in {"tune_error", "interrupted", "receiver_error"}:
        return result["reason"]
    if result["reason"] in {"different_site", "unexpected_control"}:
        return "wrong_site"
    if not result["carrier_seen"]:
        return "no_carrier"
    if result["slot_active"] and result["target_match"]:
        return "confirmed"
    if result["other_targets"]:
        return "other_call"
    if result["slot_active"]:
        return "slot_activity"
    return "carrier_only"


class GrantLog:
    """One row per attempted grant; do not rewrite the network profile."""
    fields = (
        "time", "attempt", "site", "syscode", "control_mhz", "lpcn",
        "traffic_mhz", "slot", "grant_type", "target", "source",
        "map_method", "outcome", "reason", "carrier_at_tune",
        "carrier_seen", "slot_active", "target_match", "site_match",
        "observed_syscode", "acquire_ms", "seconds",
    )

    def __init__(self, file):
        self.file = file
        self.writer = csv.DictWriter(file, fieldnames=self.fields)
        self.writer.writeheader()
        file.flush()

    def record(self, timestamp, event):
        row = {k: event.get(k) for k in self.fields}
        row.update(time=timestamp, control_mhz=mhz(event["control_hz"]),
                   traffic_mhz=mhz(event["hz"]))
        self.writer.writerow(row)
        self.file.flush()


class Display:
    """Consume the same events as the file logs; never control the radio."""
    def __init__(self, name, folder, interactive, muted=False):
        self.name = name
        self.folder = folder
        self.interactive = interactive
        self.muted = muted
        self.screen = None
        self.last_draw = 0.0
        self.started = time.monotonic()
        self.cc = None
        self.identity = "not verified"
        self.call = None
        self.status = "Starting receiver"
        self.visits = 0
        self.outcomes = Counter()
        self.recent = deque(maxlen=80)

    def run(self, callback):
        if not self.interactive:
            return callback()

        def main(screen):
            self.screen = screen
            screen.nodelay(True)
            try:
                curses.curs_set(0)
            except curses.error:
                pass
            try:
                self.draw(force=True)
                return callback()
            finally:
                self.screen = None

        # wrapper restores the terminal before the caller exits CCR.
        return curses.wrapper(main)

    def event(self, kind, data):
        message = None
        if kind == "control_tune":
            self.cc = data
            self.call = None
            self.identity = "waiting for SYS"
            self.status = "Searching control"
            self.visits += 1
            message = self.control_line()
        elif kind == "site":
            self.identity = "verified"
            self.status = "Waiting for grant"
        elif kind == "wrong_site":
            self.identity = f"wrong SYS {data['received']}"
        elif kind == "control_result":
            self.status = data["reason"].replace("_", " ")
            if data["reason"] == "no_carrier":
                self.identity = "no carrier"
            if data["reason"] in {"no_carrier", "no_verified_identity"}:
                message = "  " + self.status
        elif kind == "traffic_tune":
            self.call = data
            self.status = "Acquiring traffic"
            message = "  -> " + self.call_line()
        elif kind == "traffic_acquired":
            self.status = "Granted slot active"
        elif kind == "matched_call":
            self.status = "Call matched"
        elif kind == "traffic_result":
            self.outcomes[data["outcome"]] += 1
            self.status = data["outcome"].replace("_", " ") + " / " + data["reason"]
            message = (f"  <- {data['outcome'].upper():13} "
                       f"site {data['site']} LPCN {data['lpcn']} "
                       f"{mhz(data['hz'])} MHz TS{data['slot']} "
                       f"target {data['target']} [{data['map_method']}]")
            self.recent.appendleft(time.strftime("%H:%M:%S") + " " + message[4:])
        elif kind == "summary":
            self.status = "Finished"
            message = self.stats_line()
        if message and not self.interactive:
            print(message, flush=True)

    def control_line(self):
        if self.cc is None:
            return "CC: --"
        return (f"CC: {self.cc['frequency']} MHz  SITE {self.cc['site']} "
                f"SYS {self.cc['syscode']}  [{self.identity}]")

    def call_line(self):
        call = self.call
        if call is None:
            return "TG / TARGET: --"
        label = "TG" if call["grant_type"] in {"TV_GRANT", "BTV_GRANT"} else "TARGET"
        return (f"{label}: {call['target']}  SRC: {call['source']}  TS{call['slot']}  "
                f"{mhz(call['hz'])} MHz  LPCN {call['lpcn']}  {call['grant_type']}")

    def stats_line(self):
        n = self.outcomes
        misses = n["no_carrier"]
        uncertain = n["slot_activity"] + n["carrier_only"] + n["other_call"] + n["wrong_site"]
        errors = n["interrupted"] + n["tune_error"] + n["receiver_error"]
        return (f"CC visits {self.visits} | Grants {sum(n.values())} | "
                f"Matched {n['confirmed']} | No carrier {misses} | "
                f"Unconfirmed {uncertain} | Aborted {errors}")

    def draw(self, force=False):
        if self.screen is None:
            return
        now = time.monotonic()
        if not force and now - self.last_draw < 0.1:
            return
        self.last_draw = now
        screen = self.screen
        rows, cols = screen.getmaxyx()
        screen.erase()

        def line(row, value, attr=0):
            if row < rows and cols > 1:
                try:
                    screen.addnstr(row, 0, str(value), cols - 1, attr)
                except curses.error:
                    pass  # terminal may resize between getmaxyx and addnstr

        line(0, f"TAITTRUNK | {self.name} | {'MUTED' if self.muted else 'AUDIO ON'}",
             curses.A_BOLD)
        line(1, self.control_line())
        line(2, self.call_line(), curses.A_BOLD if self.call else 0)
        line(3, f"STATUS: {self.status}   |   {time.strftime('%H:%M:%S')}")
        line(4, self.stats_line())
        line(6, "RECENT GRANT OUTCOMES", curses.A_BOLD)
        for row, entry in enumerate(self.recent, 7):
            if row >= rows - 2:
                break
            line(row, entry)
        if rows >= 9:
            line(rows - 2, f"Log: {self.folder}/grant_outcomes.csv")
            line(rows - 1, "q / Ctrl-C: stop and restore CCDI", curses.A_REVERSE)
        try:
            screen.refresh()
        except curses.error:
            pass

    def poll(self):
        if self.screen is None:
            return
        key = self.screen.getch()
        if key in (ord("q"), ord("Q")):
            raise KeyboardInterrupt
        self.draw(force=key == curses.KEY_RESIZE)
