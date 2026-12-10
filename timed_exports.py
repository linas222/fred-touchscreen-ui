"""Write scheduled CSV intervals on a worker separate from hardware control."""
import math
import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event, Thread

from database import Database


@dataclass(frozen=True)
class ExportSchedule:
    interval_ms: int = 0
    marks_ms: tuple = ()

    @classmethod
    def parse(cls, text):
        text = text.strip().lower()
        if text == "off":
            return cls()
        recurring = text.startswith("every ")
        values = text[6:].split(",") if recurring else text.split(",")
        if recurring and len(values) != 1:
            raise ValueError("Enter one repeat interval in minutes.")
        marks = []
        for value in values:
            value = value.strip()
            if not re.fullmatch(r"(?:\d+(?:\.\d*)?|\.\d+)", value):
                raise ValueError("Enter minutes as numbers, for example 1, 5, 10.")
            milliseconds = float(value) * 60000
            if not math.isfinite(milliseconds) or milliseconds < 1000:
                raise ValueError("Each time must be at least one second.")
            marks.append(round(milliseconds))
        return cls(interval_ms=marks[0]) if recurring else cls(marks_ms=tuple(sorted(set(marks))))

    @property
    def text(self):
        if self.interval_ms:
            return f"every {self.interval_ms / 60000:.12g}"
        return ", ".join(f"{v / 60000:.12g}" for v in self.marks_ms) or "off"

    @property
    def label(self):
        if self.interval_ms:
            return f"Every {self.interval_ms / 60000:g} min"
        return f"At {self.text} min" if self.marks_ms else "Off"

    def next_after(self, elapsed):
        milliseconds = math.floor(elapsed * 1000 + 1e-7)
        if self.interval_ms:
            return (milliseconds // self.interval_ms + 1) * self.interval_ms / 1000
        index = bisect_right(self.marks_ms, milliseconds)
        return self.marks_ms[index] / 1000 if index < len(self.marks_ms) else None


def elapsed_label(seconds):
    seconds, ms = divmod(round(seconds * 1000), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    fraction = f".{ms:03d}" if ms else ""
    return f"{hours:02d}h{minutes:02d}m{seconds:02d}{fraction}s"


class TimedExports:
    def __init__(self, get_schedule, report, root=None):
        self.get_schedule = get_schedule
        self.report = report
        self.root = Path(root) if root is not None else Path.home() / "Desktop" / "FrED Runs"
        self.session_name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.directory = None
        self.elapsed = None
        self.after = None
        self.schedule = get_schedule()
        self.next_due = self.schedule.next_after(0)
        self.stopping = Event()
        self.final_error = None
        self.thread = Thread(target=self._run, name="FrED CSV export")

    def start(self):
        self.thread.start()

    def advance(self, elapsed):
        # Called at the start of a hardware tick. All earlier rows are complete.
        self.elapsed = elapsed

    def close(self):
        # The caller has joined the hardware producer, so its final tick is complete too.
        self.stopping.set()
        self.thread.join()
        return self.final_error

    def _save(self, cutoff, prefix):
        if self.directory is None:
            self.root.mkdir(parents=True, exist_ok=True)
            directory = self.root / self.session_name
            suffix = 1
            while True:
                try:
                    directory.mkdir()
                    break
                except FileExistsError:
                    suffix += 1
                    directory = self.root / f"{self.session_name}-{suffix}"
            self.directory = directory
        stem = self.directory / f"{prefix}-{elapsed_label(cutoff)}"
        Database.generate_csv(stem, after=self.after, through=cutoff)
        self.after = cutoff
        self.report(f"Saved {self.directory.name}/{stem.name}.csv")

    def _tick(self, final):
        elapsed = self.elapsed
        if elapsed is None:
            return
        selected = self.get_schedule()
        if selected != self.schedule:
            self.schedule = selected
            self.next_due = selected.next_after(elapsed)
        if not self.schedule.interval_ms and not self.schedule.marks_ms:
            return
        # A row stamped exactly at the deadline may still be under construction.
        limit = elapsed if final else math.nextafter(elapsed, -math.inf)
        while self.next_due is not None and self.next_due <= limit:
            self._save(self.next_due, "at")
            self.next_due = self.schedule.next_after(self.next_due)
        if final and (self.after is None or elapsed > self.after):
            self._save(elapsed, "final")

    def _run(self):
        delay = 0.25
        last_error = None
        retried_final = False
        while True:
            final = self.stopping.wait(delay)
            try:
                self._tick(final)
                last_error = None
                delay = 0.25
            except OSError as error:
                message = f"CSV export failed: {error}"
                if message != last_error:
                    self.report(message)
                    print(message, flush=True)
                    last_error = message
                delay = 5
                if final:
                    if not retried_final:
                        retried_final = True
                        continue
                    self.final_error = message
            if final:
                return
