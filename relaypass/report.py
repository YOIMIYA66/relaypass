"""Standalone Markdown / HTML audit report generator for persisted relaypass jobs."""

from __future__ import annotations

import contextlib
import html
import os
import re
from pathlib import Path
from typing import Any

from .core import RelayError
from .report_sarif import render_sarif_report
from .store import JobStore

FORMATS = ("markdown", "html", "sarif")
_FORMAT_ALIASES = {"md": "markdown"}
MAX_EXCERPT_CHARS = 4000
MAX_BRIEF_CHARS = 2000
_NOTE_LABELS = ("summary", "question", "reason")


def _normalize_format(fmt: str) -> str:
    value = str(fmt or "").strip().lower()
    value = _FORMAT_ALIASES.get(value, value)
    if value not in FORMATS:
        raise RelayError(
            "invalid_args", f"Unsupported report format {fmt!r}; expected one of {', '.join(FORMATS)} (or 'md')"
        )
    return value


def _num(value: Any) -> float | None:
    return None if isinstance(value, bool) or not isinstance(value, (int, float)) else float(value)


def _int(value: Any) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _str_list(value: Any) -> list[str]:
    return [str(item) for item in value if item is not None] if isinstance(value, (list, tuple)) else []


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _excerpt(value: Any, limit: int = MAX_EXCERPT_CHARS) -> str:
    text = _text(value).strip()
    return text if len(text) <= limit else f"{text[:limit]}\n... [truncated at {limit} of {len(text)} characters]"


def _fenced(text: str, lang: str = "") -> str:
    fence = "`" * max(3, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


def _first_num(*candidates: Any) -> float | None:
    for candidate in candidates:
        number = _num(candidate)
        if number is not None:
            return number
    return None


def _round_usage(record: dict[str, Any]) -> tuple[float | None, float | None]:
    usage, parsed = _as_dict(record.get("usage")), _as_dict(record.get("parsed"))
    credits = _first_num(record.get("credits"), usage.get("credits"), parsed.get("credits"))
    cost = _first_num(record.get("cost_usd"), usage.get("cost_usd"), parsed.get("cost_usd"))
    return credits, cost


def _totals(job: dict[str, Any], rounds: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    budget = _as_dict(job.get("budget"))
    credits, cost = _num(budget.get("total_credits")), _num(budget.get("total_cost_usd"))
    if credits is not None or cost is not None:
        return credits, cost
    credits_sum, cost_sum, has_credits, has_cost = 0.0, 0.0, False, False
    for record in rounds:
        round_credits, round_cost = _round_usage(record)
        has_credits, has_cost = has_credits or round_credits is not None, has_cost or round_cost is not None
        credits_sum, cost_sum = credits_sum + (round_credits or 0.0), cost_sum + (round_cost or 0.0)
    if has_credits or has_cost:
        return (round(credits_sum, 6) if has_credits else None, round(cost_sum, 6) if has_cost else None)
    summary = _as_dict(job.get("credits_summary"))
    return _num(summary.get("total_credits")), _num(summary.get("total_cost_usd"))


def _round_view(record: dict[str, Any], index: int) -> dict[str, Any]:
    parsed, gate = _as_dict(record.get("parsed")), _as_dict(record.get("gate"))
    credits, cost = _round_usage(record)
    view: dict[str, Any] = {key: _text(record.get(key)) for key in ("kind", "role", "backend", "model")}
    view.update({key: _text(parsed.get(key)) for key in ("status", *_NOTE_LABELS)})
    view.update({
        "index": _int(record.get("round_index")) or index,
        "inferred": bool(parsed.get("inferred")),
        "duration_ms": _int(record.get("duration_ms")),
        "credits": credits, "cost_usd": cost,
        "gate_passed": bool(gate.get("passed", True)),
        "gate_violations": _str_list(gate.get("violations")),
    })
    return view


def _verify_view(job: dict[str, Any]) -> dict[str, Any] | None:
    verify = job.get("last_verify")
    if not isinstance(verify, dict):
        return None
    results: list[dict[str, Any]] = []
    for item in verify.get("results") or []:
        if not isinstance(item, dict):
            continue
        results.append(
            {
                "cmd": _text(item.get("command") or item.get("cmd")),
                "returncode": item.get("exit_code", item.get("returncode")),
                "passed": bool(item.get("passed")), "timed_out": bool(item.get("timed_out")),
                "duration_ms": _int(item.get("duration_ms")),
                "stdout": _excerpt(item.get("stdout_tail") or item.get("stdout")),
                "stderr": _excerpt(item.get("stderr_tail") or item.get("stderr")),
            }
        )
    return {"passed": bool(verify.get("passed")), "results": results} if results else None


def _read_text_file(path_value: Any, limit: int) -> str:
    if not isinstance(path_value, str) or not path_value:
        return ""
    try:
        return _excerpt(Path(path_value).read_text(encoding="utf-8", errors="replace"), limit)
    except OSError:
        return ""


def _review_entry(record: dict[str, Any], parsed: dict[str, Any], gate: dict[str, Any], findings: str) -> dict[str, Any]:
    entry: dict[str, Any] = {key: _text(record.get(key)) for key in ("backend", "model")}
    entry.update({key: _text(parsed.get(key)) for key in _NOTE_LABELS})
    entry.update({
        "round_index": _int(record.get("round_index")),
        "verdict": _text(parsed.get("status") or parsed.get("verdict")),
        "inferred": bool(parsed.get("inferred")),
        "gate_passed": bool(gate.get("passed", gate.get("gate_passed", True))),
        "gate_violations": _str_list(gate.get("violations") or gate.get("gate_violations")),
        "findings": findings,
    })
    return entry


def _review_views(job: dict[str, Any], rounds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reviews = [record for record in rounds if _text(record.get("kind")) == "review"]
    last = job.get("last_review")
    if isinstance(last, dict) and not any(_int(r.get("round_index")) == _int(last.get("round_index")) for r in reviews):
        reviews.append(last)
    return [
        _review_entry(
            record,
            _as_dict(record.get("parsed")) or record,
            _as_dict(record.get("gate")) or record,
            _read_text_file(record.get("response_path") or record.get("report_path"), MAX_EXCERPT_CHARS),
        )
        for record in reviews
    ]


def _load_patch(job: dict[str, Any], job_dir: Path, max_patch_bytes: int) -> dict[str, Any] | None:
    patch_path = job.get("patch_path")
    candidates = [Path(patch_path)] if isinstance(patch_path, str) and patch_path else []
    candidates.append(job_dir / "changes.patch")
    limit = max(0, _int(max_patch_bytes))
    for candidate in candidates:
        try:
            raw = candidate.read_bytes() if candidate.is_file() else b""
        except OSError:
            continue
        if not raw:
            continue
        return {
            "path": str(candidate), "bytes": len(raw),
            "note": f"[patch truncated: showing the first {limit} of {len(raw)} bytes]" if len(raw) > limit else "",
            "text": raw[:limit].decode("utf-8", errors="replace"),
        }
    return None


def _error_view(job: dict[str, Any]) -> dict[str, Any] | None:
    error = job.get("last_error")
    if not isinstance(error, dict):
        return None
    view = {key: _text(error.get(key)) for key in ("code", "message")}
    view["phase"] = _text(job.get("last_error_phase"))
    return view


def _collect_report_data(
    job: dict[str, Any], *, job_dir: Path, include_patch: bool, max_patch_bytes: int
) -> dict[str, Any]:
    rounds = [record for record in (job.get("rounds") or []) if isinstance(record, dict)]
    views = [_round_view(record, index) for index, record in enumerate(rounds, start=1)]
    credits, cost = _totals(job, rounds)
    text_keys = ("job_id", "state", "backend", "model", "effort", "role", "cwd", "created_at", "updated_at")
    data: dict[str, Any] = {key: _text(job.get(key)) for key in text_keys}
    data.update({
        "brief": _excerpt(job.get("brief"), MAX_BRIEF_CHARS),
        "allow_globs": _str_list(job.get("allow_globs")),
        "deny_globs": _str_list(job.get("deny_globs")),
        "rounds": views, "duration_ms": sum(view["duration_ms"] for view in views),
        "credits": credits, "cost_usd": cost,
        "touched_files": _str_list(job.get("touched_files")),
        "verify": _verify_view(job), "reviews": _review_views(job, rounds),
        "last_error": _error_view(job),
        "patch": _load_patch(job, job_dir, max_patch_bytes) if include_patch else None,
    })
    return data


def _write_output(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def generate_job_report(
    store: JobStore,
    job_id: str,
    *,
    fmt: str = "markdown",
    output_path: Path | None = None,
    include_patch: bool = True,
    max_patch_bytes: int = 200_000,
) -> dict[str, Any]:
    """Render a standalone audit report for a persisted job and optionally write it to disk."""
    normalized = _normalize_format(fmt)
    job = store.load_job(job_id)
    data = _collect_report_data(
        job, job_dir=store.job_dir(job_id), include_patch=include_patch, max_patch_bytes=max_patch_bytes
    )
    rendered = {
        "html": render_html_report, "sarif": render_sarif_report, "markdown": render_markdown_report,
    }[normalized](data)
    resolved: str | None = None
    if output_path is not None:
        target = Path(output_path).resolve()
        _write_output(target, rendered)
        resolved = str(target)
    return {
        "job_id": job_id,
        "state": _text(job.get("state")),
        "format": normalized,
        "output_path": resolved,
        "bytes": len(rendered.encode("utf-8")),
        "summary": {
            "rounds": len(data["rounds"]), "duration_ms": data["duration_ms"],
            "credits": data["credits"], "cost_usd": data["cost_usd"],
            "touched_files": len(data["touched_files"]), "patch_included": bool(data["patch"]),
        },
        "content": rendered if output_path is None else None,
    }


# ---- Markdown rendering ----


def _md_cell(value: Any) -> str:
    return _text(value).replace("\n", " ").strip().replace("|", "\\|") or "-"


def _md_num(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _meta_rows(data: dict[str, Any]) -> list[tuple[str, Any]]:
    return [
        ("Job ID", data["job_id"]), ("State", data["state"]),
        ("Backend / Model", f"{data['backend'] or '-'} / {data['model'] or '-'}"),
        ("Role", data["role"] or "-"), ("Effort", data["effort"] or "-"),
        ("Created", data["created_at"] or "-"), ("Updated", data["updated_at"] or "-"),
        ("Working directory", data["cwd"] or "-"), ("Rounds", len(data["rounds"])),
        ("Total duration (ms)", data["duration_ms"]), ("Touched files", len(data["touched_files"])),
        ("Total credits", _md_num(data["credits"])), ("Total cost (USD)", _md_num(data["cost_usd"], 6)),
    ]


def _md_notes(view: dict[str, Any], lines: list[str]) -> None:
    lines += [f"- {label}: {view[label]}" for label in _NOTE_LABELS if view[label]]
    lines += [f"- gate violation: {item}" for item in view["gate_violations"]]


def _md_rounds(data: dict[str, Any]) -> list[str]:
    lines = ["## Rounds & Mechanical Gates", ""]
    if not data["rounds"]:
        return lines + ["_No rounds recorded._", ""]
    for view in data["rounds"]:
        gate = "PASS" if view["gate_passed"] else "FAIL"
        lines += [
            f"### Round {view['index']} — {view['kind'] or view['role'] or 'round'} (gate {gate})\n\n"
            f"- backend/model: `{view['backend'] or '-'}/{view['model'] or '-'}`\n"
            f"- status: `{view['status'] or '-'}`{' (inferred)' if view['inferred'] else ''}\n"
            f"- duration_ms: `{view['duration_ms']}`; credits: `{_md_num(view['credits'])}`; "
            f"cost_usd: `{_md_num(view['cost_usd'], 6)}`",
            "",
        ]
        _md_notes(view, lines)
        lines.append("")
    return lines


def _md_verify(data: dict[str, Any]) -> list[str]:
    verify = data["verify"]
    lines = ["## Verification Results", ""]
    if not verify:
        return lines + ["_No verification commands recorded._", ""]
    lines += [f"Overall: **{'PASS' if verify['passed'] else 'FAIL'}**", ""]
    for item in verify["results"]:
        lines += [
            f"### `{item['cmd'] or '(command)'}` — exit `{item['returncode']}`\n\n"
            f"- passed: `{item['passed']}`; timed_out: `{item['timed_out']}`; duration_ms: `{item['duration_ms']}`",
            "",
        ]
        for stream in ("stdout", "stderr"):
            if item[stream]:
                lines += [f"{stream}:", "", _fenced(item[stream]), ""]
        lines.append("")
    return lines


def _md_reviews(data: dict[str, Any]) -> list[str]:
    lines = ["## Independent Review", ""]
    if not data["reviews"]:
        return lines + ["_No independent review recorded._", ""]
    for review in data["reviews"]:
        gate = "PASS" if review["gate_passed"] else "FAIL"
        lines += [
            f"### Round {review['round_index']} — verdict `{review['verdict'] or '-'}` (gate {gate})\n\n"
            f"- reviewer: `{review['backend'] or '-'}/{review['model'] or '-'}`; inferred: `{review['inferred']}`",
        ]
        _md_notes(review, lines)
        if review["findings"]:
            lines += ["", "Findings:", "", _fenced(review["findings"])]
        lines.append("")
    return lines


def _md_files(data: dict[str, Any]) -> list[str]:
    files = [f"- `{path}`" for path in data["touched_files"]] or ["_No touched files recorded._"]
    return ["## Touched Files", "", *files, ""]


def _md_patch(data: dict[str, Any]) -> list[str]:
    patch = data["patch"]
    if not patch:
        return []
    head = ["## Changes Patch", "", f"- source: `{patch['path']}` ({patch['bytes']} bytes)", ""]
    note = [f"> {patch['note']}", ""] if patch["note"] else []
    return head + note + [_fenced(patch["text"], "diff"), ""]


def render_markdown_report(data: dict[str, Any]) -> str:
    """Render a GitHub-flavored Markdown audit report from collected job data."""
    lines = [f"# relaypass audit report — {data['job_id']}", "", "| Field | Value |", "| :--- | :--- |"]
    lines += [f"| {name} | {_md_cell(value)} |" for name, value in _meta_rows(data)]
    lines += ["", "## Task Brief", "", data["brief"] or "_No brief recorded._", ""]
    if data["allow_globs"] or data["deny_globs"]:
        lines += ["## Scope Guardrails", ""]
        lines += [f"- allow: `{glob}`" for glob in data["allow_globs"]]
        lines += [f"- deny: `{glob}`" for glob in data["deny_globs"]]
        lines.append("")
    lines += _md_rounds(data) + _md_verify(data) + _md_reviews(data) + _md_files(data) + _md_patch(data)
    error = data["last_error"]
    if error:
        lines += [
            "## Last Error",
            "",
            f"- code: `{error['code']}`; phase: `{error['phase'] or '-'}`",
            f"- message: {error['message']}",
        ]
    return "\n".join(lines).rstrip() + "\n"


# ---- Standalone offline HTML rendering ----

_HTML_STYLE = "\n".join(
    (
        ":root { color-scheme: light dark; --bg:#ffffff; --fg:#1b1f24; --muted:#57606a; --border:#d0d7de;"
        " --code-bg:#f6f8fa; --pass:#1a7f37; --fail:#cf222e; }",
        "@media (prefers-color-scheme: dark) { :root { --bg:#0d1117; --fg:#e6edf3; --muted:#9198a1;"
        " --border:#30363d; --code-bg:#161b22; --pass:#3fb950; --fail:#f85149; } }",
        "* { box-sizing: border-box; } ul { padding-left:1.2rem; margin:.4rem 0; }",
        'body { margin:0; padding:2rem 1rem; background:var(--bg); color:var(--fg);'
        ' font:15px/1.6 -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; }'
        " main { max-width:60rem; margin:0 auto; }",
        "h1 { font-size:1.6rem; margin:0 0 .5rem; } h3 { font-size:1rem; margin:1.2rem 0 .4rem; }"
        " h2 { font-size:1.2rem; margin:2rem 0 .5rem; border-bottom:1px solid var(--border); padding-bottom:.35rem; }",
        "table { border-collapse:collapse; width:100%; margin:1rem 0; } th { width:16rem; }"
        " th, td { border:1px solid var(--border); padding:.45rem .6rem; text-align:left; vertical-align:top; }",
        "code, pre { font-family:ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }"
        " pre { background:var(--code-bg); border:1px solid var(--border); border-radius:6px; padding:.75rem;"
        " overflow:auto; white-space:pre-wrap; word-break:break-word; margin:.5rem 0; }",
        ".badge { display:inline-block; border:1px solid var(--border); border-radius:999px; padding:.05rem .55rem;"
        " font-size:.78rem; font-weight:600; } .muted { color:var(--muted); }"
        " .badge.pass { color:var(--pass); } .badge.fail { color:var(--fail); }",
        "details { border:1px solid var(--border); border-radius:6px; padding:.5rem .75rem; margin:.6rem 0; }"
        " summary { cursor:pointer; font-weight:600; }",
    )
)


def _h(value: Any) -> str:
    return html.escape(_text(value), quote=True)


def _badge(passed: bool) -> str:
    return f'<span class="badge {"pass" if passed else "fail"}">{"PASS" if passed else "FAIL"}</span>'


def _html_list(items: list[str]) -> str:
    if not items:
        return '<p class="muted">None.</p>'
    return "<ul>" + "".join(f"<li><code>{_h(item)}</code></li>" for item in items) + "</ul>"


def _html_notes(view: dict[str, Any]) -> str:
    notes = "".join(f"<p><strong>{_h(label)}:</strong> {_h(view[label])}</p>" for label in _NOTE_LABELS if view[label])
    return notes + _html_list(view["gate_violations"])


def _html_meta(data: dict[str, Any]) -> str:
    rows = "".join(f"<tr><th>{_h(name)}</th><td>{_h(value)}</td></tr>" for name, value in _meta_rows(data))
    return f"<table><tbody>{rows}</tbody></table>"


def _html_scope(data: dict[str, Any]) -> str:
    if not data["allow_globs"] and not data["deny_globs"]:
        return ""
    return (
        f"<h2>Scope Guardrails</h2><h3>Allowed</h3>{_html_list(data['allow_globs'])}"
        f"<h3>Denied</h3>{_html_list(data['deny_globs'])}"
    )


def _html_rounds(data: dict[str, Any]) -> str:
    if not data["rounds"]:
        return '<h2>Rounds &amp; Mechanical Gates</h2><p class="muted">No rounds recorded.</p>'
    parts = ["<h2>Rounds &amp; Mechanical Gates</h2>"]
    for view in data["rounds"]:
        title = f"Round {view['index']} — {view['kind'] or view['role'] or 'round'}"
        facts = (
            f"backend/model: {_h(view['backend'] or '-')}/{_h(view['model'] or '-')}"
            f" · status: {_h(view['status'] or '-')} · duration_ms: {_h(view['duration_ms'])}"
            f" · credits: {_h(_md_num(view['credits']))} · cost_usd: {_h(_md_num(view['cost_usd'], 6))}"
        )
        body = f'<p class="muted">{facts}</p>{_html_notes(view)}'
        parts.append(f"<details><summary>{_h(title)} {_badge(view['gate_passed'])}</summary>{body}</details>")
    return "".join(parts)


def _html_verify(data: dict[str, Any]) -> str:
    verify = data["verify"]
    if not verify:
        return '<h2>Verification Results</h2><p class="muted">No verification commands recorded.</p>'
    parts = [f"<h2>Verification Results</h2><p>Overall: {_badge(verify['passed'])}</p>"]
    for item in verify["results"]:
        title = f"{item['cmd'] or '(command)'} — exit {item['returncode']}"
        facts = f"timed_out: {_h(item['timed_out'])} · duration_ms: {_h(item['duration_ms'])}"
        streams = "".join(
            f"<h3>{stream}</h3><pre>{_h(item[stream])}</pre>" for stream in ("stdout", "stderr") if item[stream]
        )
        parts.append(
            f"<details><summary>{_h(title)} {_badge(item['passed'])}</summary>"
            f'<p class="muted">{facts}</p>{streams}</details>'
        )
    return "".join(parts)


def _html_reviews(data: dict[str, Any]) -> str:
    if not data["reviews"]:
        return '<h2>Independent Review</h2><p class="muted">No independent review recorded.</p>'
    parts = ["<h2>Independent Review</h2>"]
    for review in data["reviews"]:
        title = f"Round {review['round_index']} — verdict {review['verdict'] or '-'}"
        facts = (
            f"reviewer: {_h(review['backend'] or '-')}/{_h(review['model'] or '-')}"
            f" · inferred: {_h(review['inferred'])}"
        )
        findings = f"<h3>Findings</h3><pre>{_h(review['findings'])}</pre>" if review["findings"] else ""
        parts.append(
            f"<details><summary>{_h(title)} {_badge(review['gate_passed'])}</summary>"
            f'<p class="muted">{facts}</p>{_html_notes(review)}{findings}</details>'
        )
    return "".join(parts)


def _html_files(data: dict[str, Any]) -> str:
    return f'<h2>Touched Files</h2>{_html_list(data["touched_files"])}'


def _html_patch(data: dict[str, Any]) -> str:
    patch = data["patch"]
    if not patch:
        return ""
    note = f'<p class="muted">{_h(patch["note"])}</p>' if patch["note"] else ""
    return (
        f'<h2>Changes Patch</h2><p class="muted">{_h(patch["path"])} ({_h(patch["bytes"])} bytes)</p>'
        f"{note}<details><summary>Diff</summary><pre>{_h(patch['text'])}</pre></details>"
    )


def _html_error(data: dict[str, Any]) -> str:
    error = data["last_error"]
    if not error:
        return ""
    return (
        f"<h2>Last Error</h2><p><code>{_h(error['code'])}</code> (phase: {_h(error['phase'] or '-')})</p>"
        f"<pre>{_h(error['message'])}</pre>"
    )


def render_html_report(data: dict[str, Any]) -> str:
    """Render a single-file, fully offline HTML5 audit report with no external resources."""
    title = f"relaypass audit report — {_h(data['job_id'])}"
    subtitle = (
        f'state: {_h(data["state"] or "-")} · backend: {_h(data["backend"] or "-")}'
        f' · model: {_h(data["model"] or "-")}'
    )
    sections = "".join(
        (
            _html_scope(data), _html_rounds(data), _html_verify(data), _html_reviews(data),
            _html_files(data), _html_patch(data), _html_error(data),
        )
    )
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{title}</title>\n<style>\n{_HTML_STYLE}\n</style>\n</head>\n<body>\n<main>\n"
        f'<h1>{title}</h1>\n<p class="muted">{subtitle}</p>\n'
        f"<h2>Summary</h2>\n{_html_meta(data)}\n"
        f"<h2>Task Brief</h2>\n<pre>{_h(data['brief'] or '(no brief recorded)')}</pre>\n"
        f"{sections}\n</main>\n</body>\n</html>\n"
    )
