import {el, list} from "./xray.js";

const roles = new Map([
  ["worker", "Worker"], ["reviewer", "Review"], ["fix", "Fix"], ["rereview", "Re-review"],
  ["external_review", "External review"], ["decision", "Decision"], ["verify", "Verification"],
]);

function statusPill(status) {
  const value = (status || "UNKNOWN").toUpperCase();
  const tone = ["PASS", "GATE_PASSED", "VERIFY_PASSED", "RESOLVED", "ACCEPTED", "COMPLETED"].includes(value) ? "ok" :
    ["GATE_FAILED", "VERIFY_FAILED", "FAIL", "FAILED", "BLOCKED", "REVIEW_FAILED"].includes(value) ? "bad" :
    ["CHANGES_REQUESTED", "PENDING", "NEEDS_REVISION"].includes(value) ? "warn" : "";
  return el("span", "pill " + tone, value);
}

function checks(row, label, passed) {
  if (typeof passed !== "boolean") return;
  row.append(el("span", "pill " + (passed ? "ok" : "bad"), label + (passed ? " · PASS" : " · FAIL")));
}

function findings(parent, label, values, tone) {
  const entries = list(values);
  if (!entries.length) return;
  const fold = el("details");
  const title = el("summary", "", label + " ");
  title.append(el("span", "pill " + tone, entries.length));
  const notes = el("ul", "eventNotes scroll");
  for (const text of entries) notes.append(el("li", "", text));
  fold.append(title, notes);
  parent.append(fold);
}

function stageCard(stage) {
  const node = el("li", "box stack stage");
  const head = el("div", "row");
  if (Number.isInteger(stage.round)) head.append(el("span", "pill info", "R" + stage.round));
  head.append(el("h3", "", roles.get(stage.kind) || "Stage"), statusPill(stage.status));
  if (stage.warm_rereview || stage.resumed_session) {
    head.append(el("span", "pill info", stage.warm_rereview ? "Warm re-review" : "Resumed"));
  }
  const ms = stage.duration_ms;
  head.append(el("span", "pill push", Number.isFinite(ms) ? ms.toLocaleString() + " ms" : "—"));
  node.append(head);
  const meta = el("div", "row meta");
  for (const text of [stage.backend, stage.model, stage.timestamp]) {
    if (text) meta.append(el("code", "", text));
  }
  if (meta.childElementCount) node.append(meta);
  if (stage.summary) node.append(el("p", "stageText", stage.summary));
  const evidence = el("div", "row");
  checks(evidence, "Mechanical gate", stage.gate_passed);
  checks(evidence, "Verify", stage.verify_passed);
  if (stage.verification) evidence.append(el("code", "", stage.verification));
  if (evidence.childElementCount) node.append(evidence);
  findings(node, "Gate violations", stage.gate_violations, "bad");
  findings(node, "Blocking", stage.blocking, "bad");
  findings(node, "Advisory", stage.advisory, "warn");
  return node;
}

export function renderLineage(root, data) {
  const summary = data.summary;
  const strip = el("div", "box row");
  strip.append(el("h2", "", "Cycle & rework"), statusPill(summary.final_state));
  const first = summary.first_pass;
  strip.append(el("span", "pill " + (first === true ? "ok" : first === false ? "warn" : ""),
    "First-pass · " + (first === true ? "Yes" : first === false ? "No" : "—")));
  strip.append(el("span", "pill info", "Rework rounds · " + (summary.rework_rounds ?? "—")),
    el("code", "push", "Rounds " + (summary.total_rounds ?? "—") +
      " · External reviews " + (summary.external_reviews_count ?? "—")));
  root.replaceChildren(strip);
  if (data.truncated) root.append(el("p", "banner warn", "Partial history. Some events or evidence were omitted."));
  if (list(data.must_preserve).length) {
    const contract = el("details", "contract");
    const title = el("summary", "", "Must preserve · " + data.must_preserve.length + " constraints");
    const pins = el("ul", "eventNotes scroll");
    for (const text of data.must_preserve) pins.append(el("li", "", text));
    contract.append(title, pins);
    contract.open = true;
    root.append(contract);
  }
  const stages = list(data.timeline);
  if (!stages.length || summary.total_rounds === 0) {
    root.append(el("p", "box empty", stages.length ? "No execution rounds recorded. Related events follow." :
      data.truncated ? "No events available in this excerpt." : "No recorded rounds or events yet."));
  }
  if (!stages.length) return;
  const events = el("ol", "timeline stack");
  events.setAttribute("aria-label", "Job history");
  if (stages.some(stage => !stage.timestamp)) {
    root.append(el("p", "muted", "Events without a timestamp are listed last."));
  }
  for (const stage of stages) events.append(stageCard(stage));
  const verdict = el("li", "box row stage");
  verdict.append(el("h3", "", "Final state"), statusPill(summary.final_state));
  events.append(verdict);
  root.append(events);
}
