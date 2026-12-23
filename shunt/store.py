"""History, alerts and unsent notifications, in one SQLite file."""

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    metric TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (metric, ts)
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


class Store:
    def __init__(self, path: str | Path):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)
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

    def add(self, batches: list[tuple[float, dict[str, float]]]) -> None:
        rows = [(m, int(ts), v) for ts, readings in batches for m, v in readings.items()]
        with self._lock, self._db:
            self._db.executemany("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)", rows)
        for metric, ts, value in rows:
            self._latest[metric] = (ts, value)

    def latest(self) -> dict[str, tuple[int, float]]:
        return dict(self._latest)

    def averages(
        self, metrics: list[str], start: int, step: int, count: int
    ) -> dict[str, list[float | None]]:
        """Mean of each metric in `count` buckets of `step` seconds from `start`."""
        out: dict[str, list[float | None]] = {m: [None] * count for m in metrics}
        with self._lock:
            for metric in metrics:
                for bucket, value in self._db.execute(
                    "SELECT (ts - ?) / ?, avg(value) FROM samples"
                    " WHERE metric = ? AND ts >= ? AND ts < ? GROUP BY 1",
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
