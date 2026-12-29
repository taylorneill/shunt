"""Reads the battery box and water controllers in esphome/ over Wi-Fi.

Each controller pushes its readings to whoever is connected. A reading is passed on
only when it arrives, so one that stops arriving goes stale like any other.

The controllers also keep their last two days of readings, one row every 30 seconds.
On connecting, Shunt first asks for the rows newer than its last reading, which fills
the gap left by a Wi-Fi or power cut on its side.
"""

import asyncio
import json
import logging
import math
import time
from collections.abc import Callable, Mapping

from aioesphomeapi import APIClient, APIConnectionError, ReconnectLogic

from .config import Config, Tote
from .inbox import Inbox
from .metrics import AIR_TEMP, BOX_TEMP, FAN_ON

log = logging.getLogger(__name__)
PORT = 6053
# Further below the empty mark than this is a bad echo, not an empty tote.
SLACK_CM = 10
# The longest a controller can be asked to look back; it keeps about two days.
HISTORY_SECONDS = 3 * 86400
ANSWER_SECONDS = 10
OnValue = Callable[[str, float, float | None], None]


def litres(distance_cm: float, tote: Tote, capacity: float) -> float | None:
    if distance_cm > tote.empty_cm + SLACK_CM:
        return None
    share = (tote.empty_cm - distance_cm) / (tote.empty_cm - tote.full_cm)
    return capacity * min(1.0, max(0.0, share))


class Board:
    """Keeps a connection to one controller, and hands over each value by its name.

    Values it kept through an outage come with the time they were measured.
    """

    def __init__(self, label: str, address: str, key: str, on_value: OnValue, last: float):
        self._label, self._address, self._key = label, address, key
        self._on_value = on_value
        self._last = last  # when the newest reading was taken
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
        try:
            await self._start()
        except APIConnectionError:
            return  # lost again already, and _disconnected() follows
        log.info("%s: connected", self._label)

    async def _start(self) -> None:
        entities, actions = await self._client.list_entities_services()
        self._names = {entity.key: entity.name for entity in entities}
        # Before the new readings, which would hide where the gap began.
        for action in actions:
            if action.name == "history":
                await self._catch_up(action)
        self._client.subscribe_states(self._state)

    async def _catch_up(self, action) -> None:
        """Fetch the readings kept while there was no connection, oldest first."""
        count, after = 0, -1
        try:
            while True:
                # A second less, so that the last row does not come twice.
                age = min(HISTORY_SECONDS, max(0, int(time.time() - self._last) - 1))
                answer = await self._client.execute_service(
                    action, {"after": after, "max_age": age}, return_response=True, timeout=ANSWER_SECONDS
                )
                now = time.time()
                page = json.loads(answer.response_data)
                if not page["rows"]:
                    break
                for after, age_ms, *values in page["rows"]:
                    ts = now - age_ms / 1000
                    for name, value in zip(page["names"], values):
                        if value is not None:
                            self._on_value(name, float(value), ts)
                    self._last = max(self._last, ts)
                    count += 1
        except APIConnectionError:
            raise  # the connection was lost: carry on from here after the next one
        except Exception as error:
            log.warning("%s: could not fetch its kept readings (%r)", self._label, error)
        if count:
            log.info("%s: caught up on %d rows of kept readings", self._label, count)

    async def _disconnected(self, _expected: bool) -> None:
        log.info("%s: connection lost, will keep trying", self._label)

    def _state(self, state) -> None:
        name = self._names.get(state.key)
        # A failed sensor sends "not a number".
        if name and not state.missing_state and not math.isnan(state.state):
            self._last = time.time()
            self._on_value(name, float(state.state), None)


class Boards:
    simulated = False

    def __init__(self, config: Config, latest: Mapping[str, tuple[int, float]] = {}):
        boards = config.boards
        self._capacity = config.equipment.tote_litres
        self._totes = {
            "Fresh distance": ("fresh.1.litres", boards.fresh),
            "Grey distance": ("grey.1.litres", boards.grey),
        }
        self._boards = []
        self.kinds = frozenset()
        for label, address, on_value, kinds in (
            ("Battery box controller", boards.box, self.on_box, {"box", "fridge", "air"}),
            ("Water controller", boards.water, self.on_water, {"fresh", "grey"}),
        ):
            if address:
                last = max((ts for name, (ts, _) in latest.items() if name.split(".")[0] in kinds), default=0)
                self._boards.append(Board(label, address, boards.key, on_value, last))
                self.kinds |= kinds
        self._fan: float | None = None
        self.inbox = Inbox()

    def step(self, _ts: float, _seconds: float) -> dict[str, float]:
        """Hand over the readings that arrived since the last call."""
        return self.inbox.step()

    def on_box(self, name: str, value: float, ts: float | None = None) -> None:
        match name:
            case "Fan":
                if ts is None:
                    self._fan = value
                self.inbox.add({FAN_ON: value}, ts)
            case "Box temperature":
                self.inbox.add({BOX_TEMP: value}, ts)
                # The fan is only sent when it changes, so repeat it while the
                # controller is alive. Kept readings have it in every row.
                if ts is None and self._fan is not None:
                    self.inbox.add({FAN_ON: self._fan})
            case "Fridge temperature":
                self.inbox.add({"fridge.1.temp_c": value}, ts)
            case "Outside air temperature":
                self.inbox.add({AIR_TEMP: value}, ts)

    def on_water(self, name: str, value: float, ts: float | None = None) -> None:
        if name in self._totes:
            reading, tote = self._totes[name]
            # Also kept as measured, so a wrong tote measurement can be put right later.
            readings = {reading.replace("litres", "distance_cm"): value}
            level = litres(value, tote, self._capacity)
            if level is not None:
                readings[reading] = level
            self.inbox.add(readings, ts)

    async def run(self) -> None:
        await asyncio.gather(*(board.run() for board in self._boards))
