"""History, alerts and unsent notifications, in one SQLite file.

`raw` has every reading as it arrived and is never thinned out. `samples` has the
dashboard's readings every `sample_seconds`, for its charts and forecasts. `hourly`
and `daily` sum up `raw`, so that long periods are quick to read.
"""

import sqlite3
import threading
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HOUR = 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    metric TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS metrics (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS raw (  -- ts is in milliseconds here, and in seconds elsewhere
    metric INTEGER NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hourly (
    metric INTEGER NOT NULL, ts INTEGER NOT NULL,
    low REAL NOT NULL, mean REAL NOT NULL, high REAL NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY (metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS daily (  -- ts is midnight in camp
    metric INTEGER NOT NULL, ts INTEGER NOT NULL,
    low REAL NOT NULL, mean REAL NOT NULL, high REAL NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY (metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS unsummed (  -- hours with readings newer than their summary
    metric INTEGER NOT NULL, hour INTEGER NOT NULL, PRIMARY KEY (metric, hour)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, key TEXT NOT NULL, title TEXT NOT NULL,
    started INTEGER NOT NULL, cleared INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_alert ON alerts (key) WHERE cleared IS NULL;
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL, urgent INTEGER NOT NULL
);
"""

Batch = tuple[float, dict[str, float]]  # when, and the readings then


def _day(ts: int, tz: ZoneInfo) -> tuple[int, int]:
    """The start and end of the camp day that holds `ts`."""
    date = datetime.fromtimestamp(ts, tz).date()
    return tuple(
        int(datetime.combine(d, time(), tz).timestamp()) for d in (date, date + timedelta(days=1))
    )


class Store:
    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)
        self._adopt_samples()
        self._ids = dict(self._db.execute("SELECT name, id FROM metrics"))
        # SQLite fills `value` from the row that holds max(ts).
        self._latest = {
            metric: (ts, value)
            for metric, ts, value in self._db.execute(
                "SELECT metric, max(ts), value FROM samples GROUP BY metric"
            )
        }

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _adopt_samples(self) -> None:
        """Start `raw` off with the history of a file from before there was a `raw`."""
        if self._db.execute("SELECT 1 FROM metrics LIMIT 1").fetchone():
            return
        with self._db:
            self._db.execute("INSERT INTO metrics (name) SELECT DISTINCT metric FROM samples")
            self._db.execute(
                "INSERT INTO raw SELECT id, ts * 1000, value FROM samples"
                " JOIN metrics ON name = samples.metric"
            )
            self._db.execute(
                "INSERT INTO unsummed SELECT DISTINCT metric, ts / 3600000 * 3600 FROM raw"
            )

    def add(self, batches: list[Batch]) -> None:
        """Store readings both as they are and as the dashboard's samples."""
        self.record(batches, batches)

    def record(self, samples: list[Batch], raw: list[Batch]) -> None:
        rows = [(m, int(ts), v) for ts, readings in samples for m, v in readings.items()]
        with self._lock:
            with self._db:
                self._db.executemany("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)", rows)
                ids = self._add_raw(raw)
            self._ids = ids  # only once they are safely stored
            for metric, ts, value in rows:
                # Readings a controller held on to arrive after newer ones.
                if metric not in self._latest or ts >= self._latest[metric][0]:
                    self._latest[metric] = (ts, value)

    def _add_raw(self, batches: list[Batch]) -> dict[str, int]:
        if new := {m for _, readings in batches for m in readings} - self._ids.keys():
            self._db.executemany("INSERT OR IGNORE INTO metrics (name) VALUES (?)", [(m,) for m in new])
        ids = dict(self._db.execute("SELECT name, id FROM metrics")) if new else self._ids
        rows = [
            (ids[m], round(ts * 1000), v) for ts, readings in batches for m, v in readings.items()
        ]
        self._db.executemany("INSERT OR REPLACE INTO raw VALUES (?, ?, ?)", rows)
        self._db.executemany(
            "INSERT OR IGNORE INTO unsummed VALUES (?, ?)",
            {(metric, ts // 1000 // HOUR * HOUR) for metric, ts, _ in rows},
        )
        return ids

    def summarize(self, tz: ZoneInfo) -> None:
        """Bring `hourly` and `daily` up to date, also for readings that arrived late."""
        while self._summarize_some(tz):
            pass

    def _summarize_some(self, tz: ZoneInfo) -> bool:
        """Do a limited number of hours, so that storing readings never waits long."""
        with self._lock, self._db:
            hours = self._db.execute("SELECT metric, hour FROM unsummed LIMIT 500").fetchall()
            self._db.executemany(
                "INSERT OR REPLACE INTO hourly SELECT metric, ?2, min(value), avg(value),"
                " max(value), count(*) FROM raw"
                " WHERE metric = ?1 AND ts >= ?2 * 1000 AND ts < (?2 + 3600) * 1000",
                hours,
            )
            self._db.executemany("DELETE FROM unsummed WHERE metric = ? AND hour = ?", hours)
            days = {(metric, *_day(hour, tz)) for metric, hour in hours}
            self._db.executemany(
                "INSERT OR REPLACE INTO daily SELECT metric, ?2, min(low),"
                " sum(mean * count) / sum(count), max(high), sum(count) FROM hourly"
                " WHERE metric = ?1 AND ts >= ?2 AND ts < ?3",
                days,
            )
        return bool(hours)

    def latest(self) -> dict[str, tuple[int, float]]:
        return dict(self._latest)

    def averages(
        self, metrics: list[str], start: int, step: int, count: int
    ) -> dict[str, list[float | None]]:
        """Mean of each metric in `count` buckets of `step` seconds from `start`."""
        out: dict[str, list[float | None]] = {m: [None] * count for m in metrics}
        if step > HOUR:
            query = (
                "SELECT (ts - ?) / ?, sum(mean * count) / sum(count) FROM hourly"
                " WHERE metric = (SELECT id FROM metrics WHERE name = ?)"
                " AND ts >= ? AND ts < ? GROUP BY 1"
            )
        else:
            query = (
                "SELECT (ts - ?) / ?, avg(value) FROM samples"
                " WHERE metric = ? AND ts >= ? AND ts < ? GROUP BY 1"
            )
        with self._lock:
            for metric in metrics:
                for bucket, value in self._db.execute(
                    query,
                    (start, step, metric, start, start + step * count),
                ):
                    out[metric][bucket] = value
        return out

    def active_alerts(self) -> dict[str, dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT key, title, started FROM alerts WHERE cleared IS NULL ORDER BY started"
            ).fetchall()
        return {key: {"title": title, "started": started} for key, title, started in rows}

    def raise_alert(self, key: str, title: str, body: str, ts: float, notify: bool) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO alerts (key, title, started) VALUES (?, ?, ?)", (key, title, int(ts))
            )
            if notify:
                self._queue(ts, title, body, True)

    def clear_alert(self, key: str, title: str, body: str, ts: float, notify: bool) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE alerts SET cleared = ? WHERE key = ? AND cleared IS NULL", (int(ts), key)
            )
            if notify:
                self._queue(ts, title, body, False)

    def _queue(self, ts: float, title: str, body: str, urgent: bool) -> None:
        self._db.execute(
            "INSERT INTO outbox (ts, title, body, urgent) VALUES (?, ?, ?, ?)",
            (int(ts), title, body, urgent),
        )

    def unsent(self) -> list[tuple[int, int, str, str, bool]]:
        with self._lock:
            return self._db.execute(
                "SELECT id, ts, title, body, urgent FROM outbox ORDER BY id"
            ).fetchall()

    def mark_sent(self, message_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM outbox WHERE id = ?", (message_id,))
