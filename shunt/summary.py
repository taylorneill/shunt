"""Turns raw readings into what the dashboard shows: totals, forecasts, series."""

from .config import Config
from .metrics import AIR_TEMP, BOX_TEMP, FAN_ON, expected
from .store import Store

HOUR = 3600
DAY = 86400
MIN_FORECAST_HOURS = 6
# An hourly change this large in the wrong direction is a refill or a pump-out.
SERVICE_LITRES = 10
# Run time uses recent average power, so a fridge switching on does not swing it.
RUN_TIME_MINUTES = 30
IDLE_WATTS = 5


def total(values: list[float | None]) -> float | None:
    """The sum, or None if any part is missing: a partial total would mislead."""
    return None if not values or None in values else sum(values)


def mean(values: list[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def add_series(series: list[list[float | None]]) -> list[float | None]:
    return [total(list(values)) for values in zip(*series)]


def litres_per_day(levels: list[float | None], direction: int) -> float | None:
    """Average flow from hourly tank totals, leaving out refills and pump-outs.

    direction is -1 for a tank that drains (fresh) and +1 for one that fills (grey).
    """
    changes = [
        (after - before) * direction
        for before, after in zip(levels, levels[1:])
        if before is not None and after is not None
    ]
    normal = [change for change in changes if change > -SERVICE_LITRES]
    if len(normal) < MIN_FORECAST_HOURS:
        return None
    return max(0.0, sum(normal) / len(normal) * 24)


class Summary:
    def __init__(self, config: Config, store: Store, source):
        self.config, self.store = config, store
        self.simulated, self.kinds = source.simulated, source.kinds

    def _names(self, kind: str, reading: str, items: list[str]) -> list[str]:
        return [f"{kind}.{i}.{reading}" for i in range(1, len(items) + 1)]

    def _water(self, kind: str, labels: list[str], values: dict, now: float) -> dict:
        names = self._names(kind, "litres", labels)
        capacity = self.config.equipment.tote_litres
        levels = [values[name] for name in names]
        litres = total(levels)
        hourly = self.store.averages(names, int(now) - DAY, HOUR, 24)
        rate = litres_per_day(add_series(list(hourly.values())), -1 if kind == "fresh" else 1)
        days = None
        if litres is not None and rate is not None and rate >= 1:
            room = litres if kind == "fresh" else capacity * len(names) - litres
            days = max(0.0, room) / rate
        return {
            "litres": litres,
            "capacity": capacity * len(names),
            "pct": None if litres is None else 100 * litres / (capacity * len(names)),
            "per_day": rate,
            "days": days,
            "totes": [
                {"name": label, "litres": level, "capacity": capacity}
                for label, level in zip(labels, levels)
            ],
        }

    def _groups(self, batteries: list) -> list[list]:
        """Split into the groups that are wired in series."""
        n = self.config.equipment.batteries_in_series
        return [batteries[i : i + n] for i in range(0, len(batteries), n)]

    def _bank(self, packs: list[dict]) -> dict:
        """The batteries as one bank. Unknown if any battery is not reporting."""
        nominal = self.config.equipment.battery_volts
        full, left, volts = [], [], []
        for group in self._groups(packs):
            socs, sizes = [p["soc_pct"] for p in group], [p["capacity_ah"] for p in group]
            # In series, the group is empty as soon as its weakest battery is.
            size = None if None in sizes else min(sizes) * nominal * len(group)
            full.append(size)
            left.append(None if size is None or None in socs else size * min(socs) / 100)
            volts.append(total([p["volts"] for p in group]))
        full_wh, left_wh, sum_volts = total(full), total(left), total(volts)
        return {
            "soc_pct": None if left_wh is None or not full_wh else 100 * left_wh / full_wh,
            "left_wh": left_wh,
            "full_wh": full_wh,
            "volts": None if sum_volts is None else sum_volts / len(volts),
            "watts": total(
                [None if None in (p["volts"], p["amps"]) else p["volts"] * p["amps"] for p in packs]
            ),
        }

    def _air(self, temp: float | None, now: float) -> dict:
        """Outside temperature, with the range over the last day in 10-minute averages."""
        day = self.store.averages([AIR_TEMP], int(now) + 1 - DAY, 600, DAY // 600)[AIR_TEMP]
        known = [value for value in day if value is not None]
        return {
            "temp_c": temp,
            "low_c": min(known, default=None),
            "high_c": max(known, default=None),
        }

    def _run_time(self, bank: dict, now: float) -> dict:
        """Hours until the batteries are empty.

        While they drain, that is at the rate they are draining. Otherwise it is how
        long they would carry the camp's present use with no sun.
        """
        eq = self.config.equipment
        step, count = 300, RUN_TIME_MINUTES * 60 // 300
        volts, amps, solar = (
            list(self.store.averages(names, int(now) + 1 - step * count, step, count).values())
            for names in (
                self._names("battery", "volts", eq.batteries),
                self._names("battery", "amps", eq.batteries),
                self._names("solar", "watts", eq.controllers),
            )
        )
        flows = add_series(
            [
                [None if None in pair else pair[0] * pair[1] for pair in zip(*series)]
                for series in zip(volts, amps)
            ]
        )
        loads = [
            None if None in pair else pair[0] - pair[1] for pair in zip(add_series(solar), flows)
        ]

        unknown = {"hours_left": None, "without_sun": False}
        if bank["watts"] is None or bank["left_wh"] is None:
            return unknown
        draining = bank["watts"] < -IDLE_WATTS
        if draining:
            use = -mean(flows)
            if use <= IDLE_WATTS:  # it only just started draining
                use = -bank["watts"]
        else:
            use = mean(loads)
            if use is None or use <= IDLE_WATTS:
                return unknown
        return {"hours_left": bank["left_wh"] / use, "without_sun": not draining}

    def now(self, now: float) -> dict:
        eq = self.config.equipment
        latest = self.store.latest()
        names = expected(self.config, self.kinds)
        cutoff = now - self.config.stale_seconds
        values = {
            name: latest[name][1] if name in latest and latest[name][0] >= cutoff else None
            for name in names
        }
        missing: dict[str, str] = {}
        for name, label in names.items():
            if values[name] is None:
                missing[name.rsplit(".", 1)[0]] = label

        def devices(kind: str, labels: list[str], readings: list[str]) -> list[dict]:
            return [
                {"name": label} | {r: values[f"{kind}.{i}.{r}"] for r in readings}
                for i, label in enumerate(labels, 1)
            ]

        controllers = devices("solar", eq.controllers, ["watts", "today_wh"])
        packs = devices(
            "battery",
            eq.batteries,
            ["soc_pct", "health_pct", "capacity_ah", "temp_c", "volts", "amps"],
        )
        bank = self._bank(packs)
        return {
            "now": now,
            "camp": self.config.camp,
            "timezone": self.config.timezone,
            "simulated": self.simulated,
            "fresh": self._water("fresh", eq.fresh_totes, values, now) if "fresh" in self.kinds and eq.fresh_totes else None,
            "grey": self._water("grey", eq.grey_totes, values, now) if "grey" in self.kinds and eq.grey_totes else None,
            "solar": {
                "watts": total([c["watts"] for c in controllers]),
                "today_wh": total([c["today_wh"] for c in controllers]),
                "controllers": controllers,
            },
            "battery": bank | self._run_time(bank, now) | {"packs": packs},
            "box": {"temp_c": values[BOX_TEMP], "fan_on": values[FAN_ON]} if "box" in self.kinds else None,
            "air": self._air(values[AIR_TEMP], now) if "air" in self.kinds else None,
            "fridges": devices("fridge", eq.fridges, ["temp_c"]) if "fridge" in self.kinds else [],
            "limits": {
                "fan_on_c": self.config.fan.on_c,
                "fridge_high_c": self.config.alerts.fridge_high_c,
                "box_high_c": self.config.alerts.box_high_c,
            },
            "missing": missing,
        }

    def history(self, now: float, hours: int) -> dict:
        eq = self.config.equipment
        step = max(int(self.config.sample_seconds), hours * HOUR // 144)
        count = hours * HOUR // step
        start = int(now) - step * count

        def summed(kind: str, reading: str, labels: list[str]) -> list[float | None]:
            names = self._names(kind, reading, labels)
            return add_series(list(self.store.averages(names, start, step, count).values()))

        soc_names = self._names("battery", "soc_pct", eq.batteries)
        socs = self.store.averages(soc_names, start, step, count)
        weakest = [
            [None if None in at else min(at) for at in zip(*(socs[name] for name in group))]
            for group in self._groups(soc_names)
        ]
        temps = {}
        if "box" in self.kinds:
            temps[BOX_TEMP] = "Battery box"
        if "air" in self.kinds:
            temps[AIR_TEMP] = "Outside air"
        if "fridge" in self.kinds:
            temps |= zip(self._names("fridge", "temp_c", eq.fridges), eq.fridges)
        temp_series = self.store.averages(list(temps), start, step, count)
        water = [("fresh", "Fresh water", eq.fresh_totes), ("grey", "Grey water", eq.grey_totes)]
        return {
            "start": start,
            "step": step,
            "water": [
                {"name": name, "values": summed(kind, "litres", labels)}
                for kind, name, labels in water
                if kind in self.kinds and labels
            ],
            "solar": [{"name": "Solar power", "values": summed("solar", "watts", eq.controllers)}],
            "battery": [
                {
                    "name": "Battery charge",
                    "values": [None if v is None else v / len(weakest) for v in add_series(weakest)],
                }
            ],
            "temps": [{"name": label, "values": temp_series[name]} for name, label in temps.items()],
        }
