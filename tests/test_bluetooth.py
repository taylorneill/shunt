"""Uses messages recorded from real devices by the victron-ble and aiobmsble projects."""

import asyncio
from types import SimpleNamespace

import pytest
from aiobmsble.bms.redodo_bms import BMS
from bleak.backends.device import BLEDevice

from shunt import bluetooth
from shunt.bluetooth import Bluetooth
from shunt.config import Bluetooth as Addresses
from shunt.config import Config
from shunt.server import Monitor

KEY = "adeccb947395801a4dd45a2eaa44bf17"
CONTROLLER = bytes.fromhex("100242a0016207adceb37b605d7e0ee21b24df5c")
BATTERY = bytes.fromhex(
    "000065019355aa0046660000bc670000f50cf70cfc0cfb0cf80cf20cfa0cf50c"
    "0000000000000000000000000000000065faffff17001600feff00000000e91a"
    "0429000000000000000000000000000000000000000000000000410064000000"
    "030000005f010000a2"
)

CELLS = {
    f"battery.3.cell_{number}_volts": volts
    for number, volts in enumerate((3.317, 3.319, 3.324, 3.323, 3.32, 3.314, 3.322, 3.317), 1)
}


def addresses(key=KEY):
    return Addresses(
        controllers=[{"address": f"AA:0{i}", "key": key} for i in (1, 2)],
        batteries=[f"BB:0{i}" for i in range(1, 9)],
    )


@pytest.fixture
def config(tmp_path):
    return Config(source="real", data_dir=str(tmp_path), bluetooth=addresses())


def advertise(source, address, data=None):
    source.on_advertisement(
        BLEDevice(address, None, None),
        SimpleNamespace(manufacturer_data={0x02E1: data} if data else {}),
    )


def test_controller_broadcast_is_decoded(config):
    source = Bluetooth(config)
    advertise(source, "aa:02", CONTROLLER)
    assert source.step(0, 0) == {
        "solar.2.watts": 19,
        "solar.2.today_wh": 30,
        "solar.2.charge_state": 4,
        "solar.2.error_code": 0,
        "solar.2.battery_volts": 13.88,
        "solar.2.battery_amps": 1.4,
        "solar.2.load_amps": 0,
    }
    assert source.step(0, 0) == {}  # each reading is handed over once


def test_strangers_and_other_victron_messages_are_ignored(config):
    source = Bluetooth(config)
    advertise(source, "CC:01", CONTROLLER)
    advertise(source, "AA:01", b"\x02" + CONTROLLER[1:])
    advertise(source, "AA:01", b"")
    advertise(source, "AA:01", CONTROLLER[:6])
    assert source.step(0, 0) == {}


def test_wrong_key_is_reported_and_gives_no_readings(config, caplog):
    config.bluetooth = addresses(key="00" * 16)
    source = Bluetooth(config)
    with caplog.at_level("INFO"):
        advertise(source, "AA:01", CONTROLLER)
        advertise(source, "AA:01", CONTROLLER)
    assert source.step(0, 0) == {}
    assert caplog.text.count("wrong key") == 1


def test_battery_reply_is_decoded(monkeypatch):
    async def reply(self, _command):
        self._notification_handler(None, bytearray(BATTERY))

    async def nothing(self, *_args):
        pass

    monkeypatch.setattr("aiobmsble.basebms.BleakClient", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(BMS, "_await_msg", reply)
    monkeypatch.setattr(BMS, "_connect", nothing)
    monkeypatch.setattr(BMS, "disconnect", nothing)
    sample = asyncio.run(bluetooth.ask_battery(BLEDevice("BB:01", "PQ-12100", None)))
    assert bluetooth.battery_readings(3, sample) == CELLS | {
        "battery.3.soc_pct": 65,
        "battery.3.health_pct": 100,
        "battery.3.capacity_ah": 105,
        "battery.3.temp_c": 23,
        "battery.3.volts": 26.556,
        "battery.3.amps": -1.435,
        "battery.3.left_ah": 68.89,
        "battery.3.cycles": 3,
        "battery.3.problem_code": 0,
        "battery.3.balancing_cells": 0,
        "battery.3.heater_on": 0,
        "battery.3.temp_2_c": 22,
        "battery.3.temp_3_c": -2,
    }


def test_one_bad_battery_does_not_stop_the_others(config, monkeypatch):
    class Scanner:
        def __init__(self, callback):
            self.callback = callback

        async def __aenter__(self):
            for i in (1, 2, 4):  # battery 3 is out of range
                self.callback(BLEDevice(f"BB:0{i}", None, None), SimpleNamespace(manufacturer_data={}))

        async def __aexit__(self, *_):
            pass

    async def ask(device):
        if device.address == "BB:01":
            await asyncio.sleep(10)
        return {"battery_level": 50}

    monkeypatch.setattr(bluetooth, "BleakScanner", Scanner)
    monkeypatch.setattr(bluetooth, "LISTEN_SECONDS", 0)
    monkeypatch.setattr(bluetooth, "BATTERY_SECONDS", 0.05)
    monkeypatch.setattr(bluetooth, "ask_battery", ask)
    source = Bluetooth(config)
    asyncio.run(source.cycle())
    assert source.step(0, 0) == {"battery.2.soc_pct": 50, "battery.4.soc_pct": 50}


def test_interrupted_battery_is_released(monkeypatch):
    cancelled = []
    manager = SimpleNamespace(
        central_manager=SimpleNamespace(cancelPeripheralConnection_=cancelled.append)
    )

    async def hang(*_args):
        await asyncio.sleep(10)

    monkeypatch.setattr("aiobmsble.basebms.BleakClient", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(BMS, "_connect", hang)
    monkeypatch.setattr(BMS, "disconnect", hang)
    monkeypatch.setattr(bluetooth, "DISCONNECT_SECONDS", 0.01)
    monkeypatch.setattr(bluetooth.sys, "platform", "darwin")

    async def interrupt():
        async with asyncio.timeout(0.01):
            await bluetooth.ask_battery(BLEDevice("BB:01", "PQ-12100", ("battery", manager)))

    with pytest.raises(TimeoutError):
        asyncio.run(asyncio.wait_for(interrupt(), 2))
    assert cancelled == ["battery"]


def test_silent_batteries_do_not_make_the_controllers_look_stale(config):
    per_battery = bluetooth.BATTERY_SECONDS + bluetooth.DISCONNECT_SECONDS
    slowest = bluetooth.LISTEN_SECONDS + per_battery * len(config.equipment.batteries)
    assert slowest + config.sample_seconds < config.stale_seconds


def test_page_shows_only_what_bluetooth_covers(config):
    monitor = Monitor(config)
    advertise(monitor.source._parts[0], "AA:01", CONTROLLER)
    now = monitor.started + 1
    monitor.sample(now)
    state = monitor.summary.now(now)
    assert state["simulated"] is False
    assert state["fresh"] is state["grey"] is state["box"] is state["air"] is None
    assert state["fridges"] == []
    assert state["solar"]["controllers"][0]["watts"] == 19
    assert state["solar"]["watts"] is None  # the other controller is silent
    assert monitor.store.active_alerts() == {}  # too early to call it silent
    monitor.sample(now + config.stale_seconds)
    assert set(monitor.store.active_alerts()) >= {"missing.solar.2", "missing.battery.1"}
    history = monitor.summary.history(now, 24)
    assert history["water"] == history["temps"] == []
    # Everything is stored, but only the dashboard's readings go to its charts.
    monitor.store.summarize(config.tz)
    raw = monitor.store._db.execute("SELECT name, mean, count FROM daily JOIN metrics ON id = metric")
    assert ("solar.1.battery_volts", 13.88, 1) in raw.fetchall()
    assert "solar.1.battery_volts" not in monitor.store.latest()
    monitor.store.close()


@pytest.mark.parametrize(
    "ble, message",
    [
        (Addresses(), "one entry for each"),
        (addresses(key="xyz"), "32"),
        (Addresses(addresses().controllers, ["BB:01"] * 8), "twice"),
    ],
)
def test_bad_bluetooth_settings_are_explained(ble, message):
    with pytest.raises(ValueError, match=message):
        Config(source="real", bluetooth=ble)
