"""A nightly copy of the database onto another disk."""

import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .config import Config

log = logging.getLogger(__name__)


def is_due(config: Config, now: float) -> bool:
    """Whether today's copy is still to be made. One missed at night is made later."""
    if not config.backup.folder:
        return False
    today = datetime.fromtimestamp(now, config.tz)
    return today.hour >= config.backup.hour and not _path(config, today).exists()


def _path(config: Config, day: datetime) -> Path:
    return Path(config.backup.folder) / f"{config.database.stem}-{day:%Y-%m-%d}.db"


def back_up(config: Config, now: float) -> Path:
    """Copy the database, check the copy, then remove copies past the number to keep."""
    folder = Path(config.backup.folder)
    # Not created here: a missing folder usually means the drive is unplugged, and
    # making it would put the backup on the very disk it should protect against.
    if not folder.is_dir():
        raise OSError(f"{folder} is not there. Is the drive plugged in?")
    if folder.stat().st_dev == config.database.parent.stat().st_dev:
        log.warning("The backup folder %s is on the same disk as the readings", folder)
    path = _path(config, datetime.fromtimestamp(now, config.tz))
    part = path.with_suffix(".part")
    part.unlink(missing_ok=True)
    try:
        # Its own connection, so readings are still stored while this runs.
        with closing(sqlite3.connect(config.database)) as source, closing(sqlite3.connect(part)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode = DELETE")  # keeps the copy in one file
            if (result := copy.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
                raise OSError(f"the copy is damaged: {result}")
        with open(part, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)
    pattern = re.compile(re.escape(config.database.stem) + r"-\d{4}-\d\d-\d\d\.db")
    copies = sorted(p for p in folder.iterdir() if pattern.fullmatch(p.name))
    for old in copies[: -config.backup.keep]:
        old.unlink()
    return path
