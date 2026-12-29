"""Runs the real client against a stand-in controller on this computer, without encryption."""

import asyncio
import base64
import json
import math
import time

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
        self.kept = []  # (when, values) as history.h keeps them
        self.asked = []
        self.drop_after_pages = None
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
                if self.kept:
                    action = api_pb2.ListEntitiesServicesResponse(name="history", key=99)
                    for name in ("after", "max_age"):
                        action.args.add(name=name, type=api_pb2.SERVICE_ARG_TYPE_INT)
                    yield action
                yield api_pb2.ListEntitiesDoneResponse()
            case "ExecuteServiceRequest":
                after, max_age = (arg.int_ for arg in m.args)
                self.asked.append((after, max_age))
                if self.drop_after_pages == len(self.asked) - 1:
                    self.drop_after_pages = None
                    return self.drop()
                ages = [(i, round((time.time() - ts) * 1000), v) for i, (ts, v) in enumerate(self.kept)]
                rows = [[i, age, *v] for i, age, v in ages if i > after and age // 1000 <= max_age]
                page = {"names": [n for n in self.values if n != "Unkept"], "rows": rows[:50]}
                yield api_pb2.ExecuteServiceResponse(
                    call_id=m.call_id, success=True, response_data=json.dumps(page).encode()
                )
            case "SubscribeStatesRequest":
                yield from self.states(self.values)
            case _:
                yield from super().answers(m, writer)


def run_with(monkeypatch, fake, settings, test, latest={}):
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
            source = Boards(Config(boards=settings), latest)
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
        assert await until("grey.1.litres") == {
            "fresh.1.distance_cm": 35,
            "fresh.1.litres": 750,
            "grey.1.distance_cm": 60,
            "grey.1.litres": 500,
        }

    run_with(monkeypatch, fake, Settings(KEY, water="127.0.0.1", **TOTES), test)


def test_kept_readings_fill_an_outage(monkeypatch):
    now = time.time()
    fake = FakeBoard(Box_temperature=24.5, Fan=False)
    # 2 hours of rows, of which Shunt already has the first hour.
    fake.kept = [(now - 7200 + 30 * i, [20 + i / 100, i % 2]) for i in range(240)]
    fake.kept[200][1][0] = None
    monkeypatch.setattr(boards, "ANSWER_SECONDS", 1)
    fake.drop_after_pages = 1  # the connection fails after the first page

    async def test(source, until):
        live = await until("box.1.fan_on")
        assert live == {"box.1.temp_c": 24.5, "box.1.fan_on": 0}  # old ones never pass for new
        late = [(ts, readings) for ts, readings, late in source.inbox.take() if late]
        temps = [(round(ts - now), r["box.1.temp_c"]) for ts, r in late if "box.1.temp_c" in r]
        expected = [(30 * i - 7200, 20 + i / 100) for i in range(121, 240) if i != 200]
        assert [t for _, t in temps] == [t for _, t in expected]
        assert all(abs(a - b) <= 1 for (a, _), (b, _) in zip(temps, expected))
        assert sum("box.1.fan_on" in r for _, r in late) == 119
        assert fake.asked[0][1] == pytest.approx(3584, abs=2)
        assert len({age for _, age in fake.asked[2:]}) == 1  # rows close together all come
        assert fake.asked[2][1] < 2200  # it carried on where it was cut off

    run_with(monkeypatch, fake, Settings(KEY, box="127.0.0.1"), test, {"box.1.temp_c": (now - 3585, 21)})


def test_unreadable_kept_readings_do_not_stop_new_ones(monkeypatch):
    fake = FakeBoard(Fresh_distance=35.0, Grey_distance=60.0)
    fake.kept = [(time.time(), ["nonsense", 1])]

    async def test(source, until):
        assert (await until("grey.1.litres"))["grey.1.litres"] == 500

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
