import { chart, el, table } from "./chart.js";

const STATE_MS = 10_000;
const HISTORY_MS = 60_000;
const $ = (id) => document.getElementById(id);
const TEMP_COLORS = ["--temp-1", "--temp-2", "--temp-3", "--temp-4"];

let hours = 24;
let state = null;
let past = null;

const number = (value, digits = 0) =>
  value === null ? "–" : value.toLocaleString("en", { minimumFractionDigits: digits, maximumFractionDigits: digits, signDisplay: "negative" }); // never "-0"
const litres = (v) => `${number(v)} L`;
const gallons = (v) => `${number(v === null ? null : v / 3.785411784)} gal`; // US gallons
const fahrenheit = (v, digits = 1) => `${number(v === null ? null : v * 1.8 + 32, digits)}°F`;
const watts = (v) => `${number(v)} W`;
const percent = (v) => `${number(v)}%`;
const celsius = (v) => `${number(v, 1)}°C`;
const bothVolumes = (v) => `${litres(v)} (${gallons(v)})`;
const bothTemps = (v) => `${celsius(v)} (${fahrenheit(v)})`;
// Negative while the battery drains.
const power = (pack) => (pack.volts === null || pack.amps === null ? null : pack.volts * pack.amps);
const duration = (h) =>
  h < 1 ? "Under 1 h" : h < 48 ? `${number(h)} h` : `${number(h / 24, 1)} days`;
const orMissing = (value, format) => (value === null ? "No reading" : format(value));

async function get(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(8000) });
  if (response.status === 401) location.assign("/login");
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  return response.json();
}

function time(seconds, options = {}) {
  return new Intl.DateTimeFormat("en-GB", {
    hour: "2-digit", minute: "2-digit", timeZone: state.timezone, ...options,
  }).format(new Date(seconds * 1000));
}

function waterCard(title, tank, color, ending, verb) {
  const figure = el("p", { className: "figure" });
  let detail;
  if (tank.litres === null) {
    figure.textContent = "–";
    detail = "A tote is not reporting, so the total is unknown.";
  } else if (tank.days === null) {
    figure.append(number(tank.litres), el("small", { textContent: ` L (${gallons(tank.litres)})` }));
    detail = tank.per_day === null
      ? "The forecast appears after about 7 hours of readings."
      : `Of ${bothVolumes(tank.capacity)}. No measurable change in the last day.`;
  } else {
    const days = tank.days > 30 ? "30+" : number(tank.days, 1);
    figure.append(days, el("small", { textContent: ` days ${ending}` }));
    detail = [
      `${number(tank.litres)} of ${litres(tank.capacity)}, ${verb} ${litres(tank.per_day)} a day`,
      `${number(tank.litres / 3.785411784)} of ${gallons(tank.capacity)}, ${verb} ${gallons(tank.per_day)} a day`,
    ];
  }
  const totes = el("div", { className: "totes" });
  for (const tote of tank.totes) {
    const level = el("div", { className: "level" });
    level.style.height = `${(100 * (tote.litres ?? 0)) / tote.capacity}%`;
    level.style.background = `var(${color})`;
    totes.append(el("div", { className: "tote" },
      el("div", { className: "vessel" }, level),
      el("div", { textContent: tote.name }),
      el("div", { className: "muted", textContent: orMissing(tote.litres, litres) }),
      el("div", { className: "muted", textContent: tote.litres === null ? "" : gallons(tote.litres) })));
  }
  return el("div", { className: "card tank" },
    el("div", {}, el("h3", { textContent: title }), figure,
      ...[detail].flat().map((line) => el("p", { className: "muted", textContent: line }))),
    totes);
}

function tile(label, value, note, other = "") {
  return el("div", { className: "card" },
    el("dt", { textContent: label }),
    el("dd", { className: "value" }, value, el("small", { textContent: other })),
    el("dd", { className: "note", textContent: note }));
}

function showState() {
  document.title = state.camp;
  $("camp").textContent = state.camp;
  $("simulated").hidden = !state.simulated;
  document.querySelector("main").hidden = false;

  const alerts = state.alerts.map((a) => el("div", { className: "alert" },
    el("strong", { textContent: a.title }),
    el("span", { className: "muted", textContent: `since ${time(a.started, { weekday: "short" })}` })));
  if (state.unsent) {
    alerts.push(el("div", { className: "alert waiting" },
      el("span", { textContent: `${state.unsent} phone alert${state.unsent > 1 ? "s" : ""} waiting for internet` })));
  }
  $("alerts").replaceChildren(...alerts);

  const water = [];
  if (state.fresh) water.push(waterCard("Fresh water", state.fresh, "--fresh", "left", "using"));
  if (state.grey) water.push(waterCard("Grey water", state.grey, "--grey", "until full", "adding"));
  $("water").replaceChildren(...water);
  $("water-section").hidden = !water.length;

  const { solar, battery, box, air } = state;
  const flow = battery.watts === null ? "Charge or drain unknown"
    : Math.abs(battery.watts) < 5 ? "Holding steady"
    : battery.watts > 0 ? "Charging" : "Draining";
  const fanAt = state.limits.fan_on_c;
  const alsoF = (v) => (v === null ? "" : ` ${fahrenheit(v)}`);
  const airRange = !air || air.low_c === null ? ""
    : `Last 24 h: ${number(air.low_c)} to ${number(air.high_c)}°C (${fahrenheit(air.low_c, 0).slice(0, -2)} to ${fahrenheit(air.high_c, 0)})`;
  const charge = [
    battery.left_wh === null ? "" : `${number(battery.left_wh / 1000, 1)} of ${number(battery.full_wh / 1000, 1)} kWh`,
    battery.volts === null ? "" : `${number(battery.volts, 1)} V`,
  ].filter(Boolean).join(", ");
  const powerTile = el("div", { className: "card wide" },
    ...tile("Battery power, total", orMissing(battery.watts, watts), flow).children,
    ...tile("Run time left", battery.hours_left === null ? "Unknown" : duration(battery.hours_left),
      battery.hours_left === null ? "Needs recent battery and solar readings"
        : battery.without_sun ? "With no sun from now on" : "At the last 30 min's rate").children);
  $("tiles").replaceChildren(
    powerTile,
    tile("Battery charge", orMissing(battery.soc_pct, percent), charge),
    tile("Solar now", orMissing(solar.watts, watts),
      solar.today_wh === null ? "Today's total unknown" : `${number(solar.today_wh / 1000, 1)} kWh today`),
    ...(air ? [tile("Outside air", orMissing(air.temp_c, celsius), airRange, alsoF(air.temp_c))] : []),
    ...state.fridges.map((f) => tile(f.name, orMissing(f.temp_c, celsius), `Alert above ${number(state.limits.fridge_high_c)}°C (${fahrenheit(state.limits.fridge_high_c, 0)})`, alsoF(f.temp_c))),
    ...(box ? [tile("Battery box", orMissing(box.temp_c, celsius),
      box.fan_on === null ? "Fan not reporting"
        : `Fan ${box.fan_on ? "on" : "off"}, starts at ${number(fanAt)}°C (${fahrenheit(fanAt, 0)})`,
      alsoF(box.temp_c))] : []));

  const packs = table(["Battery", "Charge", "Power", "Health", "Capacity", "Temp", "Voltage", "Current"],
    battery.packs.map((p) => [p.name, percent(p.soc_pct), watts(power(p)), percent(p.health_pct), `${number(p.capacity_ah)} Ah`,
      bothTemps(p.temp_c), `${number(p.volts, 2)} V`, `${number(p.amps, 1)} A`]));
  const controllers = table(["Controller", "Now", "Today"],
    solar.controllers.map((c) => [c.name, watts(c.watts), `${number(c.today_wh === null ? null : c.today_wh / 1000, 2)} kWh`]));
  $("equipment").replaceChildren(el("div", { className: "card" }, packs), el("div", { className: "card" }, controllers));
}

function showHistory() {
  const paint = (list, colors) => list.map((s, i) => ({ ...s, color: colors[i % colors.length] }));
  const base = { start: past.start, step: past.step, timeZone: state.timezone };
  const plots = [
    { title: "Water stored (L)", format: bothVolumes, series: paint(past.water, ["--fresh", "--grey"]) },
    { title: "Solar power (W)", format: watts, series: paint(past.solar, ["--solar"]) },
    { title: "Battery charge (%)", format: percent, max: 100, series: paint(past.battery, ["--battery"]) },
    {
      title: "Temperature (°C)", format: bothTemps, series: paint(past.temps, TEMP_COLORS),
      limit: state.box && { value: state.limits.fan_on_c, name: "Fan starts at" },
    },
  ].filter((plot) => plot.series.length); // devices that are not set up have none
  const cards = $("charts");
  while (cards.children.length < plots.length) cards.append(el("div", { className: "card" }));
  plots.forEach((plot, i) => chart(cards.children[i], { ...base, ...plot }));
}

async function refreshState() {
  try {
    state = await get("/api/state");
    showState();
    $("updated").className = "";
    $("updated").textContent = `Updated ${time(state.now, { second: "2-digit" })}`;
  } catch (error) {
    console.error(error);
    $("updated").className = "lost";
    $("updated").textContent = state
      ? `Can't reach the dashboard computer. Showing readings from ${time(state.now)}.`
      : "Can't reach the dashboard computer. Retrying…";
  }
}

async function refreshHistory() {
  const wanted = hours;
  try {
    const result = await get(`/api/history?hours=${wanted}`);
    if (wanted !== hours || !state) return; // a newer range was picked meanwhile
    past = result;
    showHistory();
  } catch (error) {
    console.error(error);
  }
}

for (const button of document.querySelectorAll("[data-hours]")) {
  button.addEventListener("click", () => {
    hours = Number(button.dataset.hours);
    for (const other of document.querySelectorAll("[data-hours]")) {
      other.setAttribute("aria-pressed", String(other === button));
    }
    refreshHistory();
  });
}
let resizing;
addEventListener("resize", () => {
  clearTimeout(resizing);
  resizing = setTimeout(() => past && showHistory(), 150);
});

async function repeat(work, ms) {
  await work();
  setTimeout(() => repeat(work, ms), ms);
}
await refreshState();
setTimeout(() => repeat(refreshState, STATE_MS), STATE_MS);
repeat(refreshHistory, HISTORY_MS);
