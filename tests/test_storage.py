"""What is kept: every reading, its summaries, the backups and the exports."""

import csv
import sqlite3
from datetime import datetime

import pytest

from shunt import backup
from shunt.config import Backup, Config
from shunt.export import export
from shunt.server import Monitor
from shunt.store import Store

NOW = 1_788_000_000
TEMP = "box.1.temp_c"


@pytest.fixture
def config(tmp_path):
    drive = tmp_path / "drive"
    drive.mkdir()
    return Config(data_dir=str(tmp_path), backup=Backup(folder=str(drive)))


@pytest.fixture
def store(config):
    store = Store(config.database)
    yield store
    store.close()


def rows(store, table):
    return store._db.execute(f"SELECT ts, low, mean, high, count FROM {table} ORDER BY ts").fetchall()


class Device:
    """Hands over three readings between two samples, one of them kept from before."""

    simulated = False

    def step(self, *_):
        return {TEMP: 30, "battery.1.cycles": 7}

    def take(self):
        return [
            (NOW - 7200, {TEMP: 10}, True),
            (NOW - 20.5, {TEMP: 29}, False),
            (NOW - 10.25, {TEMP: 30, "battery.1.cycles": 7}, False),
        ]


def test_everything_is_stored_and_late_readings_reach_the_charts(config):
    monitor = Monitor(config)
    monitor.source = Device()
    record = monitor.store.record

    def full_disk(*_):
        raise sqlite3.OperationalError("database or disk is full")

    monitor.store.record = full_disk
    with pytest.raises(sqlite3.OperationalError):
        monitor.sample(NOW)
    monitor.store.record = record
    monitor.source.take = lambda: []
    monitor.sample(NOW + 30)  # nothing was lost
    db = monitor.store._db
    raw = db.execute("SELECT name, ts, value FROM raw JOIN metrics ON id = metric ORDER BY name, ts")
    assert raw.fetchall() == [
        ("battery.1.cycles", NOW * 1000 - 10250, 7),
        (TEMP, (NOW - 7200) * 1000, 10),
        (TEMP, NOW * 1000 - 20500, 29),
        (TEMP, NOW * 1000 - 10250, 30),
    ]
    assert monitor.store.latest() == {TEMP: (NOW + 30, 30)}
    values = monitor.summary.history(NOW + 60, 24)["temps"][0]["values"]
    assert [v for v in values if v is not None] == [10, 30]
    monitor.store.close()


def test_summaries_follow_late_readings(config, store):
    day = int(datetime(2026, 8, 30, tzinfo=config.tz).timestamp())
    store.add([(day + 60, {TEMP: 10}), (day + 120, {TEMP: 20}), (day + 7200, {TEMP: 45})])
    store.add([(day - 60, {TEMP: 1})])  # the day before, in camp time
    store.summarize(config.tz)
    assert rows(store, "hourly") == [(day - 3600, 1, 1, 1, 1), (day, 10, 15, 20, 2), (day + 7200, 45, 45, 45, 1)]
    assert rows(store, "daily") == [(day - 86400, 1, 1, 1, 1), (day, 10, 25, 45, 3)]
    store.add([(day + 180, {TEMP: 0})])
    store.summarize(config.tz)
    assert rows(store, "hourly")[1] == (day, 0, 10, 20, 3)
    assert rows(store, "daily")[1] == (day, 0, 18.75, 45, 4)


def test_30_days_come_from_the_summaries(config):
    monitor = Monitor(config)
    monitor.store.add([(NOW - d * 86400, {TEMP: 20 + d}) for d in range(29, 0, -1)])
    monitor.store.summarize(config.tz)
    monitor.store._db.execute("DELETE FROM samples")
    values = monitor.summary.history(NOW, 720)["temps"][0]["values"]
    assert [v for v in values if v is not None] == [20 + d for d in range(29, 0, -1)]
    monitor.store.close()


def test_history_from_an_older_version_is_taken_over(config, tmp_path):
    with sqlite3.connect(config.database) as db:
        db.execute(
            "CREATE TABLE samples (metric TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,"
            " PRIMARY KEY (metric, ts)) WITHOUT ROWID"
        )
        db.execute("INSERT INTO samples VALUES (?, ?, 21)", (TEMP, NOW))
    for _ in range(2):  # only once
        store = Store(config.database)
        store.summarize(config.tz)
        assert store._db.execute("SELECT ts, value FROM raw").fetchall() == [(NOW * 1000, 21)]
        assert len(rows(store, "daily")) == 1
        store.close()


def at(config, day, hour):
    return datetime(2026, 8, day, hour, tzinfo=config.tz).timestamp()


def test_nightly_backup(config, store, tmp_path):
    store.add([(NOW, {TEMP: 21})])
    config.backup.keep = 2
    other = tmp_path / "drive" / "photos.db"
    other.write_text("not ours")
    assert not backup.is_due(config, at(config, 27, 3))
    for day in (27, 28, 29):
        assert backup.is_due(config, at(config, day, 5))
        path = backup.back_up(config, at(config, day, 5))
        assert not backup.is_due(config, at(config, day, 6))
    assert sorted(p.name for p in path.parent.iterdir()) == [
        "photos.db",
        "simulated-2026-08-28.db",
        "simulated-2026-08-29.db",
    ]
    copy = Store(path)
    assert copy.latest() == {TEMP: (NOW, 21)}
    copy.close()


def test_a_missing_drive_raises_an_alert_until_it_is_back(config, tmp_path):
    monitor = Monitor(config)
    drive = tmp_path / "drive"
    drive.rmdir()

    def alerts(now):
        monitor.back_up(now)
        monitor.sample(now)
        return "backup" in monitor.store.active_alerts()

    now = at(config, 27, 5)
    assert alerts(now)
    assert not drive.exists()
    drive.mkdir()
    assert not alerts(now + 600)
    monitor.store.close()


def test_backup_is_off_without_a_folder():
    assert not backup.is_due(Config(), NOW)


def test_csv_export(config, store, tmp_path):
    store.add([(NOW - 86400, {TEMP: 1}), (NOW, {TEMP: 21.5, "air.1.temp_c": 30})])
    store.summarize(config.tz)
    path = tmp_path / "out.csv"
    assert export(config, path, "raw", NOW - 60) == 2
    with open(path, newline="") as f:
        assert list(csv.reader(f)) == [
            ["time", "unix", "reading", "value"],
            ["2026-08-29 03:40:00", f"{NOW}.0", "air.1.temp_c", "30.0"],
            ["2026-08-29 03:40:00", f"{NOW}.0", TEMP, "21.5"],
        ]
    assert export(config, path, "daily", 0) == 3
    with pytest.raises(ValueError, match="csv or .parquet"):
        export(config, tmp_path / "out.xlsx", "raw", 0)


def test_parquet_export(config, store, tmp_path):
    pq = pytest.importorskip("pyarrow.parquet")
    store.add([(NOW, {TEMP: 21.5})])
    store.summarize(config.tz)
    assert export(config, tmp_path / "out.parquet", "hourly", 0) == 1
    (row,) = pq.read_table(tmp_path / "out.parquet").to_pylist()
    assert (row["reading"], row["mean"], row["count"]) == (TEMP, 21.5, 1)
    assert row["time"].timestamp() == NOW // 3600 * 3600
