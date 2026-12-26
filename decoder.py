"""Read combined DSD-FME output continuously, including during serial commands."""
from contextlib import contextmanager
import queue
import re
import subprocess
import threading
import time

from logfiles import trace_log


class Parser:
    def __init__(self):
        self.pending = None

    def parse(self, line):
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if "Sync:" in line:
            self.pending = None
            if "no sync" in line.lower():
                return dict(event="loss")
            match = re.search(r"Sync:\s*[+-]?(P25p[12]|DMR)", line)
            if match:
                return dict(event="sync", protocol=match[1], text=line)
        if "Base Frequency Not Found" in line:
            self.pending = None
            return dict(event="unresolved_frequency", text=line)
        if re.match(r"Iden:\s*\d+;\s*Base Frequency:\s*\d+ Hz", line):
            self.pending = None
            return dict(event="bandplan", text=line)
        match = re.search(r"Net ID:\s*(\d+) Site ID:\s*(\d+)", line)
        if match:
            return dict(event="dmr_site", network=match[1], site=match[2])
        if "Connect Plus Adjacent Sites" in line:
            return dict(event="dmr_neighbours", text=line)
        if "Frequency:" in line and self.pending:
            match = re.search(r"Frequency:\s*(\d+)\.(\d{1,6}) MHz", line)
            if match:
                event = self.pending.copy()
                event["hz"] = int(match[1]) * 1000000 + int(match[2].ljust(6, "0"))
                if event["event"] != "secondary":
                    self.pending = None
                return event
        if self.pending and "RFSS Connection" in line:
            return
        if self.pending and "[" in line:
            self.pending["details"] = line
            line = line.replace("SITE ID", "SITE").replace("RFSS ID", "RFSS")
            line = line.replace("Group 1", "Group").replace("Channel 1", "CHAN")
            self.pending.update(re.findall(r"([A-Za-z][\w-]*)\s+\[([\w]+)\]", line))
            return
        self.pending = None
        for label, kind in [
            ("Secondary Control Channel Broadcast", "secondary"),
            ("Adjacent Status Broadcast", "neighbour"),
            ("RFSS Status Broadcast", "control"),
            ("Network Status Broadcast", "network"),
            ("Group Voice Channel Grant", "grant"),
        ]:
            if label in line:
                self.pending = dict(event=kind, message=line)
                break


@contextmanager
def stream(command, directory, *, trace_mode="full", max_pending=0):
    lines = queue.Queue(maxsize=max_pending)
    lines.dropped = 0
    lines.decoder_error = None

    def enqueue(item):
        # A slow consumer must not grow an unlimited backlog. Keep recent
        # observations rather than block the pipe reader and the decoder.
        while True:
            try:
                lines.put_nowait(item)
                return
            except queue.Full:
                try:
                    lines.get_nowait()
                    lines.dropped += 1
                except queue.Empty:
                    pass

    with trace_log(directory / "decoder.log", trace_mode) as log:
        process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, errors="replace")

        def read():
            try:
                for line in process.stdout:
                    enqueue((time.monotonic(), line))
                    log.write(line)
            except Exception as error:
                lines.decoder_error = f"Decoder reader failed: {error}"
            finally:
                if lines.decoder_error is None:
                    code = process.poll()
                    lines.decoder_error = (
                        "Decoder output closed" if code is None
                        else f"Decoder exited with status {code}"
                    )
                enqueue((time.monotonic(), None))

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        try:
            yield lines
        finally:
            process.terminate()
            try:
                process.wait(3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            worker.join()
            process.stdout.close()
