"""Settings, read from a TOML file. config.example.toml documents each one."""

import base64
import binascii
import re
import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass
class Equipment:
    fresh_totes: list[str] = field(default_factory=lambda: ["Fresh"])
    grey_totes: list[str] = field(default_factory=lambda: ["Grey"])
    tote_litres: float = 1000
    controllers: list[str] = field(default_factory=lambda: ["Solar 1", "Solar 2"])
    batteries: list[str] = field(
        default_factory=lambda: [f"Battery {n}" for n in range(1, 9)]
    )
    batteries_in_series: int = 2
    battery_volts: float = 12.8
    battery_ah: float = 100
    fridges: list[str] = field(default_factory=lambda: ["Fridge"])


@dataclass
class Fan:
    on_c: float = 25.0
    off_c: float = 23.0


@dataclass
class Alerts:
    fresh_low_pct: float = 20
    grey_high_pct: float = 80
    water_days: float = 1.0
    battery_low_pct: float = 30
    fridge_high_c: float = 5.0
    fridge_minutes: float = 30
    box_high_c: float = 45.0
    box_minutes: float = 10
    ntfy_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""


def _check_key(where: str, key: str) -> None:
    try:
        valid = len(base64.b64decode(key, validate=True)) == 32
    except binascii.Error:
        valid = False
    if not valid:
        raise ValueError(f"{where}: the key must be the boards' api_key, 44 characters ending in =")


@dataclass
class Relay:
    address: str = ""
    key: str = ""

    def __post_init__(self) -> None:
        if self.address:
            _check_key("bluetooth.relay", self.key)


@dataclass
class Tote:
    empty_cm: float = 0
    full_cm: float = 0


@dataclass
class Boards:
    key: str = ""
    box: str = ""
    water: str = ""
    fresh: Tote = field(default_factory=Tote)
    grey: Tote = field(default_factory=Tote)

    def __post_init__(self) -> None:
        if self.box or self.water:
            _check_key("boards", self.key)
        for name in ("fresh", "grey") if self.water else ():
            tote = getattr(self, name)
            if not 3 <= tote.full_cm < tote.empty_cm:
                raise ValueError(
                    f"boards.{name}: set empty_cm and full_cm to the distances from the sensor to"
                    " the water, with full_cm the smaller and at least 3"
                )


@dataclass
class Bluetooth:
    controllers: list[dict[str, str]] = field(default_factory=list)
    batteries: list[str] = field(default_factory=list)
    relay: Relay = field(default_factory=Relay)


@dataclass
class Backup:
    folder: str = ""
    hour: int = 4
    keep: int = 7

    def __post_init__(self) -> None:
        if not 0 <= self.hour <= 23:
            raise ValueError("backup.hour must be 0 to 23")
        if self.keep < 1:
            raise ValueError("backup.keep must be at least 1")


@dataclass
class Config:
    source: str = "simulator"
    camp: str = "Camp"
    timezone: str = "America/Los_Angeles"
    data_dir: str = "data"
    sample_seconds: float = 30
    local_host: str = "0.0.0.0"
    local_port: int = 8080
    remote_host: str = "127.0.0.1"
    remote_port: int = 8081
    equipment: Equipment = field(default_factory=Equipment)
    fan: Fan = field(default_factory=Fan)
    alerts: Alerts = field(default_factory=Alerts)
    bluetooth: Bluetooth = field(default_factory=Bluetooth)
    boards: Boards = field(default_factory=Boards)
    backup: Backup = field(default_factory=Backup)

    def __post_init__(self) -> None:
        if self.fan.off_c >= self.fan.on_c:
            raise ValueError("fan.off_c must be below fan.on_c")
        if self.sample_seconds <= 0:
            raise ValueError("sample_seconds must be above zero")
        series = self.equipment.batteries_in_series
        if series < 1 or len(self.equipment.batteries) % series:
            raise ValueError("batteries must divide evenly into groups of batteries_in_series")
        if self.source not in ("simulator", "real"):
            raise ValueError('source must be "simulator" or "real"')
        if self.source == "real":
            self._check_bluetooth()
            self._check_boards()
        self.tz = ZoneInfo(self.timezone)

    def _check_bluetooth(self) -> None:
        ble, eq = self.bluetooth, self.equipment
        for kind in ("controllers", "batteries"):
            if len(getattr(ble, kind)) != len(getattr(eq, kind)):
                raise ValueError(f"bluetooth.{kind} needs one entry for each of equipment.{kind}")
        for name, entry in zip(eq.controllers, ble.controllers):
            if set(entry) != {"address", "key"}:
                raise ValueError(f"bluetooth.controllers: {name} needs an address and a key")
            if not re.fullmatch("[0-9a-fA-F]{32}", entry["key"]):
                raise ValueError(f"bluetooth.controllers: the key for {name} must be 32 letters a-f and digits")
        addresses = [c["address"].lower() for c in ble.controllers] + [a.lower() for a in ble.batteries]
        if len(set(addresses)) != len(addresses):
            raise ValueError("bluetooth: the same address is listed twice")

    def _check_boards(self) -> None:
        eq, boards = self.equipment, self.boards
        if boards.box and len(eq.fridges) != 1:
            raise ValueError("boards.box reads one fridge, so equipment.fridges needs one name")
        if boards.water and (len(eq.fresh_totes), len(eq.grey_totes)) != (1, 1):
            raise ValueError("boards.water reads one fresh and one grey tote, so equipment needs one of each")

    @property
    def database(self) -> Path:
        # Separate files, so made-up and real readings can never mix.
        name = "simulated.db" if self.source == "simulator" else "readings.db"
        return Path(self.data_dir) / name

    @property
    def stale_seconds(self) -> float:
        """A reading older than this is treated as missing."""
        return max(180, self.sample_seconds * 5)


def _build(cls, data: dict, where: str = ""):
    known = {f.name: f for f in fields(cls)}
    if unknown := set(data) - set(known):
        raise ValueError(f"Unknown setting: {where}{sorted(unknown)[0]}")
    values = {}
    for name, value in data.items():
        kind = known[name].type
        values[name] = _build(kind, value, f"{name}.") if is_dataclass(kind) else value
    return cls(**values)


def load(path: str | Path | None) -> Config:
    if path is None:
        return Config()
    with open(path, "rb") as f:
        return _build(Config, tomllib.load(f))


def load_relay(path: str | Path | None) -> Relay:
    """Only the relay's settings, so devices can be found before the rest is filled in."""
    if path is None:
        return Relay()
    with open(path, "rb") as f:
        return _build(Relay, tomllib.load(f).get("bluetooth", {}).get("relay", {}), "bluetooth.relay.")
