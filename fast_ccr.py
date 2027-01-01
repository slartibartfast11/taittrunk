"""Fast receive-only CCR tuning with a post-ACK DCD settling interval."""
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import argparse
import os
from pathlib import Path
import sys
import time

import radio

def mhz_to_hz(value):
    try:
        hz = Decimal(str(value)) * 1_000_000
        if hz.is_finite() and 1 <= hz <= 999999999 and hz == int(hz):
            return int(hz)
    except (InvalidOperation, ValueError, OverflowError):
        pass
    raise argparse.ArgumentTypeError("Enter MHz with up to six decimal places")


def mhz(hz):
    return f"{hz / 1_000_000:.6f}"


class FastLink(radio.Link):
    """Reuse taittrunk framing/parser and CCR helpers, with nonblocking reads.

    Normal radio.tune() has a long guard and a pulse per tune. For scanning
    we measure the DCD level after a short post-ACK guard and use periodic
    pulse checks. Any R NAK/timeout aborts: never attribute RF to a refused tune.
    """

    def read(self):
        amount = self.port.in_waiting
        chunk = self.port.read(min(amount, 4096)) if amount else b""
        if chunk:
            self.log("RX", chunk)
        return list(self.parser.feed(chunk))

    def send(self, ident, data=""):
        wire = radio.frame(ident, data)
        self.log("TX", wire)
        if self.port.write(wire) != len(wire):
            raise OSError("Short serial write")

    def collect(self, duration):
        packets = []
        end = time.monotonic() + duration
        while time.monotonic() < end:
            packets.extend(self.read())
            time.sleep(0.001)
        return packets

    def exchange(self, ident, data, match, *, guard=0.10):
        self.send(ident, data)
        end = time.monotonic() + self.timeout
        matched_at = None
        replies = []
        while time.monotonic() < (end if matched_at is None else matched_at + guard):
            packets = self.read()
            replies.extend(packets)
            if matched_at is None and any(match(p) for p in packets):
                matched_at = time.monotonic()
            time.sleep(0.001)
        return replies

    def check_late(self):
        packets = self.read()
        for packet in packets:
            if radio.nak(packet, "R") or (packet.ident == "+" and packet.data == "R"):
                raise RuntimeError(f"Unexpected delayed CCR tune reply: {packet.raw}")

    def fast_tune(self, hz, settle):
        self.check_late()
        started = time.monotonic()
        self.send("R", f"{hz:09d}")
        ack = None
        deadline = started + self.timeout
        while time.monotonic() < (deadline if ack is None else ack + settle):
            packets = self.read()
            now = time.monotonic()
            for packet in packets:
                if radio.nak(packet, "R"):
                    raise RuntimeError(f"CCR rejected {mhz(hz)} MHz: {packet.raw}")
                if packet.ident == "+" and packet.data == "R":
                    if ack is not None:
                        raise RuntimeError("Duplicate CCR ACK: transaction attribution uncertain")
                    ack = now
            time.sleep(0.001)
        if ack is None:
            raise RuntimeError(f"CCR ACK timeout at {mhz(hz)} MHz")
        self.check_late()
        return {"ack_ms": round((ack-started)*1000, 2),
                "tune_ms": round((time.monotonic()-started)*1000, 2)}

    def heartbeat(self):
        self.check_late()
        state, packets = radio.pulse(self)
        if state != "P" or any(radio.nak(p, "R") or
                               (p.ident == "+" and p.data == "R") for p in packets):
            raise RuntimeError(f"CCR status or delayed reply invalid: {state}, {radio.packet_text(packets)}")


@contextmanager
def receiver(args, config, directory):
    import serial

    device = args.port or config["device"]
    baud = args.baud or config.get("baud", 19200)
    trace_path = directory / "wire.log" if args.wire_log else Path(os.devnull)
    with serial.Serial(device, baud, timeout=0, write_timeout=args.timeout,
                       exclusive=True, xonxoff=False, rtscts=False, dsrdtr=False) as port, \
            trace_path.open("w", buffering=1) as trace:
        link = FastLink(port, trace, args.timeout, args.settle_ms / 1000)
        link.collect(0.20)
        model, _ = radio.model(link)
        if not model or model[1] != "3":
            raise RuntimeError("Expected TM8100 in normal CCDI mode")
        print(f"CCDI model {model}, {device} @ {baud}", flush=True)
        entered = False
        attempted = False
        try:
            attempted = True
            replies = link.exchange("f", "00", lambda p: p.ident in ("M", "e"), guard=0.30)
            entered = any(p.ident == "M" and p.data == "R" for p in replies)
            if not entered and any(p.ident == "e" for p in replies):
                attempted = False
                raise RuntimeError("CCR rejected; stop scanning on the radio first")
            state, _ = radio.pulse(link)
            entered = entered or state == "D"
            if not entered or state not in ("P", "D"):
                raise RuntimeError("CCR initial state uncertain")
            print(f"CCR ready: {state}", flush=True)
            yield link
        finally:
            if entered:
                print("Restoring normal CCDI (software reset)...", flush=True)
                try:
                    link.send("E")
                    boot_end = time.monotonic() + 12
                    while time.monotonic() < boot_end:
                        if any(p.ident == "p" and p.data.startswith("1F") for p in link.read()):
                            break
                        time.sleep(0.01)
                    link.collect(0.75)
                    for _ in range(3):
                        identity, _ = radio.model(link)
                        if identity == model:
                            print(f"Normal CCDI restored: {identity}", flush=True)
                            break
                        link.collect(1)
                    else:
                        raise RuntimeError("Normal CCDI model not verified")
                except (Exception, KeyboardInterrupt) as exc:
                    print(f"WARNING: {exc}. Power-cycle radio before restarting daemon.",
                          file=sys.stderr, flush=True)
                    raise
            elif attempted:
                print("WARNING: CCR entry uncertain. Power-cycle radio.", file=sys.stderr)


