"""The real camp: everything read over Bluetooth and from the controllers, as one source."""

import asyncio
from collections.abc import Mapping

from .bluetooth import Bluetooth
from .boards import Boards
from .config import Config


class Camp:
    simulated = False

    def __init__(self, config: Config, latest: Mapping[str, tuple[int, float]] = {}):
        self._parts = [Bluetooth(config), Boards(config, latest)]
        self.kinds = frozenset().union(*(part.kinds for part in self._parts))

    def step(self, ts: float, seconds: float) -> dict[str, float]:
        readings = {}
        for part in self._parts:
            readings |= part.step(ts, seconds)
        return readings

    def take(self) -> list[tuple[float, dict[str, float], bool]]:
        """Every reading since the last call, as in Inbox.take()."""
        return [batch for part in self._parts for batch in part.inbox.take()]

    async def run(self) -> None:
        await asyncio.gather(*(part.run() for part in self._parts))
