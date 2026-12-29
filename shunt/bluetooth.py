"""Reads the solar controllers and batteries over Bluetooth.

Victron controllers broadcast their readings, encrypted with a key shown in the
VictronConnect app, so they only need listening to. Power Queen batteries must be
connected to and asked. Many Bluetooth adapters do not listen and connect well at
the same time, so this alternates: listen for a while, then ask each battery.
"""

import asyncio
import logging
import sys
import threading
import time
from contextlib import suppress

from aiobmsble import BMSConfig, BMSSample
from aiobmsble.bms.redodo_bms import BMS
from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from victron_ble.devices import SolarCharger, detect_device_type
from victron_ble.exceptions import AdvertisementKeyMismatchError

from .config import Config

log = logging.getLogger(__name__)

VICTRON_ID = 0x02E1
INSTANT_READOUT = 0x10
BATTERY_NAMES = ("PQ-", "P-")
LISTEN_SECONDS = 10
# Low enough that eight silent batteries in a row do not delay the controllers
# until their last readings count as stale (see Config.stale_seconds).
BATTERY_SECONDS = 12
DISCONNECT_SECONDS = 3
CYCLE_SECONDS = 30


def is_controller(data: bytes | None) -> bool:
    if not data or data[0] != INSTANT_READOUT:
        return False
    return detect_device_type(data) is SolarCharger


def controller_readings(number: int, charger: SolarCharger, data: bytes) -> dict[str, float]:
    parsed = charger.parse(data)
    values = {"watts": parsed.get_solar_power(), "today_wh": parsed.get_yield_today()}
    return _named("solar", number, values)


def battery_readings(number: int, sample: BMSSample) -> dict[str, float]:
    # The first sensor sits on the cells; any others are on the electronics.
    temperatures = sample.get("temp_values") or [None]
    values = {
        "soc_pct": sample.get("battery_level"),
        "health_pct": sample.get("battery_health"),
        "capacity_ah": sample.get("design_capacity"),
        "temp_c": temperatures[0] if temperatures[0] is None else temperatures[0].value,
        "volts": sample.get("voltage"),
        "amps": sample.get("current"),
    }
    return _named("battery", number, values)


def _named(kind: str, number: int, values: dict) -> dict[str, float]:
    return {f"{kind}.{number}.{k}": float(v) for k, v in values.items() if v is not None}


async def ask_battery(device: BLEDevice) -> BMSSample:
    """Connect, read once and disconnect, which leaves the battery free for its own app."""
    bms = BMS(device, BMSConfig(keep_alive=False))
    try:
        return await bms.async_update()
    finally:
        with suppress(Exception):
            async with asyncio.timeout(DISCONNECT_SECONDS):
                await bms.disconnect()
        with suppress(Exception):
            drop_connection(device)


def drop_connection(device: BLEDevice) -> None:
    """Cancel a connection attempt that was interrupted partway.

    On a Mac, bleak leaves such an attempt running. It succeeds later with nobody to
    close it, and a connected battery stops announcing itself, so it could not be
    found again until Shunt restarted. Does nothing if there is no connection.
    """
    if sys.platform == "darwin":
        peripheral, manager = device.details
        manager.central_manager.cancelPeripheralConnection_(peripheral)


class Bluetooth:
    simulated = False
    kinds = frozenset({"solar", "battery"})

    def __init__(self, config: Config):
        ble = config.bluetooth
        self._chargers = {
            c["address"].lower(): (number, SolarCharger(c["key"]))
            for number, c in enumerate(ble.controllers, 1)
        }
        self._batteries = {a.lower(): number for number, a in enumerate(ble.batteries, 1)}
        self._names = {
            **dict(zip(self._chargers, config.equipment.controllers)),
            **dict(zip(self._batteries, config.equipment.batteries)),
        }
        self._found: dict[str, BLEDevice] = {}
        self._problems: dict[str, str] = {}
        self._new: dict[str, float] = {}
        self._lock = threading.Lock()  # step() runs in another thread

    def step(self, _ts: float, _seconds: float) -> dict[str, float]:
        """Hand over the readings that arrived since the last call."""
        with self._lock:
            new, self._new = self._new, {}
        return new

    def _add(self, readings: dict[str, float]) -> None:
        with self._lock:
            self._new.update(readings)

    def _report(self, address: str, problem: str | None) -> None:
        """Log a device's state only when it changes, not on every try."""
        if self._problems.get(address, "") != problem:
            self._problems[address] = problem
            log.info("%s: %s", self._names[address], problem or "reading")

    def on_advertisement(self, device: BLEDevice, advertisement: AdvertisementData) -> None:
        address = device.address.lower()
        if address in self._batteries:
            self._found[address] = device
        data = advertisement.manufacturer_data.get(VICTRON_ID)
        if address not in self._chargers or not is_controller(data):
            return
        number, charger = self._chargers[address]
        try:
            self._add(controller_readings(number, charger, data))
        except AdvertisementKeyMismatchError:
            self._report(address, "wrong key, copy it again from VictronConnect")
        except Exception as error:
            self._report(address, f"could not understand its broadcast ({error!r})")
        else:
            self._report(address, None)

    async def cycle(self) -> None:
        self._found.clear()
        async with BleakScanner(self.on_advertisement):
            await asyncio.sleep(LISTEN_SECONDS)
        for address, number in self._batteries.items():
            if address not in self._found:
                self._report(address, "not found, check it is on, in range and not open in its app")
                continue
            try:
                async with asyncio.timeout(BATTERY_SECONDS):
                    sample = await ask_battery(self._found[address])
                self._add(battery_readings(number, sample))
            except Exception as error:
                self._report(address, f"found, but could not be read ({error!r})")
            else:
                self._report(address, None)

    async def run(self) -> None:
        while True:
            started = time.monotonic()
            try:
                await self.cycle()
            except Exception as error:
                log.warning("Bluetooth is not working, will retry: %s", error)
            await asyncio.sleep(max(5, CYCLE_SECONDS - (time.monotonic() - started)))


async def find(seconds: float = 20) -> None:
    """List nearby controllers and batteries, for filling in config.toml."""
    controllers: dict[str, str] = {}
    batteries: dict[str, str] = {}

    def seen(device: BLEDevice, advertisement: AdvertisementData) -> None:
        name = advertisement.local_name or device.name or ""
        if is_controller(advertisement.manufacturer_data.get(VICTRON_ID)):
            controllers[device.address] = name or controllers.get(device.address, "")
        elif name.startswith(BATTERY_NAMES):
            batteries[device.address] = name

    print(f"Listening for {seconds:.0f} seconds...")
    async with BleakScanner(seen):
        await asyncio.sleep(seconds)
    for title, devices, hint in (
        ("Solar controllers", controllers, "Turn on Instant Readout in VictronConnect."),
        ("Batteries", batteries, "Close the battery app on every phone, then try again."),
    ):
        print(f"\n{title}: {len(devices) or 'none found. ' + hint}")
        for address, name in sorted(devices.items(), key=lambda item: item[1]):
            print(f"  {address}  {name}")
