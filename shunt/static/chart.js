// A small line chart with a crosshair and a table of the same numbers.

const SVG = "http://www.w3.org/2000/svg";
const HEIGHT = 200;
const PAD = { top: 18, right: 12, bottom: 24, left: 46 };

export function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function svg(tag, attrs) {
  const node = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  return node;
}

function key(color) {
  const mark = el("span", { className: "key" });
  mark.style.background = `var(${color})`;
  return mark;
}

function ticks(max, min) {
  const rough = (max - min) / 4 || 1;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * power).find((s) => s >= rough);
  const out = [];
  for (let v = Math.floor(min / step) * step; ; v += step) {
    out.push(v);
    // Always two ticks, or a chart of only zeros would have no height.
    if (v >= max && out.length > 1) return out;
  }
}

/**
 * options: title, series [{name, color, values}], start, step (seconds),
 * format(value), timeZone, max (optional fixed top), limit {value, name} (optional)
 */
export function chart(card, options) {
  const { title, series, start, step, format, timeZone, limit } = options;
  const open = card.querySelector("details")?.open ?? false;
  const count = series[0]?.values.length ?? 0;
  const known = series.flatMap((s) => s.values).filter((v) => v !== null);
  card.replaceChildren(el("h3", { textContent: title }));
  if (!known.length) {
    card.append(el("p", { className: "muted", textContent: "No readings in this time range." }));
    return;
  }
  if (series.length > 1 || limit) {
    const legend = el("div", { className: "legend" });
    for (const s of series) legend.append(el("span", {}, key(s.color), s.name));
    if (limit) {
      legend.append(el("span", {}, el("span", { className: "key dashed" }), `${limit.name} ${format(limit.value)}`));
    }
    card.append(legend);
  }

  const plot = el("div", { className: "plot" });
  card.append(plot);
  const width = Math.max(260, plot.clientWidth);
  const inner = { w: width - PAD.left - PAD.right, h: HEIGHT - PAD.top - PAD.bottom };
  const top = options.max ?? Math.max(...known, limit?.value ?? 0);
  const yTicks = ticks(top, Math.min(0, ...known));
  const [low, high] = [yTicks[0], yTicks.at(-1)];
  const x = (i) => PAD.left + (i / Math.max(1, count - 1)) * inner.w;
  const y = (v) => PAD.top + (1 - (v - low) / (high - low)) * inner.h;
  const middle = (i) => new Date((start + (i + 0.5) * step) * 1000);
  const days = (count * step) / 86400;
  const axisTime = new Intl.DateTimeFormat("en-GB", days > 1
    ? days > 7 ? { day: "numeric", month: "short", timeZone } : { weekday: "short", timeZone }
    : { hour: "2-digit", minute: "2-digit", timeZone });
  const fullTime = new Intl.DateTimeFormat("en-GB",
    { weekday: "short", ...(days > 7 && { day: "numeric", month: "short" }), hour: "2-digit", minute: "2-digit", timeZone });

  const root = svg("svg", {
    viewBox: `0 0 ${width} ${HEIGHT}`, height: HEIGHT, role: "img",
    "aria-label": `${title}. The numbers are in the table below.`,
  });
  const text = (string, attrs) => {
    const node = svg("text", attrs);
    node.textContent = string;
    root.append(node);
  };
  for (const tick of yTicks) {
    root.append(svg("line", { class: "grid", x1: PAD.left, x2: width - PAD.right, y1: y(tick), y2: y(tick) }));
    text(tick.toLocaleString("en"), { x: PAD.left - 8, y: y(tick) + 4, "text-anchor": "end" });
  }

  // Label the hour or midnight nearest each division, in camp time.
  const dayOf = new Intl.DateTimeFormat("en-GB", { dateStyle: "short", timeZone });
  const hourOf = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", hourCycle: "h23", timeZone });
  let previous = null;
  let lastX = -Infinity;
  for (let i = 0; i < count; i++) {
    const hour = Number(hourOf.format(middle(i)));
    const division = days > 1 ? dayOf.format(middle(i)) : hour;
    const marks = days > 1 || hour % 6 === 0;
    if (marks && division !== previous && previous !== null && x(i) - lastX > 40) {
      const label = days > 1 ? axisTime.format(middle(i)) : `${String(hour).padStart(2, "0")}:00`;
      const edge = x(i) > width - 30 ? "end" : "middle";
      text(label, { x: x(i), y: HEIGHT - 6, "text-anchor": edge });
      lastX = x(i);
    }
    previous = division;
  }

  if (limit) {
    root.append(svg("line", { class: "limit", x1: PAD.left, x2: width - PAD.right, y1: y(limit.value), y2: y(limit.value) }));
  }

  for (const s of series) {
    let path = "";
    let pen = false; // lifted across gaps, so missing readings are not drawn
    s.values.forEach((v, i) => {
      if (v !== null) path += `${pen ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`;
      pen = v !== null;
    });
    const line = svg("path", { d: path, fill: "none", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" });
    line.style.stroke = `var(${s.color})`;
    root.append(line);
  }

  const cross = svg("line", { class: "cross", y1: PAD.top, y2: PAD.top + inner.h, visibility: "hidden" });
  root.append(cross);
  const tip = el("div", { className: "tip", hidden: true });
  plot.append(root, tip);

  const show = (event) => {
    const box = root.getBoundingClientRect();
    const at = ((event.clientX - box.left) / box.width) * width;
    const i = Math.min(count - 1, Math.max(0, Math.round(((at - PAD.left) / inner.w) * (count - 1))));
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    cross.setAttribute("visibility", "visible");
    tip.replaceChildren(el("div", { className: "muted", textContent: fullTime.format(middle(i)) }));
    for (const s of series) {
      const value = s.values[i] === null ? "no reading" : format(s.values[i]);
      tip.append(el("div", {}, key(s.color), `${s.name}: `, el("strong", { textContent: value })));
    }
    tip.hidden = false;
    const side = x(i) > width / 2 ? x(i) - tip.offsetWidth - 10 : x(i) + 10;
    tip.style.left = `${Math.max(0, Math.min(width - tip.offsetWidth, side))}px`;
  };
  const hide = () => {
    cross.setAttribute("visibility", "hidden");
    tip.hidden = true;
  };
  root.addEventListener("pointermove", show);
  root.addEventListener("pointerdown", show);
  root.addEventListener("pointerleave", hide);

  const every = Math.max(1, Math.round(count / 24));
  const rows = [];
  for (let i = count - 1; i >= 0; i -= every) {
    rows.push([fullTime.format(middle(i)), ...series.map((s) => (s.values[i] === null ? "–" : format(s.values[i])))]);
  }
  card.append(el("details", { open }, el("summary", { textContent: "Show as table" }),
    table(["Time", ...series.map((s) => s.name)], rows)));
}

export function table(head, rows) {
  const row = (tag, cells) => el("tr", {}, ...cells.map((c) => el(tag, { textContent: c })));
  return el("div", { className: "scroll" }, el("table", {},
    el("thead", {}, row("th", head)), el("tbody", {}, ...rows.map((r) => row("td", r)))));
}
