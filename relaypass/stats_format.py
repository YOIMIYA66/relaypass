"""Markdown, CSV and JSON output for persisted job statistics."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from .core import RelayError
from .validate import _is_link_or_junction

FORMATS = ("json", "markdown", "csv")
_FORMAT_ALIASES = {"md": "markdown"}
CSV_COLUMNS = (
    "backend", "jobs", "rounds", "gate_pass_rate", "avg_duration_ms", "median_duration_ms",
    "total_duration_ms", "total_credits", "total_cost_usd", "models",
)
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _md_inline(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _md_cell(value: Any) -> str:
    return _md_inline(value).replace("|", "\\|") or "-"


def _md_num(value: float | None, digits: int = 4) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _md_rate(value: float | None, numerator: int, denominator: int) -> str:
    if value is None:
        return "-"
    return f"{value * 100:.2f}% ({numerator}/{denominator})"


def _overview_rows(summary: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        ("Jobs", f"{summary.get('total_jobs', 0)} (skipped {summary.get('skipped_jobs', 0)})"),
        ("Flows", f"{summary.get('total_flows', 0)} (skipped {summary.get('skipped_flows', 0)})"),
        ("Rounds", str(summary.get("total_rounds", 0))),
        ("Gate pass rate (jobs)", _md_rate(summary.get("gate_pass_rate"), summary.get("gate_passed_jobs", 0), summary.get("gate_checked_jobs", 0))),
        (
            "Gate pass rate (rounds)",
            _md_rate(summary.get("round_gate_pass_rate"), summary.get("gate_passed_rounds", 0), summary.get("gate_checked_rounds", 0)),
        ),
        ("First-pass rate", _md_rate(
            summary.get("first_pass_rate"), summary.get("first_pass_jobs", 0), summary.get("first_pass_eligible", 0)
        )),
        ("Rework rate", _md_rate(summary.get("rework_rate"), summary.get("reworked_jobs", 0), summary.get("total_jobs", 0))),
        ("Total duration (ms)", _md_num(summary.get("total_duration_ms"), 0)),
        (
            "Avg / median / p95 duration (ms)",
            f"{_md_num(summary.get('avg_duration_ms'), 2)} / {_md_num(summary.get('median_duration_ms'), 2)}"
            f" / {_md_num(summary.get('p95_duration_ms'), 2)}",
        ),
        ("Total credits", _md_num(summary.get("total_credits"))),
        ("Total cost (USD)", _md_num(summary.get("total_cost_usd"), 6)),
        ("Flows with all gates passed", f"{summary.get('flows_all_gates_passed', 0)}/{summary.get('total_flows', 0)}"),
        ("Flow steps", str(summary.get("flows_total_steps", 0))),
    ]


def _md_table(headers: tuple[str, ...], rows: list[list[str]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(":---" for _ in headers) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _md_overview(stats: dict[str, Any]) -> list[str]:
    filters = _as_dict(stats.get("filters"))
    days, backend = filters.get("days"), filters.get("backend")
    window = "all time" if days is None else f"{days} day(s)"
    scope = "all backends" if backend is None else str(backend)
    lines = [
        "## relaypass stats",
        "",
        f"- Generated: {_md_inline(stats.get('generated_at'))}",
        f"- Window: {_md_inline(window)}",
        f"- Backend filter: {_md_inline(scope)}",
        "",
        "### Overview",
        "",
    ]
    summary = _as_dict(stats.get("summary"))
    lines += _md_table(("Metric", "Value"), [[name, value] for name, value in _overview_rows(summary)])
    lines += ["", "### Jobs by State", ""]
    states = _as_dict(summary.get("jobs_by_state"))
    if states:
        lines += _md_table(("State", "Jobs"), [[_md_cell(key), str(states[key])] for key in sorted(states)])
    else:
        lines.append("_No jobs recorded._")
    return lines


def _md_backends(stats: dict[str, Any]) -> list[str]:
    lines = ["", "### Per-Backend", ""]
    rows: list[list[str]] = []
    for item in stats.get("by_backend") or []:
        item = _as_dict(item)
        rows.append(
            [
                _md_cell(item.get("backend")),
                str(item.get("jobs", 0)),
                str(item.get("rounds", 0)),
                _md_rate(item.get("gate_pass_rate"), item.get("gate_passed_rounds", 0), item.get("gate_checked_rounds", 0)),
                _md_num(item.get("avg_duration_ms"), 2),
                _md_num(item.get("median_duration_ms"), 2),
                _md_num(item.get("total_duration_ms"), 0),
                _md_num(item.get("total_credits")),
                _md_num(item.get("total_cost_usd"), 6),
                _md_cell(", ".join(str(model) for model in item.get("models") or [])),
            ]
        )
    if rows:
        lines += _md_table(
            ("Backend", "Jobs", "Rounds", "Gate pass rate", "Avg ms", "Median ms", "Total ms", "Credits", "Cost (USD)", "Models"),
            rows,
        )
    else:
        lines.append("_No backend activity recorded._")
    return lines


def _md_violations(stats: dict[str, Any]) -> list[str]:
    lines = ["", "### Top Gate Violations", ""]
    rows: list[list[str]] = []
    for item in stats.get("top_gate_violations") or []:
        item = _as_dict(item)
        rows.append([_md_cell(item.get("violation")), str(item.get("count", 0)), _md_cell(item.get("sample"))])
    if rows:
        lines += _md_table(("Violation", "Count", "Sample"), rows)
    else:
        lines.append("_No gate violations recorded._")
    return lines


def render_stats_markdown(stats: dict[str, Any]) -> str:
    """Render a paste-ready GitHub Flavored Markdown summary without any local absolute paths."""
    text = "\n".join(_md_overview(stats) + _md_backends(stats) + _md_violations(stats)).rstrip() + "\n"
    state_dir = stats.get("state_dir")
    if isinstance(state_dir, str) and state_dir:
        tokens = [state_dir]
        posix = Path(state_dir).as_posix()
        if posix != state_dir:
            tokens.append(posix)
        for token in tokens:
            text = text.replace(token, "<state_dir>")
    return text


def _csv_text(value: Any) -> str:
    text = str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_PREFIXES) else text


def _csv_num(value: Any) -> str:
    return "" if value is None else str(value)


def render_stats_csv(stats: dict[str, Any]) -> str:
    """Render the per-backend table as RFC 4180-style CSV with spreadsheet formula prefixes neutralized."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for item in stats.get("by_backend") or []:
        item = _as_dict(item)
        writer.writerow(
            [
                _csv_text(item.get("backend") or ""),
                str(item.get("jobs", 0)),
                str(item.get("rounds", 0)),
                _csv_num(item.get("gate_pass_rate")),
                _csv_num(item.get("avg_duration_ms")),
                _csv_num(item.get("median_duration_ms")),
                _csv_num(item.get("total_duration_ms")),
                _csv_num(item.get("total_credits")),
                _csv_num(item.get("total_cost_usd")),
                _csv_text("; ".join(str(model) for model in item.get("models") or [])),
            ]
        )
    return buffer.getvalue()


def _reject_linked_output(target: Path) -> None:
    linked = [str(path) for path in (target, *target.parents) if _is_link_or_junction(path)]
    if linked:
        raise RelayError("unsafe_path", f"Refusing to write through linked path(s): {', '.join(linked)}")


def format_stats_output(stats: dict[str, Any], *, fmt: str = "json", output_path: Path | None = None) -> dict[str, Any]:
    """Render collected stats as JSON, Markdown, or CSV text and optionally write it to disk."""
    raw_value = str(fmt or "").strip().lower()
    normalized = _FORMAT_ALIASES.get(raw_value, raw_value)
    if normalized not in FORMATS:
        raise RelayError("invalid_args", f"Unsupported stats format {fmt!r}; expected one of {', '.join(FORMATS)} (or 'md')")
    if normalized == "json":
        text = json.dumps(stats, ensure_ascii=False, indent=2) + "\n"
    elif normalized == "markdown":
        text = render_stats_markdown(stats)
    else:
        text = render_stats_csv(stats)
    resolved: str | None = None
    if output_path is not None:
        target = Path(output_path).absolute()
        _reject_linked_output(target)
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
        resolved = str(target)
    return {
        "format": normalized,
        "output_path": resolved,
        "bytes": len(text.encode("utf-8")),
        "content": text if output_path is None else None,
    }
