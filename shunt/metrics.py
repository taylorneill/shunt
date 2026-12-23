"""Names of the readings.

A source returns a flat dict of these names to numbers. It leaves out anything
it could not read, and the dashboard then shows that item as not reporting.
"""

from .config import Config

BOX_TEMP = "box.1.temp_c"
FAN_ON = "box.1.fan_on"
AIR_TEMP = "air.1.temp_c"


KINDS = frozenset({"fresh", "grey", "solar", "battery", "fridge", "box", "air"})


def expected(config: Config, kinds: frozenset[str] = KINDS) -> dict[str, str]:
    """Every reading the given kinds of device should send, mapped to the device's name."""
    eq = config.equipment
    names = {}
    for kind, items, readings in (
        ("fresh", eq.fresh_totes, ["litres"]),
        ("grey", eq.grey_totes, ["litres"]),
        ("solar", eq.controllers, ["watts", "today_wh"]),
        (
            "battery",
            eq.batteries,
            ["soc_pct", "health_pct", "capacity_ah", "temp_c", "volts", "amps"],
        ),
        ("fridge", eq.fridges, ["temp_c"]),
        ("box", ["Battery box"], ["temp_c", "fan_on"]),
        ("air", ["Outside air"], ["temp_c"]),
    ):
        for number, label in enumerate(items if kind in kinds else [], 1):
            for reading in readings:
                names[f"{kind}.{number}.{reading}"] = label
    return names
