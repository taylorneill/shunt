"""Decides when to raise and clear alerts, and sends them to phones.

Notifications go into the database first and leave it only once sent, so alerts
raised during an internet or power cut still arrive afterwards.
"""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

import aiohttp

from .config import Config
from .store import Store

log = logging.getLogger(__name__)
LATE_SECONDS = 600
LITRES_PER_US_GALLON = 3.785411784


@dataclass
class Check:
    key: str
    title: str
    body: str
    # True: over the limit. False: safely back. None: in between or unknown, so
    # an active alert stays and no new one starts.
    bad: bool | None
    minutes: float = 0


def _high(value: float | None, limit: float, margin: float) -> bool | None:
    if value is None:
        return None
    return True if value > limit else False if value < limit - margin else None


def _low(value: float | None, limit: float, margin: float) -> bool | None:
    return None if value is None else _high(-value, -limit, margin)


def _either(first: bool | None, second: bool | None) -> bool | None:
    if first or second:
        return True
    return None if first is None else first


def _water_check(tank: dict, level_bad: bool | None, days: float) -> bool | None:
    # With no forecast (no use, or too little history) the level alone decides.
    if tank["days"] is None:
        return level_bad
    soon = _low(tank["days"], days, days * 0.25)
    if soon is None and level_bad is False:
        return None
    return _either(level_bad, soon)


def checks(config: Config, state: dict) -> Iterator[Check]:
    a = config.alerts
    if fresh := state["fresh"]:
        yield Check(
            "fresh_low",
            "Fresh water is low",
            _describe(fresh, "left"),
            _water_check(fresh, _low(fresh["pct"], a.fresh_low_pct, 5), a.water_days),
        )
    if grey := state["grey"]:
        yield Check(
            "grey_high",
            "Grey water is nearly full",
            _describe(grey, "until full"),
            _water_check(grey, _high(grey["pct"], a.grey_high_pct, 5), a.water_days),
        )
    soc = state["battery"]["soc_pct"]
    yield Check(
        "battery_low",
        "Batteries are low",
        f"{_number(soc)}% charge left.",
        _low(soc, a.battery_low_pct, 5),
    )
    for i, fridge in enumerate(state["fridges"], 1):
        yield Check(
            f"fridge_warm.{i}",
            f"{fridge['name']} is too warm",
            f"{_temperature(fridge['temp_c'])}.",
            _high(fridge["temp_c"], a.fridge_high_c, 0.5),
            a.fridge_minutes,
        )
    if box := state["box"]:
        fan = {None: "unknown", 0: "off"}.get(box["fan_on"], "on")
        yield Check(
            "box_hot",
            "Battery box is too hot",
            f"{_temperature(box['temp_c'])}. Fan is {fan}.",
            _high(box["temp_c"], a.box_high_c, 2),
            a.box_minutes,
        )


def _number(value: float | None, digits: int = 0) -> str:
    return "?" if value is None else f"{value:,.{digits}f}"


def _temperature(celsius: float | None) -> str:
    fahrenheit = None if celsius is None else celsius * 1.8 + 32
    return f"{_number(celsius, 1)}°C ({_number(fahrenheit, 1)}°F)"


def _gallons(litres: float | None) -> str:
    return _number(None if litres is None else litres / LITRES_PER_US_GALLON)


def _describe(tank: dict, ending: str) -> str:
    text = (
        f"{_number(tank['litres'])} of {_number(tank['capacity'])} L"
        f" ({_gallons(tank['litres'])} of {_gallons(tank['capacity'])} gal)."
    )
    if tank["days"] is not None:
        text += f" About {tank['days']:.1f} days {ending}."
    return text


class AlertEngine:
    def __init__(self, config: Config, store: Store, simulated: bool):
        self.config, self.store = config, store
        self.prefix = "[Simulated] " if simulated else ""
        self.notify = bool(config.alerts.ntfy_topic)
        self._bad_since: dict[str, float] = {}

    def update(self, state: dict, now: float, backup_ok: bool | None = None) -> None:
        active = self.store.active_alerts()
        found = list(checks(self.config, state))
        missing = state["missing"]
        for device, label in missing.items():
            title = f"{label} stopped reporting"
            found.append(Check(f"missing.{device}", title, "Check its power and connection.", True))
        if self.config.backup.folder:
            body = f"Check the drive at {self.config.backup.folder}."
            found.append(Check("backup", "The nightly backup failed", body, None if backup_ok is None else not backup_ok))
        # Devices that report again, or were removed from the settings.
        for key in active.keys() - {check.key for check in found}:
            found.append(Check(key, active[key]["title"], "No longer a problem.", False))
        for check in found:
            if check.bad:
                since = self._bad_since.setdefault(check.key, now)
                if check.key not in active and now - since >= check.minutes * 60:
                    title = self.prefix + check.title
                    self.store.raise_alert(check.key, title, check.body, now, self.notify)
            else:
                self._bad_since.pop(check.key, None)
                if check.bad is False and check.key in active:
                    title = "Resolved: " + active[check.key]["title"]
                    self.store.clear_alert(check.key, title, check.body, now, self.notify)

    async def send_pending(self, session: aiohttp.ClientSession, now: float) -> None:
        """Send queued notifications in order, stopping at the first failure."""
        if not self.notify:
            return
        a = self.config.alerts
        for message_id, ts, title, body, urgent in self.store.unsent():
            if now - ts > LATE_SECONDS:
                when = datetime.fromtimestamp(ts, self.config.tz)
                body += f" (Sent late. This happened {when:%a %H:%M}.)"
            message = {
                "topic": a.ntfy_topic,
                "title": title,
                "message": body,
                "priority": 4 if urgent else 3,
            }
            try:
                async with session.post(
                    a.ntfy_url, json=message, timeout=aiohttp.ClientTimeout(total=15)
                ) as response:
                    response.raise_for_status()
            except (aiohttp.ClientError, TimeoutError) as error:
                log.warning("Could not send alert, will retry: %s", error)
                return
            self.store.mark_sent(message_id)
