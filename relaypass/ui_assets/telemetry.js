import {el, list} from "./xray.js";

const number = n => Number.isFinite(n) && n >= 0;
const fmt = n => number(n) ? n.toLocaleString(undefined, {maximumSignificantDigits: 6}) : "—";
const millis = n => number(n) ? fmt(n) + " ms" : "—";
const rate = n => number(n) && n <= 1 ? n * 100 : null;
const percent = n => number(n) && n <= 100 ? fmt(Number(n.toPrecision(3))) + "%" : "—";
const usd = n => number(n) ? "$" + fmt(n) : "—";
const backendId = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;

function bar(value, label) {
  const row = el("div", "meter row");
  if (number(value) && value <= 100) {
    const meter = el("progress");
    meter.max = 100;
    meter.value = value;
    meter.setAttribute("aria-label", label);
    row.append(meter);
  }
  row.append(el("span", "mono", percent(value)));
  return row;
}

function kpis(summary) {
  const group = el("div", "kpis");
  for (const [title, value] of [
    ["Total jobs", fmt(summary.total_jobs)],
    ["First-pass rate", percent(rate(summary.first_pass_rate))],
    ["Gate pass rate", percent(rate(summary.gate_pass_rate))],
    ["Rework rate", percent(rate(summary.rework_rate))],
    ["Median duration", millis(summary.median_duration_ms)],
    ["Credits / USD", fmt(summary.total_credits) + " / " + usd(summary.total_cost_usd)],
  ]) {
    const tile = el("div", "box");
    tile.append(el("div", "eyebrow", title), el("strong", "metric", value));
    group.append(tile);
  }
  return group;
}

function breakdown(data) {
  const group = el("div", "breakdown");
  const rejected = el("section", "box stack");
  rejected.append(el("h3", "", "Gate rejection breakdown"),
    el("span", "muted", "Share of the top categories returned by local stats."));
  const bars = list(data.gate_rejections);
  if (!bars.length) rejected.append(el("p", "muted", "No rejection categories recorded."));
  for (const row of bars) {
    const item = el("div", "bucket");
    const label = row.category || "Unclassified";
    item.append(el("span", "", label), el("code", "", fmt(row.count)), bar(row.percentage, label));
    rejected.append(item);
  }
  const states = el("section", "box stack");
  states.append(el("h3", "", "Job states"));
  const pills = el("div", "row");
  for (const [name, count] of Object.entries(data.summary.states || {})) {
    const state = el("span", "pill row", name);
    state.append(el("strong", "", fmt(count)));
    pills.append(state);
  }
  if (!pills.childElementCount) pills.append(el("p", "muted", "No state breakdown recorded."));
  states.append(pills);
  group.append(rejected, states);
  return group;
}

function backendRow(row) {
  const line = el("div", "backendRow");
  line.tabIndex = 0;
  const name = el("div", "provider");
  name.append(el("strong", "", row.backend || "—"));
  const models = list(row.models);
  if (models.length) {
    const fold = el("details");
    fold.append(el("summary", "", "Models · " + models.length), el("p", "", models.join(", ")));
    name.append(fold);
  }
  line.append(name);
  for (const [title, value] of [
    ["Jobs", fmt(row.jobs)], ["Rounds", fmt(row.rounds)],
    ["Gate pass", bar(rate(row.gate_pass_rate), "Gate pass rate")],
    ["Avg duration", millis(row.avg_duration_ms)], ["Credits", fmt(row.total_credits)], ["USD", usd(row.total_cost_usd)],
  ]) {
    const item = el("div", "stack");
    item.append(el("span", "eyebrow", title), typeof value === "string" ? el("span", "mono", value) : value);
    line.append(item);
  }
  return line;
}

function draw(root, data) {
  const s = data.summary;
  root.replaceChildren();
  if (data.truncated) root.append(el("p", "banner warn", "Partial report. Some labels or rows were shortened or omitted."));
  if (s.total_jobs === 0) {
    root.append(el("p", "empty box", "No jobs for this window and backend. Try a wider time range or all backends."));
    return [];
  }
  const title = el("div", "row");
  title.append(el("h2", "", "Grounded telemetry"), el("code", "push", fmt(s.total_rounds) +
    " rounds · Avg " + millis(s.avg_duration_ms) + " · — means unrecorded"));
  const panel = el("section", "box stack");
  panel.append(el("h3", "", "Backend performance"));
  const rows = list(data.backends).map(record => {
    const node = backendRow(record);
    panel.append(node);
    return {node, search: [record.backend, ...list(record.models)].join(" ").toLowerCase()};
  });
  if (!rows.length) panel.append(el("p", "muted", "No backend breakdown recorded."));
  root.append(title, kpis(s), breakdown(data), panel);
  return rows;
}

export function makeTelemetry(api) {
  const root = document.getElementById("metrics");
  const picker = document.getElementById("backend");
  const controls = document.querySelectorAll("#windowDays button");
  let days = "30", telemetryStamp = "", route = "", serial = 0, rows = [];
  const noMatch = el("p", "muted", "No backend rows match the filter.");
  function filter(q) {
    for (const row of rows) row.node.hidden = !row.search.includes(q);
    noMatch.hidden = !rows.length || rows.some(row => !row.node.hidden);
  }
  function move(step) {
    const visible = rows.filter(row => !row.node.hidden);
    const current = visible.findIndex(row => row.node.contains(document.activeElement));
    const index = current < 0 ? (step > 0 ? 0 : visible.length - 1) : current + step;
    visible[index]?.node.focus();
  }
  function reset(message, cls) {
    rows = [];
    telemetryStamp = "";
    root.replaceChildren(el("p", cls, message));
  }
  async function refresh() {
    const seq = ++serial;
    const params = new URLSearchParams({days});
    const backend = picker.value;
    if (backend) params.set("backend", backend);
    const url = "/api/telemetry?" + params;
    if (route !== url || !telemetryStamp) reset("Loading local statistics…", "box empty");
    route = url;
    try {
      const data = await api(url);
      if (serial !== seq) return;
      if (!data?.summary || !Array.isArray(data.backends)) throw new Error("Invalid telemetry response.");
      // A timestamp change by itself is not a new report.
      const stamp = JSON.stringify({...data, generated_at: null});
      if (stamp === telemetryStamp) return;
      if (!backend) {
        picker.replaceChildren(new Option("All backends", ""));
        const labels = new Set(data.backends.map(row => row.backend).filter(Boolean));
        for (const name of labels) {
          const option = new Option(name, name);
          option.disabled = !backendId.test(name);
          picker.add(option);
        }
      }
      rows = draw(root, data);
      if (rows.length) root.lastElementChild.append(noMatch);
      filter(document.getElementById("filter").value.trim().toLowerCase());
      telemetryStamp = stamp;
    } catch (error) {
      if (seq === serial) reset(error.message, "banner bad");
    }
  }
  picker.addEventListener("change", refresh);
  for (const control of controls) control.addEventListener("click", () => {
    days = control.dataset.days;
    for (const other of controls) other.setAttribute("aria-pressed", String(other === control));
    refresh();
  });
  return {refresh, filter, move, pause: () => { serial++; }};
}
