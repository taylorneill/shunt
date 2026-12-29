"""Writes the stored readings to a CSV or Parquet file, one row per reading."""

import csv
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from itertools import batched
from pathlib import Path

from .config import Config

SUMMARY = ["low", "mean", "high", "count"]
# Columns after the time and the reading's name, and the milliseconds in one unit of ts.
TABLES = {"raw": (["value"], 1), "hourly": (SUMMARY, 1000), "daily": (SUMMARY, 1000)}


def export(config: Config, path: Path, table: str, since: float) -> int:
    """Write everything in `table` from `since` on. Returns the number of rows."""
    columns, unit = TABLES[table]
    if not config.database.exists():
        raise OSError(f"There are no readings yet at {config.database}")
    write = {".csv": _csv, ".parquet": _parquet}.get(path.suffix.lower())
    if not write:
        raise ValueError("The file name must end in .csv or .parquet")
    uri = config.database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute(
            f"SELECT ts * {unit}, name, {', '.join(columns)} FROM {table}"
            f" JOIN metrics ON metrics.id = {table}.metric WHERE ts >= ? ORDER BY name, ts",
            (int(since * 1000 / unit),),
        )
        return write(config, path, columns, rows)


def _csv(config: Config, path: Path, columns: list[str], rows: Iterator[tuple]) -> int:
    count = 0
    with open(path, "w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["time", "unix", "reading", *columns])
        for ms, *rest in rows:
            local = datetime.fromtimestamp(ms / 1000, config.tz)
            # Camp time in a form spreadsheets read; `unix` has no doubt about the zone.
            out.writerow([f"{local:%Y-%m-%d %H:%M:%S}", ms / 1000, *rest])
            count += 1
    return count


def _parquet(config: Config, path: Path, columns: list[str], rows: Iterator[tuple]) -> int:
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        raise ValueError("Parquet needs one more package: pip install pyarrow") from None
    schema = pa.schema(
        [("time", pa.timestamp("ms", tz=config.timezone)), ("reading", pa.string())]
        + [(name, pa.int64() if name == "count" else pa.float64()) for name in columns]
    )
    count = 0
    with pq.ParquetWriter(path, schema) as out:
        for batch in batched(rows, 100_000):
            arrays = [pa.array(values, field.type) for values, field in zip(zip(*batch), schema)]
            out.write_batch(pa.record_batch(arrays, schema=schema))
            count += len(batch)
    return count
