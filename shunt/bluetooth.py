"""Reads the solar controllers and batteries over Bluetooth.

Victron controllers broadcast their readings, encrypted with a key shown in the
VictronConnect app, so they only need listening to. Power Queen batteries must be
connected to and asked. Many Bluetooth adapters do not listen and connect well at
the same time, so this alternates: listen for a while, then ask each battery.

The Bluetooth radio is this computer's own, or a relay's (see relay.py).
"""

import asyncio
import logging
import sys
import time
from contextlib import nullcontext, suppress

from aiobmsble import BMSConfig, BMSSample
from aiobmsble.bms.redodo_bms import BMS
from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from victron_ble.devices import SolarCharger, detect_device_type
from victron_ble.exceptions import AdvertisementKeyMismatchError

from .config import Config
from .config import Relay as RelaySettings
from .inbox import Inbox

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
    state, error = parsed.get_charge_state(), parsed.get_charger_error()
    values = {
        "watts": parsed.get_solar_power(),
        "today_wh": parsed.get_yield_today(),
        # Victron's own numbers, such as 3 bulk, 4 absorption, 5 float; error 0 is none.
        "charge_state": None if state is None else state.value,
        "error_code": None if error is None else error.value,
        "battery_volts": parsed.get_battery_voltage(),
        "battery_amps": parsed.get_battery_charging_current(),
        "load_amps": parsed.get_external_device_load(),
    }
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
        "left_ah": sample.get("cycle_charge"),
        "cycles": sample.get("cycles"),
        "problem_code": sample.get("problem_code"),
        "balancing_cells": sample.get("balancer"),  # one bit per cell
        "heater_on": sample.get("heater"),
    }
    values |= {f"cell_{n}_volts": v for n, v in enumerate(sample.get("cell_voltages", []), 1)}
    values |= {f"temp_{n}_c": t.value for n, t in enumerate(temperatures[1:], 2)}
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


async def listen(callback, seconds: float) -> None:
    async with BleakScanner(callback):
        await asyncio.sleep(seconds)


def open_relay(settings: RelaySettings):
    """A context that gives a Relay, or None when there is none to use."""
    if not settings.address:
        return nullcontext()
    from .relay import Relay  # only load it if it is used

    return Relay(settings)


class Bluetooth:
    simulated = False
    kinds = frozenset({"solar", "battery"})

    def __init__(self, config: Config):
        ble = config.bluetooth
        self._relay = ble.relay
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
        self.inbox = Inbox()

    def step(self, _ts: float, _seconds: float) -> dict[str, float]:
        """Hand over the readings that arrived since the last call."""
        return self.inbox.step()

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
            self.inbox.add(controller_readings(number, charger, data))
        except AdvertisementKeyMismatchError:
            self._report(address, "wrong key, copy it again from VictronConnect")
        except Exception as error:
            self._report(address, f"could not understand its broadcast ({error!r})")
        else:
            self._report(address, None)

    async def cycle(self, listen=listen) -> None:
        self._found.clear()
        await listen(self.on_advertisement, LISTEN_SECONDS)
        for address, number in self._batteries.items():
            if address not in self._found:
                self._report(address, "not found, check it is on, in range and not open in its app")
                continue
            try:
                async with asyncio.timeout(BATTERY_SECONDS):
                    sample = await ask_battery(self._found[address])
                self.inbox.add(battery_readings(number, sample))
            except Exception as error:
                self._report(address, f"found, but could not be read ({error!r})")
            else:
                self._report(address, None)

    async def run(self) -> None:
        async with open_relay(self._relay) as relay:
            fault = None
            while True:
                started = time.monotonic()
                try:
                    await self.cycle(relay.listen if relay else listen)
                    fault = None
                except Exception as error:
                    if fault != str(error):  # say it once, not on every try
                        fault = str(error)
                        log.warning("Bluetooth is not working, will keep trying: %s", error)
                await asyncio.sleep(max(5, CYCLE_SECONDS - (time.monotonic() - started)))


async def find(settings: RelaySettings, seconds: float = 20) -> None:
    """List nearby controllers and batteries, for filling in config.toml."""
    controllers: dict[str, str] = {}
    batteries: dict[str, str] = {}

    def seen(device: BLEDevice, advertisement: AdvertisementData) -> None:
        name = advertisement.local_name or device.name or ""
        if is_controller(advertisement.manufacturer_data.get(VICTRON_ID)):
            controllers[device.address] = name or controllers.get(device.address, "")
        elif name.startswith(BATTERY_NAMES):
            batteries[device.address] = name

    print(f"Listening for {seconds:.0f} seconds{' through the relay' if settings.address else ''}...")
    async with open_relay(settings) as relay:
        await (relay.listen if relay else listen)(seen, seconds)
    for title, devices, hint in (
        ("Solar controllers", controllers, "Turn on Instant Readout in VictronConnect."),
        ("Batteries", batteries, "Close the battery app on every phone, then try again."),
    ):
        print(f"\n{title}: {len(devices) or 'none found. ' + hint}")
        for address, name in sorted(devices.items(), key=lambda item: item[1]):
            print(f"  {address}  {name}")
