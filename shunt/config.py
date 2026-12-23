"""Settings, read from a TOML file. config.example.toml documents each one."""

import tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from zoneinfo import ZoneInfo


@dataclass
class Equipment:
    fresh_totes: list[str] = field(default_factory=lambda: ["Fresh 1", "Fresh 2"])
    grey_totes: list[str] = field(default_factory=lambda: ["Grey 1", "Grey 2"])
    tote_litres: float = 1000
    controllers: list[str] = field(default_factory=lambda: ["Solar 1", "Solar 2"])
    batteries: list[str] = field(
        default_factory=lambda: ["Battery 1", "Battery 2", "Battery 3", "Battery 4"]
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


@dataclass
class Config:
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

    def __post_init__(self) -> None:
        if self.fan.off_c >= self.fan.on_c:
            raise ValueError("fan.off_c must be below fan.on_c")
        if self.sample_seconds <= 0:
            raise ValueError("sample_seconds must be above zero")
        series = self.equipment.batteries_in_series
        if series < 1 or len(self.equipment.batteries) % series:
            raise ValueError("batteries must divide evenly into groups of batteries_in_series")
        self.tz = ZoneInfo(self.timezone)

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
