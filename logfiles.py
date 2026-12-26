"""Text sinks for bounded, unattended logging."""
from collections import deque
from contextlib import contextmanager
from pathlib import Path


class RollingText:
    """Keep the current file and two previous files, about 1 MiB each."""

    def __init__(self, path, limit=1024 * 1024, backups=2):
        self.path = Path(path)
        self.limit = limit
        self.backups = backups
        self.file = self.path.open("w", buffering=1, encoding="utf-8")
        self.size = 0

    def write(self, text):
        size = len(text.encode("utf-8"))
        if self.size and self.size + size > self.limit:
            self.file.close()
            for number in range(self.backups, 0, -1):
                previous = self.path if number == 1 else Path(f"{self.path}.{number-1}")
                if previous.exists():
                    previous.replace(Path(f"{self.path}.{number}"))
            self.file = self.path.open("w", buffering=1, encoding="utf-8")
            self.size = 0
        self.size += size
        return self.file.write(text)

    def flush(self):
        self.file.flush()

    def close(self):
        self.file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class TailText:
    """Remember recent writes without hitting the disk for every frame."""

    def __init__(self, path, count=1024):
        self.path = Path(path)
        self.recent = deque(maxlen=count)

    def write(self, text):
        self.recent.append(text[-8192:])
        return len(text)

    def flush(self):
        pass

    def close(self):
        with self.path.open("w", encoding="utf-8") as output:
            output.writelines(self.recent)


@contextmanager
def trace_log(path, mode="full"):
    if mode == "full":
        sink = path.open("w", buffering=1, encoding="utf-8")
    elif mode == "tail":
        sink = TailText(path)
    elif mode == "rolling":
        sink = RollingText(path)
    else:
        raise ValueError(f"Unknown trace mode: {mode}")
    try:
        yield sink
    finally:
        sink.close()
