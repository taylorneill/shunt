"""Uses an ESP32 near the batteries as Shunt's Bluetooth radio, over Wi-Fi.

The board runs esphome/relay.yaml. It passes on the broadcasts it hears and makes
connections when asked, so everything read through it is decoded as if the
Bluetooth were on this computer.
"""

import asyncio
import time
from contextlib import suppress

import bleak
from aiobmsble import basebms
from bleak_esphome.connection_manager import APIConnectionManager, ESPHomeDeviceConfig
from habluetooth import BluetoothManager, set_manager

from .config import Relay as Settings


class Manager(BluetoothManager):
    def _discover_service_info(self, _service_info) -> None:
        """Not needed: listen() reads the history."""


class Relay:
    def __init__(self, settings: Settings):
        self.address = settings.address
        self._link = APIConnectionManager(
            ESPHomeDeviceConfig(address=settings.address, noise_psk=settings.key or None)
        )
        self._manager: BluetoothManager | None = None
        self._connecting: asyncio.Task | None = None

    async def __aenter__(self) -> "Relay":
        self._manager = Manager()
        set_manager(self._manager)
        await self._manager.async_setup()
        # That replaced bleak's client with one that connects through the relay, but
        # the battery library had already imported the original.
        self._original_client = basebms.BleakClient
        basebms.BleakClient = bleak.BleakClient
        # Waits for the first connection, however long that takes, then keeps
        # reconnecting by itself.
        self._connecting = asyncio.create_task(self._link.start())
        return self

    async def __aexit__(self, *_) -> None:
        with suppress(Exception):
            await self._link.stop()
        self._connecting.cancel()
        await asyncio.gather(self._connecting, return_exceptions=True)
        basebms.BleakClient = self._original_client
        self._manager.async_stop()

    async def listen(self, callback, seconds: float) -> None:
        """Pass on what every device broadcasts in the next while, once a second each.

        This reads the history instead of subscribing, because a subscription first
        replays old broadcasts and then skips repeats: a silent device would look
        alive, and one with steady readings would look silent.
        """
        since = time.monotonic()
        end = since + seconds
        while True:
            await asyncio.sleep(max(0, min(1, end - time.monotonic())))
            until = time.monotonic()
            if not self._manager.async_scanner_count():
                raise ConnectionError(f"no answer from the relay at {self.address}")
            for info in list(self._manager.async_discovered_service_info(True)):
                if since <= info.time < until:
                    callback(info.device, info.advertisement)
            if until >= end:
                return
            since = until
