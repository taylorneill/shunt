"""Reads the battery box and water controllers in esphome/ over Wi-Fi.

Each controller pushes its readings to whoever is connected. A reading is passed on
only when it arrives, so one that stops arriving goes stale like any other.
"""

import asyncio
import logging
import math
import threading
from collections.abc import Callable

from aioesphomeapi import APIClient, ReconnectLogic

from .config import Config, Tote
from .metrics import AIR_TEMP, BOX_TEMP, FAN_ON

log = logging.getLogger(__name__)
PORT = 6053
# Further below the empty mark than this is a bad echo, not an empty tote.
SLACK_CM = 10


def litres(distance_cm: float, tote: Tote, capacity: float) -> float | None:
    if distance_cm > tote.empty_cm + SLACK_CM:
        return None
    share = (tote.empty_cm - distance_cm) / (tote.empty_cm - tote.full_cm)
    return capacity * min(1.0, max(0.0, share))


class Board:
    """Keeps a connection to one controller, and hands over each value by its name."""

    def __init__(self, label: str, address: str, key: str, on_value: Callable[[str, float], None]):
        self._label, self._address, self._key = label, address, key
        self._on_value = on_value
        self._names: dict[int, str] = {}

    async def run(self) -> None:
        self._client = APIClient(self._address, PORT, None, noise_psk=self._key or None)
        link = ReconnectLogic(
            client=self._client, on_connect=self._connected, on_disconnect=self._disconnected
        )
        await link.start()  # returns at once, then keeps trying by itself
        try:
            await asyncio.Event().wait()
        finally:
            await link.stop()
            await self._client.disconnect()

    async def _connected(self) -> None:
        entities, _ = await self._client.list_entities_services()
        self._names = {entity.key: entity.name for entity in entities}
        self._client.subscribe_states(self._state)
        log.info("%s: connected", self._label)

    async def _disconnected(self, _expected: bool) -> None:
        log.info("%s: connection lost, will keep trying", self._label)

    def _state(self, state) -> None:
        name = self._names.get(state.key)
        # A failed sensor sends "not a number".
        if name and not state.missing_state and not math.isnan(state.state):
            self._on_value(name, float(state.state))


class Boards:
    simulated = False

    def __init__(self, config: Config):
        boards = config.boards
        self._capacity = config.equipment.tote_litres
        self._totes = {
            "Fresh distance": ("fresh.1.litres", boards.fresh),
            "Grey distance": ("grey.1.litres", boards.grey),
        }
        self._boards = []
        kinds = set()
        if boards.box:
            self._boards.append(Board("Battery box controller", boards.box, boards.key, self.on_box))
            kinds |= {"box", "fridge", "air"}
        if boards.water:
            self._boards.append(Board("Water controller", boards.water, boards.key, self.on_water))
            kinds |= {"fresh", "grey"}
        self.kinds = frozenset(kinds)
        self._fan: float | None = None
        self._new: dict[str, float] = {}
        self._lock = threading.Lock()  # step() runs in another thread

    def step(self, _ts: float, _seconds: float) -> dict[str, float]:
        """Hand over the readings that arrived since the last call."""
        with self._lock:
            new, self._new = self._new, {}
        return new

    def _add(self, name: str, value: float) -> None:
        with self._lock:
            self._new[name] = value

    def on_box(self, name: str, value: float) -> None:
        match name:
            case "Fan":
                self._fan = value
                self._add(FAN_ON, value)
            case "Box temperature":
                self._add(BOX_TEMP, value)
                # The fan is only sent when it changes, so repeat it while the
                # controller is alive.
                if self._fan is not None:
                    self._add(FAN_ON, self._fan)
            case "Fridge temperature":
                self._add("fridge.1.temp_c", value)
            case "Outside air temperature":
                self._add(AIR_TEMP, value)

    def on_water(self, name: str, value: float) -> None:
        if name in self._totes:
            reading, tote = self._totes[name]
            level = litres(value, tote, self._capacity)
            if level is not None:
                self._add(reading, level)

    async def run(self) -> None:
        await asyncio.gather(*(board.run() for board in self._boards))
