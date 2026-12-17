import {el, button, clip, fold, list, renderXray} from "./xray.js";
import {renderLineage} from "./lineage.js";
import {makeTelemetry} from "./telemetry.js";

const $ = id => document.getElementById(id);
const media = matchMedia("(prefers-color-scheme: dark)");
document.documentElement.classList.toggle("compact", new URLSearchParams(location.search).get("mode") === "compact");

const THEME_KEY = "relaypass.ui.theme";
try {
  const saved = localStorage.getItem(THEME_KEY);
  if (saved && ["system", "light", "dark"].includes(saved)) $("theme").value = saved;
} catch {}
function applyTheme() {
  const pref = $("theme").value;
  document.documentElement.dataset.theme = pref === "system" ? (media.matches ? "dark" : "light") : pref;
}
media.addEventListener("change", applyTheme);
$("theme").addEventListener("change", () => {
  try { localStorage.setItem(THEME_KEY, $("theme").value); } catch {}
  applyTheme();
});
applyTheme();

let view = "inbox", selection = "", jobId = "", token = "", busy = false;
let items = [], jobs = [], filtered = [], threads = new Map();
let snapshotSeq = 0, reportSeq = 0, ticketStamp = "", xrayStamp = "", toastTimer;
let lineageStamp = "", optionsStamp = "";
const stats = makeTelemetry(api);
const tabs = ["inbox", "xray", "lineage", "telemetry"];
let pendingAction = null, fresh = false;
const drafts = new Map();
const diffView = {path: "", split: false};
const key = ticket => ticket.kind + ":" + ticket.id;
const ident = id => typeof id === "string" && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(id);
const selected = item => key(item) === selection;
const jobRoute = id => "/api/jobs/" + encodeURIComponent(id);
const statusLabel = ticket => ticket.kind === "approval" ? "WAITING_APPROVAL" : "WAITING_DECISION";

function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}

function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3200);
}

async function api(url, data) {
  const init = {cache: "no-store", mode: "same-origin", redirect: "error"};
  if (token && url.startsWith("/api/threads/")) init.headers = {"X-Relaypass-Token": token};
  if (data !== undefined) {
    if (!token) throw new Error("Session not ready. Refresh the workbench.");
    init.method = "POST";
    init.body = JSON.stringify(data);
    init.headers = {"Content-Type": "application/json", "X-Relaypass-Token": token};
  }
  const response = await fetch(url, init);
  const result = await response.json();
  if (!response.ok || result?.error) {
    if (result?.error?.code === "invalid_token") token = "";
    throw new Error(clip(result?.error?.message || result?.error || ("HTTP " + response.status), 1200));
  }
  return result;
}

async function mutate(url, data, check = null) {
  if (busy) return;
  if (!fresh) {
    notice("Snapshot unavailable. Refresh before acting.");
    return;
  }
  busy = true;
  $("workspace").inert = true;
  notice();
  let failure = "";
  try {
    if (check) await check();
    const result = await api(url, data);
    if (result?.ok === false || result?.success === false || result?.passed === false ||
        result?.applied === false || result?.reverted === false || /failed/i.test(result?.state || "")) {
      throw new Error(clip(result.message || result.state || "Action was not completed.", 1000));
    }
    toast("Server response: " + clip(result?.status || result?.state || "received", 160));
  } catch (error) {
    failure = error.message + " Check the latest state before retrying.";
  } finally {
    await refresh();
    if (failure) notice(failure);
    $("workspace").inert = false;
    busy = false;
  }
}

function confirmJob(job, verb, label, count) {
  if (busy || !fresh || job.job_id !== jobId || view !== "xray") return;
  const expected = JSON.stringify(job);
  const route = jobRoute(job.job_id);
  $("confirmTitle").textContent = label + "?";
  $("confirmText").textContent = "Job: " + job.job_id + "\nTouched files: " + count + "\n\n" +
    (verb === "apply" ? "This applies the patch to the source checkout." :
      "This reverts the job and may remove its worktree. It does not undo an already applied patch.");
  $("proceed").textContent = label;
  pendingAction = () => mutate(route + "/" + verb, {confirm: true}, async () => {
    const latest = await api(route + "/xray");
    if (JSON.stringify(latest) !== expected || job.job_id !== jobId || view !== "xray") {
      throw new Error("Job evidence changed. Review the new report and confirm again.");
    }
  });
  $("confirm").showModal();
}
$("cancel").onclick = () => $("confirm").close();
$("confirm").onclose = () => { pendingAction = null; };
$("proceed").onclick = () => {
  const action = pendingAction;
  pendingAction = null;
  $("confirm").close();
  action?.();
};

function field(parent, label, hint, draft, name, rows = 2) {
  const wrapper = el("label", "", label);
  const input = el("textarea");
  input.placeholder = hint;
  input.rows = rows;
  input.maxLength = 4096;
  input.value = draft[name] || "";
  input.oninput = () => { draft[name] = input.value; };
  wrapper.append(input);
  parent.append(wrapper);
  return input;
}

function responseBox(item) {
  const section = el("section", "response stack");
  const actions = el("div", "row");
  const draft = drafts.get(key(item)) || {};
  drafts.set(key(item), draft);
  const submit = (label, style, verb, build) => {
    const node = button(label, style, () => {
      if (!selected(item) || view !== "inbox" || !node.isConnected) return;
      const payload = build();
      if (payload) mutate("/api/" + item.kind + "s/" + encodeURIComponent(item.id) + "/" + verb, payload);
    });
    node.id = verb;
    actions.append(node);
  };
  if (item.kind === "approval") {
    const note = field(section, "Note or reason · optional", "Leave a note for the requester", draft, "note");
    submit("Reject", "danger", "reject", () => ({reason: note.value.trim()}));
    submit("Approve", "primary", "approve", () => ({note: note.value.trim()}));
  } else {
    const label = el("label", "", "Decision");
    const options = el("select");
    options.add(new Option("Choose an option or write an answer", ""));
    for (const option of list(item.options)) options.add(new Option(option, option));
    if (draft.choice) options.value = draft.choice;
    label.append(options);
    if (options.length > 1) section.append(label);
    const custom = field(section, "Custom answer", "Use instead of an option", draft, "custom");
    options.onchange = () => {
      draft.choice = options.value;
      if (options.value) draft.custom = custom.value = "";
    };
    custom.addEventListener("input", () => {
      if (custom.value.trim()) draft.choice = options.value = "";
    });
    const reason = field(section, "Rationale · optional", "Why this decision?", draft, "reason");
    const pins = field(section, "Must preserve · optional", "One constraint per line", draft, "pins");
    submit("Resolve Decision", "primary", "resolve", () => {
      const decision = custom.value.trim() || options.value;
      if (!decision.trim()) {
        toast("Select an option or type an answer.");
        custom.focus();
        return null;
      }
      return {decision, rationale: reason.value.trim(),
        must_preserve: pins.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean)};
    });
  }
  section.append(actions);
  return section;
}

function threadDetail(id) {
  const details = fold("Thread · " + id, "Loading…");
  const body = details.querySelector("pre");
  details.ontoggle = async () => {
    if (!details.open) return;
    try {
      const thread = await api("/api/threads/" + encodeURIComponent(id));
      body.textContent = clip({title: thread.title, goal: thread.goal, state: thread.state,
        exec_state: thread.exec_state, must_preserve: thread.must_preserve, reviews: thread.reviews});
    } catch (error) {
      body.textContent = error.message;
    }
  };
  return details;
}

function showTicket(item) {
  const pane = $("detail");
  if (!item) {
    ticketStamp = "";
    pane.replaceChildren(el("p", "empty", items.length ? "No tickets match this filter." : "No pending tickets."));
    return;
  }
  const thread = threads.get(item.thread_id);
  const linked = item.job_id || thread?.job_id;
  const job = jobs.find(entry => entry.job_id === linked);
  const stamp = JSON.stringify([item, thread, job?.diff_excerpt]);
  if (stamp === ticketStamp) return; // An unrelated event must not replace a focused editor.
  ticketStamp = stamp;
  pane.scrollTop = 0;
  const head = el("div", "row");
  const copy = button("Copy Handoff Prompt", "push", async () => {
    try {
      await navigator.clipboard.writeText(item.handoff_prompt);
      toast("Handoff prompt copied.");
    } catch {
      const fallback = fold("Copy this prompt manually", item.handoff_prompt, true);
      copy.disabled = true;
      head.after(fallback);
    }
  });
  copy.disabled = !item.handoff_prompt;
  head.append(el("span", "pill " + (item.kind === "approval" ? "warn" : "info"), statusLabel(item)), copy);
  const meta = el("div", "meta row");
  for (const value of [item.id, item.requested_by, item.created_at, thread?.title]) {
    if (value) meta.append(el("code", "", value));
  }
  if (job) meta.append(button("Inspect " + linked, "", () => switchView("xray", linked)));
  pane.replaceChildren(head, el("h2", "", item.title || item.action || item.id), meta);
  if (item.action) pane.append(el("code", "", "Action · " + item.action));
  const context = item.context_packet || thread?.goal || "";
  const diff = item.diff_excerpt || job?.diff_excerpt || "";
  pane.append(fold(item.context_packet ? "Context packet" : "Thread context", context, !!context),
    fold("Diff excerpt" + (job?.diff_truncated ? " · partial" : ""), diff));
  if (ident(item.thread_id)) pane.append(threadDetail(item.thread_id));
  pane.append(responseBox(item));
}

function renderQueue() {
  const group = $("tickets");
  const previousScroll = group.scrollTop;
  const approvals = filtered.filter(t => t.kind === "approval").length;
  $("breakdown").textContent = approvals + " approvals · " + (filtered.length - approvals) + " decisions";
  const current = filtered.find(selected) || filtered[0];
  selection = current ? key(current) : "";
  group.replaceChildren();
  for (const item of filtered) {
    const card = button("", "ticket stack", () => {
      if (selected(item)) return;
      selection = key(item);
      group.querySelector("[aria-current]")?.removeAttribute("aria-current");
      card.setAttribute("aria-current", "true");
      showTicket(item);
    });
    if (selected(item)) card.setAttribute("aria-current", "true");
    const status = el("span", "row");
    status.append(el("span", "pill " + (item.kind === "approval" ? "warn" : "info"), statusLabel(item)));
    card.append(status, el("strong", "", item.title || item.action || item.id), el("code", "", item.id));
    group.append(card);
  }
  if (!filtered.length) group.append(el("span", "empty", items.length ? "No matches" : "Queue clear"));
  group.scrollTop = previousScroll;
  showTicket(current);
}

async function showJob(id) {
  const seq = ++reportSeq;
  const tab = view;
  const history = tab === "lineage";
  const root = $(history ? "history" : "report");
  $("openXray").disabled = !id;
  if (id !== jobId) diffView.path = xrayStamp = lineageStamp = "";
  if (!id) {
    jobId = xrayStamp = "";
    root.replaceChildren(el("p", "box empty", jobs.length ? "No matching jobs." : "No jobs recorded."));
    return;
  }
  if (!(history ? lineageStamp : xrayStamp)) {
    root.replaceChildren(el("p", "box empty", history ? "Loading job history…" : "Loading gate evidence…"));
  }
  jobId = $("jobs").value = id;
  try {
    const job = await api(jobRoute(id) + "/" + tab);
    if (seq !== reportSeq || view !== tab) return;
    if (job.job_id !== id) throw new Error("Mismatched job response.");
    const stamp = JSON.stringify(job);
    if (history) {
      if (stamp !== lineageStamp) renderLineage(root, job);
      lineageStamp = stamp;
    } else if (stamp !== xrayStamp) {
      if ($("confirm").open) $("confirm").close();
      renderXray(root, job, diffView, confirmJob);
      xrayStamp = stamp;
    }
  } catch (error) {
    if (seq !== reportSeq || tab !== view) return;
    if (history) lineageStamp = "";
    else xrayStamp = "";
    if ($("confirm").open) $("confirm").close();
    root.replaceChildren(el("p", "banner bad", error.message));
  }
}

function render(localFilter = false) {
  const q = $("filter").value.trim().toLowerCase();
  const matches = values => !q || values.join(" ").toLowerCase().includes(q);
  if (view === "inbox") {
    filtered = items.filter(t => matches([t.id, t.title, t.kind, t.action, t.thread_id, t.job_id, t.requested_by]));
    renderQueue();
  } else if (view === "telemetry") {
    if (localFilter) stats.filter(q);
    else stats.refresh();
  } else {
    filtered = jobs.filter(j => matches([j.job_id, j.state, j.backend]));
    const select = $("jobs");
    const options = JSON.stringify(filtered.map(job => [job.job_id, job.state]));
    if (options !== optionsStamp) {
      optionsStamp = options;
      select.replaceChildren();
      for (const job of filtered) select.add(new Option(job.job_id + " · " + job.state, job.job_id));
    }
    select.disabled = !filtered.length;
    const id = filtered.find(j => j.job_id === jobId)?.job_id || filtered[0]?.job_id;
    if (id !== jobId && $("confirm").open) $("confirm").close();
    if (localFilter && id === jobId) select.value = id;
    else showJob(id);
  }
}

function switchView(next, requestedJob = "") {
  if (busy) return;
  ++reportSeq;
  stats.pause();
  view = next;
  if (requestedJob) {
    if (jobId !== requestedJob) diffView.path = lineageStamp = "";
    jobId = requestedJob;
    xrayStamp = "";
  }
  $("filter").value = "";
  $("filter").placeholder = view === "inbox" ? "Filter inbox" : view === "telemetry" ? "Filter backend rows" : "Filter jobs";
  $("queue").hidden = view !== "inbox";
  $("inspector").hidden = view !== "xray" && view !== "lineage";
  $("history").hidden = $("openXray").hidden = view !== "lineage";
  $("report").hidden = view !== "xray";
  $("statistics").hidden = view !== "telemetry";
  for (const id of tabs) $(id).setAttribute("aria-pressed", String(id === view));
  render();
}

async function refresh() {
  const seq = ++snapshotSeq;
  try {
    if (!token) {
      const session = await api("/api/bootstrap");
      if (seq !== snapshotSeq) return;
      if (!session?.token) throw new Error("Local session unavailable.");
      token = session.token;
    }
    const snapshot = await api("/api/snapshot");
    if (seq !== snapshotSeq) return;
    if (!Array.isArray(snapshot.inbox) || !Array.isArray(snapshot.jobs)) throw new Error("Invalid workbench snapshot.");
    items = snapshot.inbox.filter(t => ident(t.id) && ["decision", "approval"].includes(t.kind) &&
      (!t.status || t.status === "pending")).slice(0, 500);
    jobs = snapshot.jobs.filter(j => ident(j.job_id)).slice(0, 500);
    threads = new Map(list(snapshot.threads).map(t => [t.thread_id, t]));
    for (const id of drafts.keys()) if (!items.some(t => key(t) === id)) drafts.delete(id);
    $("queueCount").textContent = items.length;
    $("jobCount").textContent = jobs.length;
    $("stamp").textContent = "Synced " + new Date().toLocaleTimeString();
    if (!fresh) notice();
    fresh = true;
    render();
  } catch (error) {
    if (seq !== snapshotSeq) return;
    fresh = false;
    if ($("confirm").open) $("confirm").close();
    notice("Sync failed: " + error.message + " · Actions are paused. Refresh to retry.");
  }
}

function navigate(step) {
  if (view === "telemetry") return stats.move(step);
  if (!filtered.length) return;
  const current = filtered.findIndex(t => view === "inbox" ? selected(t) : t.job_id === jobId);
  const index = Math.max(0, Math.min(filtered.length - 1, current + step));
  if (view === "xray" || view === "lineage") showJob(filtered[index].job_id);
  else {
    const card = $("tickets").children[index];
    card.click();
    card.focus({preventScroll: true});
    card.scrollIntoView({block: "nearest"});
  }
}

document.addEventListener("keydown", event => {
  if (busy || event.isComposing || $("confirm").open || event.altKey) return;
  const k = event.key.toLowerCase();
  if (event.ctrlKey || event.metaKey) {
    if (k === "k") {
      event.preventDefault();
      $("filter").focus();
      $("filter").select();
    }
    return;
  }
  if (event.target.matches("textarea,input,select,[contenteditable]")) return;
  if (k === "j" || k === "k") {
    event.preventDefault();
    navigate(k === "j" ? 1 : -1);
  } else if (view === "inbox" && (k === "a" || k === "r")) {
    $(k === "a" ? "approve" : "reject")?.focus();
  }
});
$("filter").oninput = () => render(true);
$("filter").onkeydown = event => {
  if (event.key === "Enter") $("filter").blur();
};
$("jobs").onchange = () => showJob($("jobs").value);
$("refresh").onclick = refresh;
for (const tab of tabs) $(tab).addEventListener("click", () => switchView(tab));
$("openXray").addEventListener("click", () => switchView("xray"));

let refreshTimer;
function scheduleSync() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(refresh, 120);
}

function connect() {
  const stream = new EventSource("/api/events");
  stream.onopen = () => {
    $("live").className = "pill push ok";
    $("live").textContent = "Live";
    scheduleSync();
  };
  stream.addEventListener("state", scheduleSync);
  stream.onerror = () => {
    $("live").className = "pill push warn";
    $("live").textContent = "Reconnecting";
    if (stream.readyState === EventSource.CLOSED) setTimeout(connect, 4000);
  };
}
refresh();
connect();
