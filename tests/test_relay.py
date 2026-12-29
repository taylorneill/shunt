"""Runs the real relay client against a stand-in for the ESP32 on this computer.

The stand-in speaks ESPHome's protocol without encryption, and answers with the
messages recorded from real devices in test_bluetooth.py.
"""

import asyncio
import base64

import pytest
from aioesphomeapi import APIClient, api_pb2
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO
from aiobmsble import basebms

from shunt import bluetooth
from shunt.config import Bluetooth as Addresses
from shunt.config import Config
from shunt.config import Relay as Settings
from shunt.config import load_relay
from shunt.relay import Relay
from test_bluetooth import BATTERY, CONTROLLER, KEY

MESSAGE_NUMBERS = {cls: number for number, cls in MESSAGE_TYPE_TO_PROTO.items()}
CONTROLLER_MAC, BATTERY_MAC = 0xAA0000000001, 0xBB0000000001
RX_HANDLE, TX_HANDLE = 10, 12
# listens and connects, sends raw broadcasts, reports its scanning state
FEATURES = 1 | 2 | 4 | 32 | 64


def number_bytes(value):
    out = bytearray()
    while value > 127:
        out.append(value & 127 | 128)
        value >>= 7
    return bytes([*out, value])


async def read_number(reader):
    value = shift = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 127) << shift
        if byte < 128:
            return value
        shift += 7


def uuid(short):
    whole = int(f"0000{short}00001000800000805f9b34fb", 16)
    return [whole >> 64, whole & (1 << 64) - 1]


def broadcasts(controller=True):
    name = b"PQ-12100"
    heard = [(BATTERY_MAC, bytes([len(name) + 1, 9]) + name)]
    if controller:
        heard.append((CONTROLLER_MAC, bytes([len(CONTROLLER) + 3, 0xFF, 0xE1, 0x02]) + CONTROLLER))
    message = api_pb2.BluetoothLERawAdvertisementsResponse()
    for address, data in heard:
        message.advertisements.add(address=address, rssi=-60, data=data)
    return message


class FakeRelay:
    def __init__(self):
        self.on = self.controller_on = True
        self.connected = []
        self.writers = []
        self.tasks = []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_):
        for task in self.tasks:
            task.cancel()
        self.server.close()
        self.drop()

    def drop(self):
        for writer in self.writers:
            writer.close()
        self.writers.clear()

    def send(self, writer, message):
        data = message.SerializeToString()
        writer.write(b"\0" + number_bytes(len(data)) + number_bytes(MESSAGE_NUMBERS[type(message)]) + data)

    async def broadcast(self, writer):
        while not writer.is_closing():
            self.send(writer, broadcasts(self.controller_on))
            await asyncio.sleep(0.05)

    async def serve(self, reader, writer):
        if not self.on:
            return writer.close()
        self.writers.append(writer)
        try:
            while True:
                await reader.readexactly(1)
                length, number = await read_number(reader), await read_number(reader)
                message = MESSAGE_TYPE_TO_PROTO[number]()
                message.ParseFromString(await reader.readexactly(length))
                for answer in self.answers(message, writer):
                    self.send(writer, answer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    def answers(self, m, writer):
        p = api_pb2
        match type(m).__name__:
            case "HelloRequest":
                yield p.HelloResponse(api_version_major=1, api_version_minor=14, name="shunt-relay")
            case "AuthenticationRequest":
                yield p.AuthenticationResponse()
            case "PingRequest":
                yield p.PingResponse()
            case "DisconnectRequest":
                yield p.DisconnectResponse()
            case "DeviceInfoRequest":
                yield p.DeviceInfoResponse(
                    name="shunt-relay",
                    mac_address="CC:00:00:00:00:01",
                    esphome_version="2026.12.2",
                    bluetooth_proxy_feature_flags=FEATURES,
                )
            case "SubscribeBluetoothConnectionsFreeRequest":
                yield p.BluetoothConnectionsFreeResponse(free=3, limit=3)
            case "SubscribeBluetoothLEAdvertisementsRequest":
                yield p.BluetoothScannerStateResponse(state=2, mode=1, configured_mode=1)
                self.tasks.append(asyncio.create_task(self.broadcast(writer)))
            case "BluetoothDeviceRequest":
                # 1 is a disconnect; the others are ways to connect
                up = m.request_type != 1
                self.connected.append(up)
                yield p.BluetoothDeviceConnectionResponse(address=m.address, connected=up, mtu=200)
            case "BluetoothGATTGetServicesRequest":
                answer = p.BluetoothGATTGetServicesResponse(address=m.address)
                service = answer.services.add(uuid=uuid("ffe0"), handle=9)
                service.characteristics.add(uuid=uuid("ffe1"), handle=RX_HANDLE, properties=0x10)
                service.characteristics[0].descriptors.add(uuid=uuid("2902"), handle=11)
                service.characteristics.add(uuid=uuid("ffe2"), handle=TX_HANDLE, properties=0x0C)
                yield answer
                yield p.BluetoothGATTGetServicesDoneResponse(address=m.address)
            case "BluetoothGATTNotifyRequest":
                yield p.BluetoothGATTNotifyResponse(address=m.address, handle=m.handle)
            case "BluetoothGATTWriteDescriptorRequest":
                yield p.BluetoothGATTWriteResponse(address=m.address, handle=m.handle)
            case "BluetoothGATTWriteRequest":
                yield p.BluetoothGATTWriteResponse(address=m.address, handle=m.handle)
                yield p.BluetoothGATTNotifyDataResponse(address=m.address, handle=RX_HANDLE, data=BATTERY)


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(bluetooth, "LISTEN_SECONDS", 0.5)
    config = Config(data_dir=str(tmp_path))
    config.bluetooth = Addresses(
        controllers=[{"address": "AA:00:00:00:00:01", "key": KEY}],
        batteries=["BB:00:00:00:00:01"],
    )
    return bluetooth.Bluetooth(config)


async def connected(relay):
    async with asyncio.timeout(20):
        while not relay._manager.async_scanner_count():
            await asyncio.sleep(0.02)


def localhost():
    settings = Settings()  # checked when made, and this one has no key
    settings.address = "127.0.0.1"
    return settings


def through_fake_relay(monkeypatch, test):
    async def run():
        async with FakeRelay() as fake:
            monkeypatch.setattr(
                "bleak_esphome.connection_manager.APIClient",
                lambda **kwargs: APIClient(**kwargs | {"port": fake.port}),
            )
            async with Relay(localhost()) as relay:
                await connected(relay)
                await test(fake, relay)

    asyncio.run(run())


def test_reads_a_controller_and_a_battery(source, monkeypatch):
    async def test(fake, relay):
        await source.cycle(relay.listen)
        readings = source.step(0, 0)
        assert readings["battery.1.cell_8_volts"] == 3.317 and readings["solar.1.charge_state"] == 4
        assert readings.items() >= {
            "solar.1.watts": 19,
            "solar.1.today_wh": 30,
            "battery.1.soc_pct": 65,
            "battery.1.health_pct": 100,
            "battery.1.capacity_ah": 105,
            "battery.1.temp_c": 23,
            "battery.1.volts": 26.556,
            "battery.1.amps": -1.435,
        }.items()
        assert fake.connected[0] and not fake.connected[-1]  # it let go of the battery

    original = basebms.BleakClient
    through_fake_relay(monkeypatch, test)
    assert basebms.BleakClient is original


def test_every_second_of_listening_gives_a_reading(source, monkeypatch):
    async def test(_fake, relay):
        await relay.listen(source.on_advertisement, 2.5)
        assert len([batch for batch in source.inbox.take() if "solar.1.watts" in batch[1]]) == 3

    through_fake_relay(monkeypatch, test)


def test_steady_devices_stay_alive_and_silent_ones_do_not(source, monkeypatch):
    async def test(fake, relay):
        for _ in range(2):  # the same broadcast again is still a reading
            await source.cycle(relay.listen)
            assert "solar.1.watts" in source.step(0, 0)
        fake.controller_on = False
        await asyncio.sleep(0.1)
        await source.cycle(relay.listen)
        readings = source.step(0, 0)
        assert "solar.1.watts" not in readings and "battery.1.volts" in readings

    through_fake_relay(monkeypatch, test)


def test_lost_relay_is_reported_and_picked_up_again(source, monkeypatch):
    async def test(fake, relay):
        fake.on = False
        fake.drop()
        await asyncio.sleep(0.1)
        with pytest.raises(ConnectionError, match="no answer from the relay at 127.0.0.1"):
            await relay.listen(source.on_advertisement, 0)
        fake.on = True
        await connected(relay)
        await source.cycle(relay.listen)
        assert "battery.1.volts" in source.step(0, 0)

    through_fake_relay(monkeypatch, test)


def test_find_and_run_use_the_relay(source, monkeypatch, capsys):
    async def test(fake, _relay):
        await bluetooth.find(localhost(), 1)
        out = capsys.readouterr().out
        assert "through the relay" in out
        assert "AA:00:00:00:00:01" in out and "BB:00:00:00:00:01  PQ-12100" in out
        source._relay = localhost()
        running = asyncio.create_task(source.run())
        await asyncio.sleep(2)
        running.cancel()
        assert "solar.1.watts" in source.step(0, 0)

    through_fake_relay(monkeypatch, test)


def test_relay_settings(tmp_path):
    key = base64.b64encode(bytes(32)).decode()
    path = tmp_path / "config.toml"
    path.write_text(f'source = "real"\n[bluetooth.relay]\naddress = "r.local"\nkey = "{key}"\n')
    assert load_relay(path) == Settings("r.local", key)
    assert load_relay(None).address == ""
    for bad in ("", "abc", "not base64!", base64.b64encode(bytes(16)).decode()):
        with pytest.raises(ValueError, match="api_key"):
            Settings("r.local", bad)
