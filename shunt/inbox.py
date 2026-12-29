"""Readings on their way from the devices to the sampling loop."""

import threading
import time
from collections import deque

# Only reached if the database cannot be written to for hours.
MOST = 200_000


class Inbox:
    def __init__(self):
        self._latest: dict[str, float] = {}
        self._all: deque = deque(maxlen=MOST)
        self._lock = threading.Lock()  # step() and take() run in another thread

    def add(self, readings: dict[str, float], ts: float | None = None) -> None:
        """Add readings from now or, with `ts`, ones a controller held on to."""
        with self._lock:
            if ts is None:
                self._latest.update(readings)
            self._all.append((ts or time.time(), readings, ts is not None))

    def step(self) -> dict[str, float]:
        """The newest of each reading that arrived since the last call."""
        with self._lock:
            latest, self._latest = self._latest, {}
        return latest

    def take(self) -> list[tuple[float, dict[str, float], bool]]:
        """Every reading since the last call: when it was taken, its values, and
        whether it was held on to and sent late."""
        with self._lock:
            everything = list(self._all)
            self._all.clear()
        return everything
