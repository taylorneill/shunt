"""Runs the real client against a stand-in controller on this computer, without encryption."""

import asyncio
import base64
import math

import pytest
from aioesphomeapi import APIClient, api_pb2

from shunt import boards
from shunt.boards import Boards, litres
from shunt.camp import Camp
from shunt.config import Boards as Settings
from shunt.config import Config, Equipment, Tote
from shunt.metrics import KINDS
from test_bluetooth import addresses
from test_relay import FakeRelay

KEY = base64.b64encode(bytes(32)).decode()
TOTES = {"fresh": Tote(110, 10), "grey": Tote(100, 20)}


class FakeBoard(FakeRelay):
    """Has the named sensors, plus a fan, and sends what is in `values` on request."""

    def __init__(self, **values):
        super().__init__()
        self.values = {name.replace("_", " "): value for name, value in values.items()}

    def states(self, names):
        for key, name in enumerate(self.values, 1):
            value = self.values[name]
            if name not in names:
                continue
            if name == "Fan":
                yield api_pb2.BinarySensorStateResponse(key=key, state=value)
            else:
                yield api_pb2.SensorStateResponse(
                    key=key, state=value or 0, missing_state=value is None
                )

    def push(self, *names):
        for writer in self.writers:
            for state in self.states(names):
                self.send(writer, state)

    def answers(self, m, writer):
        match type(m).__name__:
            case "ListEntitiesRequest":
                for key, name in enumerate(self.values, 1):
                    kind = "BinarySensor" if name == "Fan" else "Sensor"
                    yield getattr(api_pb2, f"ListEntities{kind}Response")(key=key, name=name)
                yield api_pb2.ListEntitiesDoneResponse()
            case "SubscribeStatesRequest":
                yield from self.states(self.values)
            case _:
                yield from super().answers(m, writer)


def run_with(monkeypatch, fake, settings, test):
    async def until(source, name):
        async with asyncio.timeout(20):
            seen = {}
            while name not in seen:
                await asyncio.sleep(0.02)
                seen |= source.step(0, 0)
            return seen

    async def run():
        async with fake:
            monkeypatch.setattr(
                boards,
                "APIClient",
                lambda address, _port, *args, **kwargs: APIClient(
                    address, fake.port, *args, noise_psk=None
                ),
            )
            source = Boards(Config(boards=settings))
            running = asyncio.create_task(source.run())
            try:
                await test(source, lambda name: until(source, name))
            finally:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)

    asyncio.run(run())


def test_battery_box(monkeypatch):
    fake = FakeBoard(
        Box_temperature=24.5, Fan=True, Fridge_temperature=math.nan, Outside_air_temperature=None
    )

    async def test(source, until):
        # The failed fridge probe and the air probe with no reading yet are left out.
        assert await until("box.1.fan_on") == {"box.1.temp_c": 24.5, "box.1.fan_on": 1}
        # The fan is only sent on a change, yet stays known while readings arrive.
        fake.push("Box temperature")
        assert (await until("box.1.temp_c"))["box.1.fan_on"] == 1
        # It comes back by itself after a restart.
        fake.values |= {"Fan": False, "Fridge temperature": 4, "Outside air temperature": 30}
        fake.drop()
        assert await until("air.1.temp_c") == {
            "box.1.temp_c": 24.5,
            "box.1.fan_on": 0,
            "fridge.1.temp_c": 4,
            "air.1.temp_c": 30,
        }

    run_with(monkeypatch, fake, Settings(KEY, box="127.0.0.1"), test)


def test_water(monkeypatch):
    fake = FakeBoard(Fresh_distance=35.0, Grey_distance=60.0)

    async def test(source, until):
        assert await until("grey.1.litres") == {"fresh.1.litres": 750, "grey.1.litres": 500}

    run_with(monkeypatch, fake, Settings(KEY, water="127.0.0.1", **TOTES), test)


def test_litres():
    tote = Tote(empty_cm=110, full_cm=10)
    assert litres(5, tote, 1000) == 1000
    assert litres(112, tote, 1000) == 0
    assert litres(121, tote, 1000) is None  # no tote is that deep


def test_camp_covers_what_is_connected():
    def kinds(**boards):
        return Camp(Config(source="real", bluetooth=addresses(), boards=Settings(KEY, **boards))).kinds

    assert kinds() == {"solar", "battery"}
    assert kinds(box="b") == {"solar", "battery", "box", "fridge", "air"}
    assert kinds(box="b", water="w", **TOTES) == KINDS


def test_bad_settings_are_explained():
    with pytest.raises(ValueError, match="api_key"):
        Settings(box="b")
    with pytest.raises(ValueError, match="boards.fresh"):
        Settings(KEY, water="w")
    with pytest.raises(ValueError, match="boards.grey"):
        Settings(KEY, water="w", fresh=TOTES["fresh"], grey=Tote(10, 100))
    for boards_, equipment in (
        (Settings(KEY, box="b"), Equipment(fridges=[])),
        (Settings(KEY, water="w", **TOTES), Equipment(fresh_totes=["A", "B"])),
    ):
        with pytest.raises(ValueError, match="equipment"):
            Config(source="real", bluetooth=addresses(), boards=boards_, equipment=equipment)
