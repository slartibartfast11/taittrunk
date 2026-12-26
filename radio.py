"""TM8100 receive tuning. Tait MMA-00011-01 sections 7.5-7.9 and MMA-00038-02."""
from contextlib import contextmanager
from datetime import datetime
import re
import time
from dataclasses import dataclass

from logfiles import trace_log

ERRORS = {
    "01": "invalid command",
    "02": "checksum error",
    "03": "parameter error",
    "04": "terminator error",
    "05": "radio busy",
    "06": "command not accepted",
}

def frame(ident, payload=""):
    body = f"{ident}{len(payload):02X}{payload}".encode("ascii")
    return body + f"{-sum(body) & 255:02X}".encode("ascii") + b"\r"


@dataclass(frozen=True)
class Packet:
    ident: str
    data: str
    raw: str


def decode(record):
    # The ordinary CCDI prompt is a period. Strip a leading/trailing
    # prompt, but never strip punctuation from inside a packet.
    record = record.strip(b" .\t")
    if not re.fullmatch(rb"[A-Za-z+\-=][0-9A-Fa-f]{2}[ -~]*", record):
        return None
    if len(record) != int(record[1:3], 16) + 5:
        return None
    if f"{-sum(record[:-2]) & 255:02X}".encode("ascii") != record[-2:].upper():
        return None
    return Packet(chr(record[0]), record[3:-2].decode("ascii"), record.decode("ascii"))


class Parser:
    def __init__(self):
        self.pending = bytearray()

    def feed(self, chunk):
        for byte in chunk:
            if byte in (10, 13):
                packet = decode(bytes(self.pending))
                self.pending.clear()
                if packet:
                    yield packet
            elif len(self.pending) < 4096:
                self.pending.append(byte)
            else:
                # An overlong record is not trusted.
                self.pending.clear()


def stamp():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Link:
    def __init__(self, port, trace, timeout, settle):
        self.port, self.trace = port, trace
        self.timeout, self.settle = timeout, settle
        self.parser = Parser()
        self.timing = None

    def log(self, direction, data):
        self.trace.write(f"{stamp()} {direction} {data!r}\n")
        self.trace.flush()

    def read(self):
        chunk = self.port.read(min(self.port.in_waiting or 1, 4096))
        if chunk:
            self.log("RX", chunk)
        return list(self.parser.feed(chunk))

    def send(self, ident, data=""):
        wire = frame(ident, data)
        self.log("TX", wire)
        if self.timing is not None:
            self.timing[ident + "_sent"] = time.monotonic()
        if self.port.write(wire) != len(wire):
            raise OSError("Short serial write")
        self.port.flush()

    def collect(self, duration):
        end = time.monotonic() + duration
        replies = []
        while time.monotonic() < end:
            replies.extend(self.read())
        return replies

    def exchange(self, ident, data, match, *, guard=0.10):
        # Wait for a matching checked packet, not an echoed command,
        # unsolicited report or bare prompt. Keep reading after ACK so
        # a subsequent synthesiser-lock NAK takes precedence.
        self.send(ident, data)
        end = time.monotonic() + self.timeout
        matched_at = None
        replies = []
        while time.monotonic() < end or (
            matched_at is not None and time.monotonic() < matched_at + guard
        ):
            packets = self.read()
            replies.extend(packets)
            if any(match(p) for p in packets):
                if matched_at is None:
                    matched_at = time.monotonic()
                    if self.timing is not None:
                        self.timing[ident + "_reply"] = matched_at
            if matched_at is not None and time.monotonic() >= matched_at + guard:
                break
        return replies


def packet_text(packets):
    return " | ".join(p.raw for p in packets)


def nak(p, ident):
    return (p.ident in ("-", "=") and
            len(p.data) >= 2 and p.data[:2].isdigit() and
            (p.data[2:] == ident or (p.data[:2] == "02" and not p.data[2:])))


def ccr_match(p, ident):
    return ((p.ident == "+" and p.data == ident) or nak(p, ident))


def tune_result(replies):
    errors = [p for p in replies if nak(p, "R")]
    if errors:
        code = errors[-1].data[:2]
        prior = " after ACK" if any(p.ident == "+" and p.data == "R" for p in replies) else ""
        return f"NAK {code}", ERRORS.get(code, "unknown error") + prior
    if any(p.ident == "+" and p.data == "R" for p in replies):
        return "ACK", "accepted; no delayed NAK observed"
    return "TIMEOUT", "no matching checked ACK/NAK"


def pulse(link):
    replies = link.exchange("Q", "P",
                            lambda p: (p.ident == "Q" and p.data in ("P", "D"))
                            or nak(p, "Q"))
    # An echo of the request is indistinguishable from Q01PFE;
    # actual CCR activation/model check and R ACKs are separate evidence.
    values = [p.data for p in replies if p.ident == "Q" and p.data in ("P", "D")]
    if any(nak(p, "Q") for p in replies):
        return "NAK", replies
    return (values[-1] if values else "TIMEOUT"), replies


def model(link):
    replies = link.exchange("q", "0", lambda p: p.ident in ("m", "e"))
    for p in replies:
        if p.ident == "m" and re.fullmatch(r"\d{5}\.\d{2}", p.data):
            return p.data, replies
    return None, replies


def rssi(link, *, ccr=False):
    replies = link.exchange("q", "5064",
        lambda p: (p.ident == "j" and p.data.startswith("064"))
        or p.ident == "e" or (ccr and nak(p, "q")))
    for p in replies:
        if p.ident == "j" and p.data.startswith("064"):
            value = p.data[3:]
            if re.fullmatch(r"[+-]?\d{1,5}", value) and -32768 <= int(value) <= 32767:
                return int(value), "OK", replies
            return None, "INVALID", replies
    if any(p.ident == "e" or nak(p, "q") for p in replies):
        return None, "REJECTED", replies
    return None, "TIMEOUT", replies



@contextmanager
def receiver(config, directory, *, trace_mode="full"):
    import serial

    with serial.Serial(config["device"], config["baud"], timeout=0.025,
                       write_timeout=2, exclusive=True) as port, trace_log(
            directory / "wire.log", trace_mode) as trace:
        link = Link(port, trace, 2, config["settle"])
        link.collect(0.2)
        identity, _ = model(link)
        if not identity or identity[1] != "3":
            raise RuntimeError("Expected TM8100 in normal CCDI mode")
        entered = False
        try:
            replies = link.exchange("f", "00", lambda p: p.ident in ("M", "e"), guard=0.3)
            entered = any(p.ident == "M" and p.data == "R" for p in replies)
            if not entered and any(p.ident == "e" for p in replies):
                raise RuntimeError("CCR rejected. Stop scanning first")
            state, _ = pulse(link)
            entered = entered or state == "D"
            if not entered or state not in ("P", "D"):
                raise RuntimeError("CCR uncertain. Power-cycle the radio")
            yield link
        finally:
            if entered:
                link.send("E")
                link.collect(1)
                for _ in range(4):
                    if model(link)[0] == identity:
                        break
                    link.collect(0.75)
                else:
                    raise RuntimeError("Reset unverified. Power-cycle the radio")


def tune(link, hz, probe=False, *, timing=None):
    link.timing = timing
    try:
        return _tune(link, hz, probe)
    finally:
        link.timing = None


def _tune(link, hz, probe):
    if type(hz) is not int or not 100000000 <= hz <= 999999999:
        raise ValueError("Use nine-digit integer Hz")
    replies = link.exchange("R", str(hz), lambda p: ccr_match(p, "R"), guard=link.settle)
    state, more = pulse(link)
    status, detail = tune_result(replies + more)
    if status == "TIMEOUT":
        raise RuntimeError(detail)
    result = dict(hz=hz, status=status, detail=detail, pulse=state,
                  accepted=status == "ACK" and state == "P")
    if result["accepted"] and probe:
        raw, result["rssi_status"], packets = rssi(link, ccr=True)
        if any(nak(p, "R") for p in packets):
            result.update(accepted=False, status="late NAK", detail=packet_text(packets))
        else:
            result["rssi_raw"] = raw
    return result
