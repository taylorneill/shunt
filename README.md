# Shunt

A dashboard that measures and manages consumable resources at a Burning Man
theme camp: fresh and grey water, solar power, batteries, and fridge, battery box
and outside air temperatures.

It runs on a small computer in camp, such as a Raspberry Pi. Phones on camp
Wi-Fi open it directly. The internet is only needed for phone alerts and for
viewing from outside camp, so the dashboard keeps working when the connection
drops.

**Status:** the solar controllers and batteries can be read over Bluetooth, but this
has not been tried on real equipment yet, and neither has the relay. Water, fridge, battery box and outside
air readings exist only in the simulator.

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

## Connect the controllers and batteries

Shunt reads Victron SmartSolar controllers and Power Queen batteries over
Bluetooth. Its computer must be within range of both, or use a relay.

### Use a relay

Neither device has Wi-Fi. A relay is an ESP32 board beside them that passes their
Bluetooth on over camp Wi-Fi, so that Shunt's computer can be anywhere on the same
network. Skip this if the computer is in range itself.

1. On a laptop, install [ESPHome](https://esphome.io/guides/installing_esphome/).
2. Copy `esphome/secrets.example.yaml` to `esphome/secrets.yaml` and fill it in.
3. Plug the board into the laptop by USB and run
   `esphome run esphome/relay.yaml`. Later updates go over Wi-Fi.
4. Put the address and key in `config.toml` under `[bluetooth.relay]`.

If the relay or Wi-Fi stops, solar and battery readings stop too, and Shunt picks
them up again when it returns. Give the board a fixed address in the router if
`shunt-relay.local` is not found.

### Add the devices

1. In VictronConnect, open each controller and go to the gear icon, the menu, then
   **Product info**. Turn on **Instant readout via Bluetooth** and copy the key
   under **Show**.
2. Close VictronConnect and the battery app on every phone. While one is
   connected, the device can be invisible to Shunt.
3. Run `python -m shunt find` to list the addresses.
4. In `config.toml`, set `source = "bluetooth"` and fill in `[bluetooth]`. The
   example file shows the format.
5. Run `python -m shunt`. The log says when each device is first read, or why it
   could not be.

The controllers and batteries are only read. Shunt never changes their settings.
On a Mac, addresses look different from those on a Raspberry Pi, so run `find` on
the computer that will run Shunt.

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

The run time estimate divides the energy left by the average power over the last
30 minutes. While the batteries drain, it uses the drain. While they charge or
hold steady, it shows how long they would run the camp with no sun, taking the
camp's use as solar power minus charging power. It counts down to 0%, so expect
the batteries to shut off a little sooner.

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

## Adding more sensors

A source is an object with a `step(ts, seconds)` method that returns readings
named as in `shunt/metrics.py`, and `kinds`, the kinds of device it covers. Leave
out any reading that failed, and the dashboard shows that device as not
reporting. The sources are `shunt/simulator.py` and `shunt/bluetooth.py`, which can also work
through `shunt/relay.py`.

The battery box fan will run from its own controller. Shunt will report whether
the fan is on, but the fan must not depend on Shunt.
