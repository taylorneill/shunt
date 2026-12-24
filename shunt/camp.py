"""The real camp: everything read over Bluetooth and from the controllers, as one source."""

import asyncio

from .bluetooth import Bluetooth
from .boards import Boards
from .config import Config


class Camp:
    simulated = False

    def __init__(self, config: Config):
        self._parts = [Bluetooth(config), Boards(config)]
        self.kinds = frozenset().union(*(part.kinds for part in self._parts))

    def step(self, ts: float, seconds: float) -> dict[str, float]:
        readings = {}
        for part in self._parts:
            readings |= part.step(ts, seconds)
        return readings

    async def run(self) -> None:
        await asyncio.gather(*(part.run() for part in self._parts))
