# Shunt

A dashboard that measures and manages consumable resources at a Burning Man
theme camp: fresh and grey water, solar power, batteries, and fridge and battery
box temperatures.

It runs on a small computer in camp, such as a Raspberry Pi. Phones on camp
Wi-Fi open it directly. The internet is only needed for phone alerts and for
viewing from outside camp, so the dashboard keeps working when the connection
drops.

**Status:** all readings are simulated. No hardware is connected yet.

## Run it

You need Python 3.12 or newer.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
python -m shunt
```

Open <http://localhost:8080>, or port 8080 at the computer's address from a
phone on the same network. The first start makes up three days of history.

To change names, equipment counts or alert limits, copy `config.example.toml` to
`config.toml` and edit it. Readings are kept in `data/`.

## Units

The page and alerts show litres with US gallons, and Celsius with Fahrenheit.
Chart axes, stored readings and `config.toml` are metric.

## Forecasts

"Days left" and "days until full" use the average flow over the last 24 hours,
leaving out refills and pump-outs. They appear after about 7 hours of readings.
If a tote stops reporting, its total and forecast are hidden, not guessed.

## Battery bank

Batteries wired in series run out together, so each series group counts as only
as full as its weakest battery. The bank's charge combines the parallel groups.
List series partners next to each other in `config.toml`.

## Phone alerts

Alerts go through [ntfy](https://ntfy.sh). Install its app, subscribe to a long,
random topic name, and put the same name in `ntfy_topic`. Anyone who knows the
name can read the alerts. Alerts raised while the internet is down are saved and
sent when it returns, with the time they happened.

## Viewing from outside camp

```sh
python -m shunt set-password
```

After a restart, Shunt also listens on port 8081, which always asks for that
password. Point a tunnel that provides HTTPS at port 8081. **Never expose port
8080 to the internet: it has no login.**

## Tests

```sh
pip install -e '.[dev]'
pytest
```

## Adding real sensors

A source is an object with a `step(ts, seconds)` method that returns readings
named as in `shunt/metrics.py`. Leave out any reading that failed, and the
dashboard shows that device as not reporting. `shunt/simulator.py` is the only
source so far.

The battery box fan will run from its own controller. Shunt will report whether
the fan is on, but the fan must not depend on Shunt.
