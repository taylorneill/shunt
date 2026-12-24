import asyncio
import time
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from shunt.alerts import AlertEngine, checks
from shunt.auth import Auth, set_password
from shunt.config import Config, Equipment, load
from shunt.metrics import expected
from shunt.server import Monitor, make_app
from shunt.simulator import Simulator
from shunt.store import Store
from shunt.summary import litres_per_day

NOW = 1_788_000_000
PASSWORD = "dust storm 2027"


@pytest.fixture
def config(tmp_path):
    return Config(data_dir=str(tmp_path))


@pytest.fixture
def monitor(config):
    monitor = Monitor(config)
    yield monitor
    monitor.store.close()


# Settings


def test_example_config_matches_the_defaults():
    assert load(Path(__file__).parent.parent / "config.example.toml") == Config()


def test_a_misspelled_setting_is_reported(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[fan]\non_celsius = 25\n")
    with pytest.raises(ValueError, match="fan.on_celsius"):
        load(path)


# Simulator


def test_simulator_reports_every_expected_reading(config):
    assert set(Simulator(config).step(NOW, 30)) == set(expected(config))


def test_fan_starts_at_25_and_stops_at_23(config):
    sim = Simulator(config)
    seen = set()
    for minute in range(2 * 1440):
        before = sim.fan
        sim.step(NOW + minute * 60, 60)
        if sim.fan != before:
            seen.add(sim.fan)
            assert sim.box >= 25 if sim.fan else sim.box <= 23
    assert seen == {True, False}


# Forecasts


def test_rate_ignores_a_refill():
    levels = [500 - 5 * h for h in range(12)]
    levels += [levels[-1] + 1000 - 5 * h for h in range(12)]
    assert litres_per_day(levels, -1) == pytest.approx(120)


def test_rate_ignores_a_pump_out_of_grey_water():
    assert litres_per_day([700 + 4 * h for h in range(12)] + [4 * h for h in range(12)], 1) == pytest.approx(96)


def test_no_forecast_without_enough_history():
    assert litres_per_day([None] * 20 + [500, 495, 490, 485], -1) is None


def test_days_left_from_stored_readings(monitor):
    monitor.config.equipment.fresh_totes = ["A", "B"]
    monitor.store.add(
        [
            (NOW - s, {"fresh.1.litres": 200 + s / 360, "fresh.2.litres": 100})
            for s in range(86400, -1, -300)
        ]
    )
    fresh = monitor.summary.now(NOW)["fresh"]
    assert fresh["litres"] == 300
    assert fresh["per_day"] == pytest.approx(240, rel=0.01)
    assert fresh["days"] == pytest.approx(1.25, rel=0.01)


def test_a_silent_tote_makes_the_total_unknown(monitor):
    monitor.config.equipment.fresh_totes = ["A", "B"]
    monitor.store.add([(NOW - 3600, {"fresh.1.litres": 900}), (NOW, {"fresh.2.litres": 500})])
    state = monitor.summary.now(NOW)
    assert state["fresh"]["litres"] is None
    assert state["fresh"]["days"] is None
    assert "fresh.1" in state["missing"] and "fresh.2" not in state["missing"]


# Battery bank


def bank(monitor, **changes):
    values = {}
    for i in range(1, 9):
        pack = {"soc_pct": 80, "capacity_ah": 100, "volts": 13, "amps": -5}
        values |= {f"battery.{i}.{name}": value for name, value in pack.items()}
    values |= {k.replace("__", "."): v for k, v in changes.items()}
    monitor.store.add([(NOW, {k: v for k, v in values.items() if v is not None})])
    return monitor.summary.now(NOW)["battery"]


def test_eight_batteries_make_a_24_volt_bank(monitor):
    state = bank(monitor)
    assert state["volts"] == 26
    assert state["full_wh"] == pytest.approx(10240)
    assert state["soc_pct"] == pytest.approx(80)
    assert state["watts"] == -520


def test_a_weak_battery_limits_only_its_own_pair(monitor):
    state = bank(monitor, battery__2__soc_pct=20)
    assert state["soc_pct"] == pytest.approx(65)
    history = monitor.summary.history(NOW + 60, 24)["battery"][0]["values"]
    assert [v for v in history if v is not None] == [pytest.approx(65)]


def test_a_silent_battery_makes_the_bank_unknown(monitor):
    state = bank(monitor, battery__3__soc_pct=None)
    assert state["soc_pct"] is None and state["left_wh"] is None


def power_history(monitor, amps, solar, minutes=30):
    """Steady readings from 8 full batteries: 10,240 Wh stored, 104 W per amp."""
    batches = []
    for minute in range(minutes, -1, -1):
        values = {"solar.1.watts": solar / 2, "solar.2.watts": solar / 2}
        for i in range(1, 9):
            pack = {"soc_pct": 100, "capacity_ah": 100, "volts": 13, "amps": amps}
            values |= {f"battery.{i}.{name}": value for name, value in pack.items()}
        batches.append((NOW - minute * 60, values))
    monitor.store.add(batches)


def run_time(monitor):
    state = monitor.summary.now(NOW)["battery"]
    return state["hours_left"], state["without_sun"]


def test_run_time_while_draining_uses_the_drain(monitor):
    power_history(monitor, amps=-5, solar=100)
    assert monitor.summary.now(NOW)["battery"]["watts"] == -520
    assert run_time(monitor) == (pytest.approx(10240 / 520), False)


def test_run_time_while_charging_is_the_camp_load_without_sun(monitor):
    power_history(monitor, amps=5, solar=720)  # 520 W charging, so the camp uses 200 W
    assert run_time(monitor) == (pytest.approx(10240 / 200), True)


def test_run_time_smooths_a_short_burst_of_use(monitor):
    power_history(monitor, amps=-1, solar=0)
    power_history(monitor, amps=-10, solar=0, minutes=0)
    assert run_time(monitor)[0] > 10240 / 300


def test_run_time_when_draining_has_only_just_begun(monitor):
    power_history(monitor, amps=5, solar=720)
    power_history(monitor, amps=-2, solar=0, minutes=0)
    assert run_time(monitor) == (pytest.approx(10240 / 208), False)


def test_no_run_time_without_readings_or_use(monitor):
    assert run_time(monitor) == (None, False)
    power_history(monitor, amps=0, solar=0)
    assert run_time(monitor) == (None, False)


def test_series_groups_must_be_complete():
    with pytest.raises(ValueError, match="batteries_in_series"):
        Config(equipment=Equipment(batteries=["A", "B", "C"]))


# History


def test_outside_air_shows_the_range_of_the_last_day(monitor):
    monitor.store.add(
        [(NOW - 90000, {"air.1.temp_c": -5})]  # more than a day ago
        + [(NOW - hours * 3600, {"air.1.temp_c": temp}) for hours, temp in ((20, 8), (9, 36), (0, 21))]
    )
    assert monitor.summary.now(NOW)["air"] == {"temp_c": 21, "low_c": 8, "high_c": 36}


def test_history_survives_a_restart(config):
    first = Monitor(config)
    first.backfill(NOW)
    level = first.store.latest()["grey.1.litres"][1]
    first.store.close()
    second = Monitor(config)
    second.backfill(NOW + 600)
    assert second.store.latest()["grey.1.litres"][1] == pytest.approx(level, abs=20)
    history = second.summary.history(NOW + 600, 24)
    assert None not in history["water"][0]["values"]
    second.store.close()


def test_gaps_in_history_stay_empty(monitor):
    monitor.store.add([(NOW - 7200, {"box.1.temp_c": 20}), (NOW - 60, {"box.1.temp_c": 22})])
    values = monitor.summary.history(NOW, 24)["temps"][0]["values"]
    assert [v for v in values if v is not None] == [20, 22]


# Alerts


def reading(config, **changes):
    values = Simulator(config).step(NOW, 0)
    return values | {k.replace("__", "."): v for k, v in changes.items()}


def test_alert_waits_then_raises_once_then_clears(config):
    monitor = Monitor(config)

    def at(minute, temp):
        now = NOW + minute * 60
        monitor.store.add([(now, reading(config, fridge__1__temp_c=temp))])
        monitor.alerts.update(monitor.summary.now(now), now)
        return "fridge_warm.1" in monitor.store.active_alerts()

    assert not at(0, 8)
    assert not at(29, 8)
    assert at(30, 8)
    assert at(31, 8)
    assert at(32, 4.8)  # just under the limit is not yet safe
    assert not at(33, 3)
    assert not at(34, 8)
    monitor.store.close()


def test_alert_text_has_metric_and_imperial(monitor, config):
    values = reading(
        config, fresh__1__litres=189.2705892, fridge__1__temp_c=10
    )
    monitor.store.add([(NOW, values)])
    bodies = {c.key: c.body for c in checks(config, monitor.summary.now(NOW))}
    assert bodies["fresh_low"] == "189 of 1,000 L (50 of 264 gal)."
    assert bodies["fridge_warm.1"] == "10.0°C (50.0°F)."


def test_silent_device_raises_an_alert_and_recovers(config):
    monitor = Monitor(config)
    values = reading(config)
    monitor.store.add([(NOW, values)])
    later = NOW + 600
    monitor.store.add([(later, {k: v for k, v in values.items() if not k.startswith("battery.1.")})])
    monitor.alerts.update(monitor.summary.now(later), later)
    assert "missing.battery.1" in monitor.store.active_alerts()
    monitor.store.add([(later, values)])
    monitor.alerts.update(monitor.summary.now(later), later)
    assert "missing.battery.1" not in monitor.store.active_alerts()
    monitor.store.close()


def test_alerts_wait_out_an_internet_outage(config, tmp_path):
    async def run():
        received, online = [], False

        async def ntfy(request):
            if not online:
                return web.Response(status=503)
            received.append(await request.json())
            return web.Response()

        app = web.Application()
        app.router.add_post("/", ntfy)
        async with TestServer(app) as server:
            config.alerts.ntfy_topic = "camp"
            config.alerts.ntfy_url = str(server.make_url("/"))
            store = Store(tmp_path / "alerts.db")
            engine = AlertEngine(config, store, simulated=False)
            store.raise_alert("a", "First", "One.", NOW, True)
            store.clear_alert("a", "Second", "Two.", NOW + 60, True)
            async with TestClient(server) as client:
                await engine.send_pending(client.session, NOW + 90)
                assert received == [] and len(store.unsent()) == 2
                store.close()

                store = Store(tmp_path / "alerts.db")  # the Pi restarts
                engine = AlertEngine(config, store, simulated=False)
                online = True
                await engine.send_pending(client.session, NOW + 7200)
                assert [m["title"] for m in received] == ["First", "Second"]
                assert "Sent late" in received[0]["message"]
                assert store.unsent() == []
                store.close()

    asyncio.run(run())


# Web


def test_camp_view_is_open_and_outside_view_needs_the_password(monitor, tmp_path):
    set_password(tmp_path / "password", PASSWORD)
    monitor.backfill(time.time())

    async def run():
        async with TestClient(TestServer(make_app(monitor))) as camp:
            assert (await camp.get("/api/state")).status == 200
            assert (await camp.get("/api/history?hours=24")).status == 200
            assert (await camp.get("/api/history?hours=9999")).status == 400

        auth = Auth(tmp_path / "password", failure_delay=0)
        async with TestClient(TestServer(make_app(monitor, auth))) as outside:
            for path in ("/", "/app.js", "/api/state", "/api/history"):
                response = await outside.get(path, allow_redirects=False)
                assert response.status in (303, 401), path
            await outside.post("/login", data={"password": "wrong"})
            assert (await outside.get("/api/state")).status == 401
            await outside.post("/login", data={"password": PASSWORD})
            assert (await outside.get("/api/state")).status == 200

    asyncio.run(run())


def test_forged_expired_and_old_sessions_are_refused(tmp_path, monkeypatch):
    path = tmp_path / "password"
    set_password(path, PASSWORD)
    auth = Auth(path)
    cookie = auth.new_session()
    assert auth.valid_session(cookie)
    expires, signature = cookie.split(".")
    for bad in (None, "", "x", f"{int(expires) + 1}.{signature}", f"{expires}.é"):
        assert not auth.valid_session(bad)
    set_password(path, PASSWORD + "!")
    assert not Auth(path).valid_session(cookie)
    monkeypatch.setattr(time, "time", lambda: int(expires) + 1)
    assert not auth.valid_session(cookie)


def test_short_password_is_refused(tmp_path):
    with pytest.raises(ValueError):
        set_password(tmp_path / "password", "short")
