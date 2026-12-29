# Shunt

A dashboard that measures and manages consumable resources at a Burning Man
theme camp: fresh and grey water, solar power, batteries, and fridge, battery box
and outside air temperatures.

It runs on a small computer in camp, such as a Raspberry Pi. Phones on camp
Wi-Fi open it directly. The internet is only needed for phone alerts and for
viewing from outside camp, so the dashboard keeps working when the connection
drops.

**Status:** everything is written, but nothing has been tried on real equipment yet.
Until it is connected, Shunt shows a simulated camp.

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
`config.toml` and edit it. Readings are kept in `data/`; see
[Stored readings](#stored-readings).

## Set up the boards

Three ESP32 boards run [ESPHome](https://esphome.io/) and talk to Shunt over camp
Wi-Fi (2.4 GHz only). Each works without the others.

| File | Board | What it does |
| --- | --- | --- |
| `esphome/battery-box.yaml` | `shunt-box` | Runs the fan. Reads the battery box, fridge and outside air. |
| `esphome/water.yaml` | `shunt-water` | Measures the fresh and grey totes. |
| `esphome/relay.yaml` | `shunt-relay` | Passes on Bluetooth from the solar controllers and batteries, which have no Wi-Fi. Not needed if Shunt's computer is within Bluetooth range of them. |

1. On a laptop, install [ESPHome](https://esphome.io/guides/installing_esphome/).
2. Copy `esphome/secrets.example.yaml` to `esphome/secrets.yaml` and fill it in.
3. Plug a board into the laptop by USB, with its other power disconnected, and run
   `esphome run esphome/battery-box.yaml`, or the file for that board. Later updates
   go over Wi-Fi.
4. Put its address and the key in `config.toml`: under `[boards]`, or
   `[bluetooth.relay]` for the relay.

If a `.local` address is not found, give the board a fixed address in the router and
use that. When a board or Wi-Fi stops, its readings stop too, and Shunt picks them up
again when it returns. The battery box and water boards keep their last two days of
readings, one row every 30 seconds, and Shunt fetches what it missed. They keep them
in memory, so a board that loses its own power loses them. The relay cannot do this:
solar and battery readings stop while it, Wi-Fi or Shunt is down. The fan never depends on Wi-Fi or Shunt: it runs from 25°C
until the box is down to 23°C, and whenever the box probe gives no reading.

### Measure the totes

1. With the sensor fitted and the tote empty, run `esphome logs esphome/water.yaml`
   and note the distance it shows. That is `empty_cm`.
2. Fill the tote to 1000 L and note the distance again. That is `full_cm`.
3. Put both under `[boards.fresh]` or `[boards.grey]` in `config.toml`.

## Connect the solar controllers and batteries

Shunt reads Victron SmartSolar controllers and Power Queen batteries over
Bluetooth, through the relay or its own computer's Bluetooth.

1. In VictronConnect, open each controller and go to the gear icon, the menu, then
   **Product info**. Turn on **Instant readout via Bluetooth** and copy the key
   under **Show**.
2. Close VictronConnect and the battery app on every phone. While one is
   connected, the device can be invisible to Shunt.
3. Run `python -m shunt find` to list the addresses.
4. In `config.toml`, set `source = "real"` and fill in `[bluetooth]`. The
   example file shows the format.
5. Run `python -m shunt`. The log says when each device is first read, or why it
   could not be.

The controllers and batteries are only read. Shunt never changes their settings.
On a Mac, addresses look different from those on a Raspberry Pi, so run `find` on
the computer that will run Shunt.

## Stored readings

Everything is in one SQLite file, `data/readings.db` (`data/simulated.db` for the
simulated camp). Nothing in it is ever deleted.

| Table | What it holds |
| --- | --- |
| `raw` | Every reading that reached Shunt, including ones the page does not show: each battery's cell voltages, cycles, remaining Ah, problem code, balancing, heater and extra temperatures; each solar controller's charge state, error code, voltage and currents; the measured distance to the water. |
| `samples` | The page's readings every 30 seconds, for its charts and forecasts. |
| `hourly`, `daily` | The low, mean, high and count of each reading in `raw`. Days are camp days. |

Expect very roughly 30 MB a day with all the equipment connected.

Shunt trusts its computer's clock. A Raspberry Pi without a clock battery starts with
the wrong time after a power cut until it reaches the internet, so fit one if the
internet can be down too.

### Export

```sh
python -m shunt export readings.csv --table hourly --days 7
```

`--table` is `raw` (the default), `hourly` or `daily`; without `--days` it writes
everything. Name the file `.parquet` instead for a smaller file for notebooks, after
`pip install -e '.[parquet]'`. A day of `raw` can be more rows than a spreadsheet
opens. This is safe while Shunt runs.

### Backup

Set `folder` under `[backup]` in `config.toml` to a folder on a USB drive. Shunt
copies the readings there every night, checks the copy and keeps the last 7. If it
fails, for example because the drive is unplugged, an alert appears until it works
again. To restore, stop Shunt, delete `data/readings.db-wal` and `data/readings.db-shm`
if they exist, and put the copy in place of `data/readings.db`.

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
reporting. The sources are `shunt/simulator.py` and `shunt/camp.py`, which joins
`shunt/bluetooth.py` and `shunt/boards.py`.
