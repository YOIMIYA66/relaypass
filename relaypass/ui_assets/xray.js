// Shared DOM primitives; never interpret job data as markup or CSS.
export function el(tag, cls = "", text = "") {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  node.textContent = text;
  return node;
}

export function button(label, cls, click) {
  const node = el("button", cls, label);
  node.type = "button";
  node.addEventListener("click", click);
  return node;
}

export const list = value => Array.isArray(value) ? value : [];

export function clip(value, cap = 48000) {
  const text = typeof value === "string" ? value : JSON.stringify(value ?? "", null, 2);
  const bytes = new TextEncoder().encode(text.slice(0, cap + 1));
  if (bytes.length <= cap) return text;
  return new TextDecoder().decode(bytes.subarray(0, cap - 32)) + "\n… [truncated]";
}

export function fold(title, value, open = false) {
  const details = el("details");
  details.open = open;
  details.append(el("summary", "", title), el("pre", "", clip(value) || "No evidence recorded."));
  return details;
}

function findings(title, items, tone) {
  const card = el("section", "box");
  const head = el("div", "row");
  head.append(el("h3", "", title), el("span", "pill " + (items.length ? tone : ""), items.length));
  card.append(head);
  if (items.length) {
    const ul = el("ul");
    for (const item of items.slice(0, 150)) ul.append(el("li", "", clip(item, 4096)));
    if (items.length > 150) ul.append(el("li", "muted", "Showing the first 150 findings."));
    card.append(ul);
  }
  return card;
}

function renderEvidence(root, job) {
  const gate = job.gate_details || {};
  const alert = (label, value, tone) => {
    if (Object.keys(value || {}).length) {
      root.append(el("div", "banner " + tone, label + "\n" + clip(value, 3000)));
    }
  };
  alert("Worktree overlap · shared paths", job.overlaps, "warn");
  alert("Secret findings · redacted", gate.secret_findings, "bad");
  alert("Git configuration drift", gate.git_config_drift, "bad");
  const evidence = el("div", "evidence");
  const verify = job.verify?.passed;
  evidence.append(fold("Gate evidence", gate),
    fold("Verification · " + (verify === true ? "PASS" : verify === false ? "FAIL" : "No result"), job.verify));
  const panels = el("div", "reviews");
  panels.append(findings("Blocking", list(job.reviews?.blocking), "bad"),
    findings("Advisory", list(job.reviews?.advisory), "warn"));
  root.append(evidence, panels);
}

function cell(line) {
  if (!line) return el("span", "blank");
  const kind = ["add", "del", "context", "meta"].includes(line.kind) ? line.kind : "meta";
  const prefix = {add: "+", del: "-", context: " ", meta: ""}[kind];
  return el("span", kind, prefix + line.text);
}

// Pair adjacent removed and added blocks, never across context or hunk boundaries.
function* diffRows(hunks, split) {
  for (const hunk of hunks) {
    yield [{kind: "meta", text: hunk.header}];
    const lines = list(hunk.lines);
    for (let i = 0; i < lines.length;) {
      const line = lines[i];
      if (!split || line.kind === "meta") {
        yield [line];
        i++;
      } else if (line.kind === "context") {
        yield [line, line];
        i++;
      } else if (line.kind === "del" || line.kind === "add") {
        const start = i;
        while (lines[i]?.kind === "del") i++;
        const mid = i;
        while (lines[i]?.kind === "add") i++;
        for (let j = 0; j < Math.max(mid - start, i - mid); j++) {
          yield [start + j < mid ? lines[start + j] : null, mid + j < i ? lines[mid + j] : null];
        }
      } else {
        i++;
      }
    }
  }
}

function pager(offset, size, more, move) {
  const nav = el("div", "row panelHead");
  const prev = button("Previous", "", () => move(offset - size));
  const next = button("Next", "", () => move(offset + size));
  prev.disabled = !offset;
  next.disabled = !more;
  nav.append(prev, el("code", "", "Page " + (offset / size + 1)), next);
  return nav;
}

function renderDiff(pane, file, view, offset = 0) {
  const head = el("div", "panelHead row");
  const path = file.old_path && file.old_path !== file.path ? file.old_path + " → " + file.path : file.path;
  head.append(el("code", "", path), el("span", "pill", file.status));
  const modes = el("div", "modes row push");
  for (const mode of ["Unified", "Split"]) {
    const choice = button(mode, "", () => {
      view.split = mode === "Split";
      renderDiff(pane, file, view);
    });
    choice.setAttribute("aria-pressed", String(view.split === (mode === "Split")));
    modes.append(choice);
  }
  head.append(modes);
  const diff = el("div", "diff scroll");
  diff.tabIndex = 0;
  diff.setAttribute("aria-label", view.split ? "Before on left, after on right" : "Unified diff");
  const size = 800;
  let index = 0;
  for (const pair of diffRows(list(file.hunks), view.split)) {
    if (index++ < offset) continue;
    if (index > offset + size) break;
    const line = el("div", pair.length === 2 ? "diffLine split" : "diffLine");
    for (const item of pair) line.append(cell(item));
    diff.append(line);
  }
  if (!index) diff.append(el("p", "empty", "No text hunks in this excerpt."));
  pane.replaceChildren(head, diff);
  if (index > size || offset) {
    pane.append(pager(offset, size, index > offset + size, n => renderDiff(pane, file, view, n)));
  }
}

function renderFiles(root, files, view) {
  const layout = el("div", "columns");
  const side = el("aside");
  const patch = el("section", "patch box");
  const pageSize = 120;
  let selected = Math.max(0, files.findIndex(file => file.path === view.path));
  function populate(start) {
    const folders = new Map();
    const tree = el("div", "tree scroll");
    const head = el("div", "panelHead row");
    head.append(el("h3", "", "Changed files"), el("span", "count push", files.length));
    side.replaceChildren(head, tree);
    if (files.length > pageSize) {
      side.append(pager(start, pageSize, start + pageSize < files.length, n => {
        selected = n;
        populate(n);
      }));
    }
    let active;
    for (let i = start; i < Math.min(start + pageSize, files.length); i++) {
      const file = files[i];
      const parts = file.path.split("/");
      let parent = tree;
      let key = "";
      for (let depth = 0; parts.length > 1 && depth < 5; depth++) {
        const dir = parts.shift();
        key += dir + "/";
        if (!folders.has(key)) {
          const folder = el("details", "directory");
          folder.open = true;
          folder.append(el("summary", "", dir));
          folders.set(key, folder);
          parent.append(folder);
        }
        parent = folders.get(key);
      }
      const select = () => {
        active?.removeAttribute("aria-current");
        active = entry;
        active.setAttribute("aria-current", "true");
        view.path = file.path;
        renderDiff(patch, file, view);
      };
      const entry = button("", "file stack", select);
      entry.title = file.path;
      const meters = el("span", "row");
      const [scope, tone] = file.scope === "allowed" ? ["allow_globs", "ok"] :
        file.scope === "denied" ? ["deny_globs", "bad"] : ["out-of-scope", "warn"];
      meters.append(el("span", "pill " + tone, scope), el("span", "delta push", "+" + file.added),
        el("span", "delta negative", "−" + file.removed));
      entry.append(el("span", "", parts.join("/")), meters);
      parent.append(entry);
      if (i === selected) select();
    }
  }
  populate(Math.floor(selected / pageSize) * pageSize);
  layout.append(side, patch);
  root.append(layout);
}

export function renderXray(root, job, view, request) {
  const files = list(job.files);
  const count = Math.max(files.length, Number.isSafeInteger(job.file_count) ? job.file_count : 0);
  const header = el("section", "box row verdict");
  const tone = job.gate_state === "PASS" ? "ok" :
    ["GATE_FAILED", "VERIFY_FAILED"].includes(job.gate_state) ? "bad" : "warn";
  header.append(el("span", "pill " + tone, job.gate_state || "UNKNOWN"),
    el("h2", "", job.job_id), el("span", "muted mono", job.state),
    el("code", "", count + " touched"));
  const actions = el("div", "row push");
  for (const [verb, label, cls] of [["revert", "Revert Job", "danger"], ["apply", "Apply Patch", "primary"]]) {
    const control = button(label, cls, () => request(job, verb, label, count));
    control.dataset.mutation = "true";
    control.disabled = job.truncated || (verb === "apply" && (!files.length || tone !== "ok"));
    actions.append(control);
  }
  header.append(actions);
  root.replaceChildren(header);
  if (job.truncated) {
    root.append(el("p", "banner warn", "Partial patch. Counts may be incomplete. Review the full patch locally before acting."));
  } else if (tone !== "ok") {
    root.append(el("p", "banner warn", "Apply requires a recorded passing gate. Inspect the gate and verification evidence."));
  }
  renderEvidence(root, job);
  if (files.length) renderFiles(root, files, view);
  else root.append(el("p", "empty box", "No patch files available for inspection."));
}
