"""A made-up camp, so the dashboard can be used before any hardware exists."""

import math
import random
from datetime import datetime

from .config import Config
from .metrics import AIR_TEMP, BOX_TEMP, FAN_ON, KINDS

FRESH_LITRES_PER_DAY = 150
GREY_SHARE = 0.6  # the rest is drunk, spilled or evaporates
PANEL_WATTS = 560


def outside_c(hour: float) -> float:
    return 22 + 13 * math.cos((hour - 16) / 24 * 2 * math.pi)


def water_weight(hour: float) -> float:
    """How busy the taps are, averaging about 1 over a day."""
    meals = sum(math.exp(-(((hour - peak) / 1.3) ** 2)) for peak in (9, 13.5, 18.5))
    return 0.35 + 2.25 * meals


class Simulator:
    simulated = True
    kinds = KINDS

    def __init__(self, config: Config, previous: dict[str, float] | None = None):
        self.config = config
        self.random = random.Random(1)
        eq, old = config.equipment, previous or {}
        cap = eq.tote_litres
        n = len(eq.fresh_totes)
        self.fresh = [
            old.get(f"fresh.{i + 1}.litres", cap * (0.95 if i == n - 1 else 0.6)) for i in range(n)
        ]
        self.grey = [
            old.get(f"grey.{i + 1}.litres", cap * (0.7 if i == 0 else 0.02))
            for i in range(len(eq.grey_totes))
        ]
        self.today_wh = [
            old.get(f"solar.{i + 1}.today_wh", 0.0) for i in range(len(eq.controllers))
        ]
        self.soc = [
            old.get(f"battery.{i + 1}.soc_pct", 70.0) for i in range(len(eq.batteries))
        ]
        self.box = old.get(BOX_TEMP, 20.0)
        self.fan = bool(old.get(FAN_ON, 0))
        self.fridge = [
            old.get(f"fridge.{i + 1}.temp_c", 3.0) for i in range(len(eq.fridges))
        ]
        self.day = None

    def step(self, ts: float, seconds: float) -> dict[str, float]:
        """Advance the camp by `seconds`, ending at `ts`, and read every sensor."""
        now = datetime.fromtimestamp(ts, self.config.tz)
        hour = now.hour + now.minute / 60 + now.second / 3600
        hours = seconds / 3600
        self._water(hour, hours)
        watts, amps = self._power(now.date(), hour, hours)
        self._temperatures(hour, hours)
        return self._read(hour, watts, amps)

    def _water(self, hour: float, hours: float) -> None:
        cap = self.config.equipment.tote_litres
        used = FRESH_LITRES_PER_DAY / 24 * hours * water_weight(hour) * self.random.uniform(0.5, 1.5)
        # The water truck comes when fresh is nearly gone or grey nearly full.
        if sum(self.fresh) < 0.08 * cap * len(self.fresh):
            self.fresh = [cap * 0.97] * len(self.fresh)
        if sum(self.grey) > 0.94 * cap * len(self.grey):
            self.grey = [cap * 0.02] * len(self.grey)
        left = used
        for i, level in enumerate(self.fresh):
            taken = min(level, left)
            self.fresh[i] -= taken
            left -= taken
        drained = (used - left) * GREY_SHARE
        for i, level in enumerate(self.grey):
            added = min(cap * 0.97 - level, drained)
            if added > 0:
                self.grey[i] += added
                drained -= added

    def _power(self, day, hour: float, hours: float) -> tuple[list[float], float]:
        if self.day != day:
            if self.day is not None:
                self.today_wh = [0.0] * len(self.today_wh)
            self.day = day
        sun = max(0.0, math.sin(math.pi * (hour - 6) / 13)) if 6 < hour < 19 else 0.0
        watts = [
            PANEL_WATTS * sun**1.3 * self.random.uniform(0.9, 1.0) * (1 - 0.06 * i)
            for i in range(len(self.today_wh))
        ]
        load = 170 + (150 if hour >= 18 else 0) + self.random.uniform(-15, 15)
        if self.soc and min(self.soc) >= 99.5 and sum(watts) > load:
            # Full batteries: the controllers throttle back to match the load.
            watts = [w * load / sum(watts) for w in watts]
        net = sum(watts) - load
        for i, w in enumerate(watts):
            self.today_wh[i] += w * hours
        eq = self.config.equipment
        # Series batteries share one current; parallel groups split it.
        groups = max(1, len(self.soc) // eq.batteries_in_series)
        amps = net / (eq.battery_volts * eq.batteries_in_series) / groups
        self.soc = [
            min(100.0, max(5.0, soc + amps * hours / eq.battery_ah * 100)) for soc in self.soc
        ]
        return watts, amps

    def _temperatures(self, hour: float, hours: float) -> None:
        target = outside_c(hour) + (2 if self.fan else 7)
        self.box += (target - self.box) * (1 - math.exp(-hours))
        if self.box >= self.config.fan.on_c:
            self.fan = True
        elif self.box <= self.config.fan.off_c:
            self.fan = False
        for i in range(len(self.fridge)):
            target = 2.6 + 0.05 * max(0, outside_c(hour) - 20) + 0.3 * i
            self.fridge[i] += (target - self.fridge[i]) * (1 - math.exp(-hours * 2))

    def _read(self, hour: float, watts: list[float], amps: float) -> dict[str, float]:
        noise = self.random.gauss
        cap = self.config.equipment.tote_litres
        out = {BOX_TEMP: self.box + noise(0, 0.1), FAN_ON: float(self.fan)}
        out[AIR_TEMP] = outside_c(hour) + noise(0, 0.2)
        for kind, levels in (("fresh", self.fresh), ("grey", self.grey)):
            for i, level in enumerate(levels, 1):
                out[f"{kind}.{i}.litres"] = min(cap, max(0.0, level + noise(0, 1)))
        for i, w in enumerate(watts, 1):
            out[f"solar.{i}.watts"] = w
            out[f"solar.{i}.today_wh"] = self.today_wh[i - 1]
        for i, soc in enumerate(self.soc, 1):
            out[f"battery.{i}.soc_pct"] = soc
            out[f"battery.{i}.health_pct"] = 100.0 - i
            out[f"battery.{i}.capacity_ah"] = self.config.equipment.battery_ah * (100 - i) / 100
            out[f"battery.{i}.temp_c"] = self.box + 1.5 + noise(0, 0.1)
            out[f"battery.{i}.volts"] = 12.6 + soc / 100 * 0.8 + amps * 0.004
            out[f"battery.{i}.amps"] = amps
        for i, temp in enumerate(self.fridge, 1):
            out[f"fridge.{i}.temp_c"] = temp + noise(0, 0.15)
        return {name: round(value, 3) for name, value in out.items()}
