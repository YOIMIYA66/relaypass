"""Offline tests for vendor-neutral local execution telemetry."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.stats import (
    CSV_COLUMNS,
    FORMATS,
    SECONDS_PER_DAY,
    collect_stats,
    format_stats_output,
    render_stats_csv,
    render_stats_markdown,
)
from relaypass.store import JobStore

NOW = float(int(time.time()))
DAY = SECONDS_PER_DAY
CSV_HEADER = "backend,jobs,rounds,gate_pass_rate,avg_duration_ms,median_duration_ms,total_duration_ms,total_credits,total_cost_usd,models"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _iso_z(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _round(
    kind: str,
    backend: str,
    *,
    duration_ms: int | None = 1000,
    model: str | None = "model-a",
    gate: dict[str, Any] | None = None,
    credits: float | None = None,
    cost_usd: float | None = None,
    **extra: Any,
) -> dict[str, Any]:
    record: dict[str, Any] = {"kind": kind, "backend": backend, "gate": {"passed": True} if gate is None else gate}
    if duration_ms is not None:
        record["duration_ms"] = duration_ms
    if model is not None:
        record["model"] = model
    if credits is not None:
        record["credits"] = credits
    if cost_usd is not None:
        record["cost_usd"] = cost_usd
    record.update(extra)
    return record


def _write_job(store: JobStore, job_id: str, data: dict[str, Any], *, age_days: float = 0.0, no_stamp: bool = False) -> Path:
    path = store.jobs_dir / job_id
    path.mkdir(parents=True, exist_ok=True)
    stamp = _iso(NOW - age_days * DAY)
    if not no_stamp:
        data.setdefault("created_at", stamp)
        data.setdefault("updated_at", stamp)
    (path / "job.json").write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (NOW - age_days * DAY, NOW - age_days * DAY))
    return path


def _write_flow(store: JobStore, flow_id: str, data: dict[str, Any], *, age_days: float = 0.0, no_stamp: bool = False) -> Path:
    path = store.root / "flows" / flow_id
    path.mkdir(parents=True, exist_ok=True)
    stamp = _iso(NOW - age_days * DAY)
    if not no_stamp:
        data.setdefault("created_at", stamp)
        data.setdefault("updated_at", stamp)
    (path / "flow.json").write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (NOW - age_days * DAY, NOW - age_days * DAY))
    return path


def _seed(tmp_path: Path) -> JobStore:
    store = _store(tmp_path)
    _write_job(
        store,
        "job-reworked",
        {
            "job_id": "job-reworked",
            "state": "done",
            "backend": "alpha",
            "rounds": [
                _round("worker", "alpha", duration_ms=1000, credits=10, cost_usd=0.1),
                _round("worker", "alpha", duration_ms=3000, credits=20, cost_usd=0.2),
                _round("review", "beta", duration_ms=500, model="model-b", credits=5, cost_usd=0.05),
            ],
        },
    )
    _write_job(
        store,
        "job-single",
        {
            "job_id": "job-single",
            "state": "done",
            "backend": "beta",
            "rounds": [_round("readonly", "beta", duration_ms=2000, model="model-b", credits=2, cost_usd=0.02)],
        },
    )
    _write_job(
        store,
        "job-gate-failed",
        {
            "job_id": "job-gate-failed",
            "state": "gate_failed",
            "backend": "alpha",
            "credits_summary": {"total_credits": 7, "total_cost_usd": 0.5},
            "rounds": [
                _round(
                    "worker",
                    "alpha",
                    duration_ms=4000,
                    gate={
                        "passed": False,
                        "violations": [
                            "Modified path outside --allow whitelist: a.py",
                            "Modified path outside --allow whitelist: b.py",
                            "Modified forbidden path: .env",
                            "Unauthorized git commit/HEAD change: before=1 after=2",
                            "Read-only role 'reviewer' modified workspace files: x.py",
                        ],
                    },
                )
            ],
        },
    )
    _write_flow(
        store,
        "flow-ok",
        {
            "flow_id": "flow-ok",
            "completed_stages": {},
            "trace": [
                {"stage": "build", "backend": "alpha", "gate_passed": True},
                {"stage": "review", "backend": "beta", "gate_passed": True},
            ],
        },
    )
    _write_flow(
        store,
        "flow-bad",
        {"flow_id": "flow-bad", "completed_stages": {}, "trace": [{"stage": "build", "gate_passed": True}, {"gate_passed": False}]},
    )
    return store


def _backend(stats: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [item for item in stats["by_backend"] if item["backend"] == name]
    assert len(matches) == 1, stats["by_backend"]
    return matches[0]


# ---- Empty state ----


def test_empty_state_dir_reports_zero_totals_and_null_rates(tmp_path: Path) -> None:
    stats = collect_stats(_store(tmp_path), now=NOW)
    summary = stats["summary"]
    assert stats["state_dir"] == str(tmp_path / "state")
    assert stats["filters"] == {"days": None, "backend": None}
    assert summary == {
        "total_jobs": 0,
        "total_flows": 0,
        "total_rounds": 0,
        "skipped_jobs": 0,
        "skipped_flows": 0,
        "jobs_by_state": {},
        "gate_checked_jobs": 0,
        "gate_passed_jobs": 0,
        "gate_pass_rate": None,
        "gate_checked_rounds": 0,
        "gate_passed_rounds": 0,
        "round_gate_pass_rate": None,
        "reworked_jobs": 0,
        "rework_rate": None,
        "first_pass_jobs": 0,
        "first_pass_eligible": 0,
        "first_pass_rate": None,
        "total_duration_ms": None,
        "avg_duration_ms": None,
        "median_duration_ms": None,
        "p95_duration_ms": None,
        "total_credits": None,
        "total_cost_usd": None,
        "flows_all_gates_passed": 0,
        "flows_total_steps": 0,
    }
    assert stats["by_backend"] == []
    assert stats["top_gate_violations"] == []
    json.loads(format_stats_output(stats)["content"])
    assert "relaypass stats" in format_stats_output(stats, fmt="md")["content"]
    assert format_stats_output(stats, fmt="csv")["content"] == CSV_HEADER + "\n"


def test_missing_jobs_dir_is_treated_as_empty(tmp_path: Path) -> None:
    store = _store(tmp_path)
    shutil.rmtree(store.jobs_dir)
    stats = collect_stats(store)
    assert stats["summary"]["total_jobs"] == 0
    assert stats["summary"]["skipped_jobs"] == 0


# ---- Aggregation ----


def test_multi_job_multi_backend_aggregation(tmp_path: Path) -> None:
    stats = collect_stats(_seed(tmp_path), now=NOW)
    summary = stats["summary"]
    assert (summary["total_jobs"], summary["total_flows"], summary["total_rounds"]) == (3, 2, 5)
    assert summary["jobs_by_state"] == {"done": 2, "gate_failed": 1}
    assert (summary["gate_checked_jobs"], summary["gate_passed_jobs"]) == (3, 2)
    assert summary["gate_pass_rate"] == 0.6667
    assert (summary["gate_checked_rounds"], summary["gate_passed_rounds"]) == (5, 4)
    assert summary["round_gate_pass_rate"] == 0.8
    assert (summary["reworked_jobs"], summary["rework_rate"]) == (1, 0.3333)
    assert summary["total_duration_ms"] == 10500
    assert (summary["avg_duration_ms"], summary["median_duration_ms"], summary["p95_duration_ms"]) == (3500.0, 4000.0, 4450.0)
    assert (summary["total_credits"], summary["total_cost_usd"]) == (44.0, 0.87)
    assert (summary["flows_all_gates_passed"], summary["flows_total_steps"]) == (1, 4)

    alpha, beta = _backend(stats, "alpha"), _backend(stats, "beta")
    assert [item["backend"] for item in stats["by_backend"]] == ["alpha", "beta"]
    assert (alpha["jobs"], alpha["rounds"], alpha["gate_checked_rounds"], alpha["gate_passed_rounds"]) == (2, 3, 3, 2)
    assert alpha["gate_pass_rate"] == 0.6667
    assert (alpha["avg_duration_ms"], alpha["median_duration_ms"], alpha["total_duration_ms"]) == (2666.67, 3000.0, 8000)
    assert (alpha["total_credits"], alpha["total_cost_usd"], alpha["models"]) == (37.0, 0.8, ["model-a"])
    assert (beta["jobs"], beta["rounds"], beta["gate_pass_rate"]) == (1, 2, 1.0)
    assert (beta["avg_duration_ms"], beta["median_duration_ms"], beta["total_duration_ms"]) == (1250.0, 1250.0, 2500)
    assert (beta["total_credits"], beta["total_cost_usd"], beta["models"]) == (7.0, 0.07, ["model-b"])


def test_gate_failed_state_counts_as_checked_even_without_gate_rounds(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_job(store, "job-flagged", {"job_id": "job-flagged", "state": "gate_failed", "backend": "alpha", "rounds": []})
    stats = collect_stats(store, now=NOW)
    summary = stats["summary"]
    assert (summary["total_jobs"], summary["total_rounds"]) == (1, 0)
    assert (summary["gate_checked_jobs"], summary["gate_passed_jobs"], summary["gate_pass_rate"]) == (1, 0, 0.0)
    assert summary["round_gate_pass_rate"] is None
    assert summary["jobs_by_state"] == {"gate_failed": 1}


def test_round_usage_is_read_from_nested_usage_and_parsed_and_ignores_bad_values(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rounds = [
        {"kind": "worker", "backend": "alpha", "usage": {"credits": 1.5, "cost_usd": 0.25}, "gate": {}},
        {"kind": "worker", "backend": "alpha", "parsed": {"credits": 2, "cost_usd": 0.5}, "gate": {}},
        {"kind": "worker", "backend": "alpha", "credits": True, "cost_usd": float("nan"), "usage": {"credits": "9"}, "gate": {}},
        {"kind": "worker", "backend": "alpha", "credits": float("inf"), "gate": {}},
    ]
    _write_job(store, "job-usage", {"job_id": "job-usage", "state": "done", "backend": "alpha", "rounds": rounds, "credits_summary": {"total_credits": 99}})
    stats = collect_stats(store, now=NOW)
    assert (stats["summary"]["total_credits"], stats["summary"]["total_cost_usd"]) == (3.5, 0.75)
    assert stats["summary"]["gate_checked_rounds"] == 0


def test_credits_summary_fallback_is_skipped_when_rounds_report_usage(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rounds = [_round("worker", "alpha", credits=4)]
    _write_job(store, "job-mixed", {"job_id": "job-mixed", "state": "done", "backend": "alpha", "rounds": rounds, "credits_summary": {"total_credits": 99, "total_cost_usd": 9.0}})
    stats = collect_stats(store, now=NOW)
    assert (stats["summary"]["total_credits"], stats["summary"]["total_cost_usd"]) == (4.0, None)


def test_job_without_backend_counts_under_its_first_round_backend(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_job(store, "job-orphan", {"job_id": "job-orphan", "state": "done", "rounds": [_round("worker", "gamma"), _round("review", "delta")]})
    stats = collect_stats(store, now=NOW)
    assert [item["backend"] for item in stats["by_backend"]] == ["delta", "gamma"]
    assert (_backend(stats, "gamma")["jobs"], _backend(stats, "delta")["jobs"]) == (1, 0)


# ---- Filters ----


def test_days_window_filters_jobs_and_flows_with_deterministic_now(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_job(store, "job-old", {"job_id": "job-old", "state": "done", "backend": "alpha", "rounds": [_round("worker", "alpha", duration_ms=100)]}, age_days=10)
    _write_job(store, "job-edge", {"job_id": "job-edge", "state": "done", "backend": "alpha", "rounds": [_round("worker", "alpha", duration_ms=300)]}, age_days=2)
    _write_job(store, "job-no-stamp", {"job_id": "job-no-stamp", "state": "done", "backend": "alpha", "rounds": []}, age_days=30, no_stamp=True)
    _write_flow(store, "flow-old", {"flow_id": "flow-old", "trace": [{"gate_passed": True}]}, age_days=10)
    stamp = _iso_z(NOW - 0.5 * DAY)
    stale_dir = _write_job(store, "job-updated", {"job_id": "job-updated", "state": "done", "backend": "alpha", "created_at": _iso(NOW - 30 * DAY), "updated_at": stamp, "rounds": [_round("worker", "alpha", duration_ms=50)]}, age_days=30)
    os.utime(stale_dir, (NOW - 30 * DAY, NOW - 30 * DAY))

    stats = collect_stats(store, days=2, now=NOW)
    summary = stats["summary"]
    assert stats["filters"] == {"days": 2.0, "backend": None}
    assert summary["total_jobs"] == 2  # job-edge sits exactly on the boundary; job-updated wins via updated_at (Z suffix) over stale mtime
    assert summary["jobs_by_state"] == {"done": 2}
    assert summary["total_duration_ms"] == 350
    assert (summary["total_flows"], summary["flows_total_steps"]) == (0, 0)

    everything = collect_stats(store, now=NOW)
    assert everything["summary"]["total_jobs"] == 4
    assert everything["summary"]["total_flows"] == 1


def test_naive_timestamp_is_treated_as_utc_and_invalid_timestamp_falls_back_to_mtime(tmp_path: Path) -> None:
    store = _store(tmp_path)
    naive = datetime.fromtimestamp(NOW - DAY, tz=timezone.utc).replace(tzinfo=None).isoformat()
    _write_job(store, "job-naive", {"job_id": "job-naive", "state": "done", "rounds": [], "updated_at": naive})
    _write_job(store, "job-bogus", {"job_id": "job-bogus", "state": "done", "rounds": [], "updated_at": "not-a-date", "created_at": "also-bad"}, age_days=5)
    stats = collect_stats(store, days=2, now=NOW)
    assert stats["summary"]["total_jobs"] == 1


def test_backend_filter_excludes_cross_backend_rounds_from_spend_and_duration(tmp_path: Path) -> None:
    stats = collect_stats(_seed(tmp_path), backend="alpha", now=NOW)
    summary = stats["summary"]
    assert stats["filters"]["backend"] == "alpha"
    assert summary["total_jobs"] == 2
    assert summary["total_rounds"] == 3
    assert summary["total_duration_ms"] == 8000
    assert (summary["total_credits"], summary["total_cost_usd"]) == (37.0, 0.8)
    assert summary["reworked_jobs"] == 1
    assert (summary["total_flows"], summary["flows_total_steps"]) == (1, 2)
    assert [item["backend"] for item in stats["by_backend"]] == ["alpha"]
    assert _backend(stats, "alpha")["total_duration_ms"] == 8000

    beta = collect_stats(_seed(tmp_path), backend="beta", now=NOW)
    assert beta["summary"]["total_jobs"] == 1  # excludes the independent review
    assert beta["summary"]["total_rounds"] == 1
    assert beta["summary"]["total_duration_ms"] == 2000
    assert beta["summary"]["total_credits"] == 2.0
    assert [item["backend"] for item in beta["by_backend"]] == ["beta"]
    assert _backend(beta, "beta")["jobs"] == 1
    assert beta["summary"]["total_flows"] == 1

    none = collect_stats(_seed(tmp_path), backend="  alpha  ", now=NOW)
    assert none["filters"]["backend"] == "alpha"
    assert none["summary"] == summary


# ---- Violations ----


def test_violation_buckets_top10_ordering_and_samples(tmp_path: Path) -> None:
    store = _store(tmp_path)
    violations: list[str] = ["Modified forbidden path: z.py"]
    for index in range(12):
        violations.extend([f"custom issue {index:02d}"] * (1 + index % 3))
    violations += [
        "Protected audit log changed during run: logs/a.txt (before=1, after=2)",
        "Protected   audit log changed during run: logs/b.txt (before=3, after=4)",
        "Git index assume-unchanged/skip-worktree flags changed during run: a, b",
        "  Read-only role 'readonly'\n modified workspace files: q.py  ",
        "Read-only role 'reviewer' asked a question",
        "   ",
        42,
        "padded   violation\twith spaces",
    ]
    gate = {"passed": False, "violations": violations}
    _write_job(store, "job-violations", {"job_id": "job-violations", "state": "gate_failed", "rounds": [_round("worker", "alpha", gate=gate)]})
    stats = collect_stats(store, now=NOW)
    top = stats["top_gate_violations"]
    assert [item["violation"] for item in top] == [
        "custom issue 02",
        "custom issue 05",
        "custom issue 08",
        "custom issue 11",
        "Protected audit log changed during run",
        "custom issue 01",
        "custom issue 04",
        "custom issue 07",
        "custom issue 10",
        "Git index assume-unchanged/skip-worktree flags changed during run",
    ]
    assert [item["count"] for item in top] == [3, 3, 3, 3, 2, 2, 2, 2, 2, 1]
    by_name = {item["violation"]: item for item in top}
    assert by_name["Protected audit log changed during run"] == {
        "violation": "Protected audit log changed during run",
        "count": 2,
        "sample": "Protected audit log changed during run: logs/a.txt (before=1, after=2)",
    }
    assert by_name["Git index assume-unchanged/skip-worktree flags changed during run"]["sample"].startswith("Git index")
    assert by_name["custom issue 02"]["sample"] == "custom issue 02"
    all_buckets = collect_stats(store, days=0.001, now=NOW + 30 * DAY)["top_gate_violations"]
    assert all_buckets == []
    long_sample = "!" * 500
    long_store = _store(tmp_path / "long")
    _write_job(long_store, "job-long", {"job_id": "job-long", "state": "gate_failed", "rounds": [_round("worker", "alpha", gate={"passed": False, "violations": [long_sample]})]})
    capped = collect_stats(long_store, now=NOW)["top_gate_violations"]
    assert capped == [{"violation": long_sample, "count": 1, "sample": long_sample[:200]}]
    empty_only = _store(tmp_path / "blank")
    _write_job(empty_only, "job-blank", {"job_id": "job-blank", "state": "gate_failed", "rounds": [_round("worker", "alpha", gate={"passed": False, "violations": ["  ", 7, None]})]})
    assert collect_stats(empty_only, now=NOW)["top_gate_violations"] == []


# ---- Skips ----


def test_corrupt_and_malformed_records_are_skipped(tmp_path: Path) -> None:
    store = _seed(tmp_path)
    bad_json = store.jobs_dir / "job-corrupt"
    bad_json.mkdir()
    (bad_json / "job.json").write_text("{not json", encoding="utf-8")
    non_dict = store.jobs_dir / "job-list"
    non_dict.mkdir()
    (non_dict / "job.json").write_text("[1, 2]", encoding="utf-8")
    (store.jobs_dir / "job-empty").mkdir()
    (store.jobs_dir / "stray.txt").write_text("ignore me", encoding="utf-8")
    bad_flow = store.root / "flows" / "flow-corrupt"
    bad_flow.mkdir()
    (bad_flow / "flow.json").write_text('"text"', encoding="utf-8")

    stats = collect_stats(store, now=NOW)
    assert stats["summary"]["skipped_jobs"] == 3
    assert stats["summary"]["skipped_flows"] == 1
    assert stats["summary"]["total_jobs"] == 3
    assert stats["summary"]["total_flows"] == 2


def _symlink_or_skip(target: Path, link: Path, *, directory: bool) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable without elevated privileges")


def test_symlinked_entries_and_linked_root_dirs_are_skipped(tmp_path: Path) -> None:
    store = _seed(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "job.json").write_text(json.dumps({"job_id": "x", "state": "done", "rounds": []}), encoding="utf-8")
    _symlink_or_skip(outside, store.jobs_dir / "job-link", directory=True)
    (store.jobs_dir / "job-single" / "job.json").unlink()
    _symlink_or_skip(outside / "job.json", store.jobs_dir / "job-single" / "job.json", directory=False)
    _symlink_or_skip(outside, store.root / "flows" / "flow-link", directory=True)

    stats = collect_stats(store, now=NOW)
    assert stats["summary"]["skipped_jobs"] == 2
    assert stats["summary"]["skipped_flows"] == 1
    assert stats["summary"]["total_jobs"] == 2
    assert stats["summary"]["total_flows"] == 2

    linked_state = tmp_path / "linked-state"
    linked_state.mkdir()
    _symlink_or_skip(store.jobs_dir, linked_state / "jobs", directory=True)
    _symlink_or_skip(store.root / "flows", linked_state / "flows", directory=True)
    root_stats = collect_stats(JobStore(linked_state), now=NOW)
    assert root_stats["summary"]["total_jobs"] == 0
    assert root_stats["summary"]["skipped_jobs"] == 1
    assert root_stats["summary"]["skipped_flows"] == 1


def test_dangling_linked_scan_roots_are_counted_as_skipped(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "dangling-state")
    shutil.rmtree(store.jobs_dir)
    _symlink_or_skip(tmp_path / "missing-jobs", store.jobs_dir, directory=True)
    _symlink_or_skip(tmp_path / "missing-flows", store.root / "flows", directory=True)
    stats = collect_stats(store, now=NOW)
    assert (stats["summary"]["skipped_jobs"], stats["summary"]["skipped_flows"]) == (1, 1)
    assert (stats["summary"]["total_jobs"], stats["summary"]["total_flows"]) == (0, 0)


def test_empty_trace_flow_counts_as_all_gates_passed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_flow(store, "flow-empty", {"flow_id": "flow-empty", "completed_stages": {}, "trace": []})
    _write_flow(store, "flow-no-trace", {"flow_id": "flow-no-trace", "completed_stages": {}})
    _write_flow(store, "flow-failed", {"flow_id": "flow-failed", "completed_stages": {}, "trace": [{"gate_passed": False}]})
    summary = collect_stats(store, now=NOW)["summary"]
    assert (summary["total_flows"], summary["flows_all_gates_passed"], summary["flows_total_steps"]) == (3, 2, 1)


def test_malformed_flow_trace_entries_count_as_steps_and_fail_gate(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_flow(
        store,
        "flow-malformed",
        {
            "flow_id": "flow-malformed",
            "completed_stages": {},
            "trace": [{"backend": "alpha", "gate_passed": True}, "corrupt"],
        },
    )
    summary = collect_stats(store, backend="alpha", now=NOW)["summary"]
    assert (summary["total_flows"], summary["flows_all_gates_passed"], summary["flows_total_steps"]) == (1, 0, 2)


# ---- Rendering ----


def test_markdown_report_is_paste_ready_without_local_paths(tmp_path: Path) -> None:
    markdown = render_stats_markdown(collect_stats(_seed(tmp_path), now=NOW))
    assert str(tmp_path) not in markdown
    for heading in ("## relaypass stats", "### Overview", "### Jobs by State", "### Per-Backend", "### Top Gate Violations"):
        assert heading in markdown
    assert "- Window: all time" in markdown
    assert "- Backend filter: all backends" in markdown
    assert "| Jobs | 3 (skipped 0) |" in markdown
    assert "| Gate pass rate (jobs) | 66.67% (2/3) |" in markdown
    assert "| Gate pass rate (rounds) | 80.00% (4/5) |" in markdown
    assert "| Rework rate | 33.33% (1/3) |" in markdown
    assert "| Avg / median / p95 duration (ms) | 3500.00 / 4000.00 / 4450.00 |" in markdown
    assert "| Total credits | 44.0000 |" in markdown
    assert "| Total cost (USD) | 0.870000 |" in markdown
    assert "| Flows with all gates passed | 1/2 |" in markdown
    assert (
        "| alpha | 2 | 3 | 66.67% (2/3) | 2666.67 | 3000.00 | 8000 | 37.0000 | 0.800000 | model-a |" in markdown
    )
    assert "| done | 2 |" in markdown and "| gate_failed | 1 |" in markdown
    assert (
        "| Modified path outside --allow whitelist | 2 | Modified path outside --allow whitelist: a.py |" in markdown
    )
    assert markdown.endswith("\n")
    assert "\n\n\n" not in markdown


def test_markdown_escapes_pipes_and_hides_state_dir_in_dynamic_cells(tmp_path: Path) -> None:
    store = _store(tmp_path)
    secret = (store.root / "leaked").as_posix()
    job = {
        "job_id": "job-pipe",
        "state": "done",
        "backend": "a|b",
        "rounds": [_round("worker", "a|b", model="m|1", gate={"passed": False, "violations": [f"custom {secret} | note\nnext"]})],
    }
    _write_job(store, "job-pipe", job)
    markdown = render_stats_markdown(collect_stats(store, now=NOW))
    assert "| a\\|b | 1 | 1 | 0.00% (0/1) | 1000.00 | 1000.00 | 1000 | - | - | m\\|1 |" in markdown
    assert secret not in markdown
    assert str(store.root) not in markdown
    assert "custom <state_dir>/leaked \\| note next" in markdown


def test_markdown_empty_and_filtered_rendering(tmp_path: Path) -> None:
    empty = render_stats_markdown(collect_stats(_store(tmp_path), now=NOW))
    assert "_No jobs recorded._" in empty
    assert "_No backend activity recorded._" in empty
    assert "_No gate violations recorded._" in empty
    assert "| Gate pass rate (jobs) | - |" in empty
    filtered = render_stats_markdown({"filters": {"days": 7.0, "backend": "alpha"}, "summary": {}, "by_backend": [], "top_gate_violations": []})
    assert "- Window: 7.0 day(s)" in filtered
    assert "- Backend filter: alpha" in filtered


def test_csv_header_parsing_and_formula_escaping(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_job(store, "job-formula", {"job_id": "job-formula", "state": "done", "backend": "=SUM(A1)", "rounds": [_round("worker", "=SUM(A1)", model="+m", credits=1), _round("worker", "=SUM(A1)", model="@n")]})
    _write_job(store, "job-minus", {"job_id": "job-minus", "state": "done", "backend": "-2+3", "rounds": [_round("worker", "-2+3", model=None)]})
    text = render_stats_csv(collect_stats(store, now=NOW))
    assert tuple(CSV_HEADER.split(",")) == CSV_COLUMNS
    assert text.splitlines()[0] == CSV_HEADER
    assert "\r" not in text
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [row["backend"] for row in rows] == ["'-2+3", "'=SUM(A1)"]
    assert rows[0]["models"] == ""
    assert rows[1]["models"] == "'+m; @n"  # the joined cell starts with "+", so the whole cell is prefixed
    assert rows[1]["total_credits"] == "1.0"
    assert rows[0]["total_credits"] == ""
    assert rows[1]["gate_pass_rate"] == "1.0"
    leading = render_stats_csv({"by_backend": [{"backend": "b", "models": ["\t=cmd"]}]})
    assert leading.splitlines()[1].endswith("'\t=cmd")


# ---- format_stats_output ----


@pytest.mark.parametrize("fmt", ["json", "markdown", "md", "csv"])
def test_format_stats_output_returns_content_when_no_path(tmp_path: Path, fmt: str) -> None:
    stats = collect_stats(_seed(tmp_path), now=NOW)
    result = format_stats_output(stats, fmt=fmt)
    assert result["output_path"] is None
    assert result["bytes"] == len(result["content"].encode("utf-8"))
    assert result["format"] == ("markdown" if fmt == "md" else fmt)
    assert FORMATS == ("json", "markdown", "csv")


@pytest.mark.parametrize("fmt", FORMATS)
def test_format_stats_output_writes_utf8_file_with_lf_newlines(tmp_path: Path, fmt: str) -> None:
    stats = collect_stats(_seed(tmp_path), now=NOW)
    target = tmp_path / "nested" / "dir" / f"stats.{fmt}"
    result = format_stats_output(stats, fmt=fmt, output_path=target)
    assert result["content"] is None
    assert result["output_path"] == str(target.resolve())
    raw = target.read_bytes()
    assert b"\r\n" not in raw
    assert result["bytes"] == len(raw)
    text = raw.decode("utf-8")
    if fmt == "json":
        assert json.loads(text)["summary"]["total_jobs"] == 3
    elif fmt == "csv":
        assert text.splitlines()[0] == CSV_HEADER
    else:
        assert "### Per-Backend" in text


def test_format_stats_output_rejects_linked_output_paths(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable without elevated privileges")
    stats = collect_stats(_seed(tmp_path), now=NOW)
    with pytest.raises(RelayError) as excinfo:
        format_stats_output(stats, output_path=link / "stats.json")
    assert excinfo.value.code == "unsafe_path"
    with pytest.raises(RelayError) as excinfo:
        format_stats_output(stats, output_path=link)
    assert excinfo.value.code == "unsafe_path"
    assert not (real / "stats.json").exists()


# ---- Invalid arguments ----


@pytest.mark.parametrize("days", [0, -1, -0.5, True, False, float("nan"), float("inf"), "7", object()])
def test_invalid_days_fails_closed(tmp_path: Path, days: Any) -> None:
    with pytest.raises(RelayError) as excinfo:
        collect_stats(_store(tmp_path), days=days)
    assert excinfo.value.code == "invalid_args"


@pytest.mark.parametrize("backend", ["", "   ", "\t\n", 5, b"alpha"])
def test_invalid_backend_fails_closed(tmp_path: Path, backend: Any) -> None:
    with pytest.raises(RelayError) as excinfo:
        collect_stats(_store(tmp_path), backend=backend)
    assert excinfo.value.code == "invalid_args"


@pytest.mark.parametrize("fmt", ["html", "", "json5", "yaml", None])
def test_unsupported_format_is_rejected(fmt: Any) -> None:
    with pytest.raises(RelayError) as excinfo:
        format_stats_output({"summary": {}}, fmt=fmt)
    assert excinfo.value.code == "invalid_args"


def test_valid_days_accept_int_float_and_filters_shape(tmp_path: Path) -> None:
    stats = collect_stats(_store(tmp_path), days=7, backend="alpha", now=NOW)
    assert stats["filters"] == {"days": 7.0, "backend": "alpha"}
    assert stats["generated_at"].endswith("+00:00")


# ---- Rework kinds ----


@pytest.mark.parametrize("kinds, reworked", [(("start", "reply"), 1), (("start", "review", "review_clarify"), 0)])
def test_rework_counts_executor_rounds_only(tmp_path: Path, kinds: tuple[str, ...], reworked: int) -> None:
    store = _store(tmp_path)
    rounds = [_round(kind, "alpha") for kind in kinds]
    _write_job(store, "executor", {"state": "completed", "backend": "alpha", "rounds": rounds})
    summary = collect_stats(store, now=NOW)["summary"]
    assert (summary["reworked_jobs"], summary["rework_rate"]) == (reworked, float(reworked))
    assert summary["first_pass_rate"] == (0.0 if reworked else 1.0)


def test_non_executor_timeout_round_without_gate_does_not_inflate_metrics(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _write_job(store, "timeout", {"state": "done", "rounds": [_round("timeout", "alpha", gate={})]})
    summary = collect_stats(store, now=NOW)["summary"]
    assert (summary["reworked_jobs"], summary["rework_rate"]) == (0, 0.0)
    assert (summary["gate_checked_jobs"], summary["gate_passed_jobs"], summary["gate_pass_rate"]) == (0, 0, None)
    assert (summary["gate_checked_rounds"], summary["gate_passed_rounds"], summary["round_gate_pass_rate"]) == (0, 0, None)
    assert summary["first_pass_rate"] is None


def test_filter_by_worker_preserves_independent_review_evidence(tmp_path: Path) -> None:
    store = _store(tmp_path)
    review = _round("reviewer", "codex", parsed={"status": "FAIL"})
    worker = _round("worker", "alpha")
    _write_job(store, "owned", {"backend": "alpha", "state": "accepted", "rounds": [worker, review]})
    _write_job(store, "fallback", {"state": "completed", "rounds": [review, worker]})
    full = collect_stats(store)
    for backend, jobs in (("codex", 0), ("alpha", 2)):
        result = collect_stats(store, backend=backend)["summary"]
        assert result["total_jobs"] == _backend(full, backend)["jobs"] == jobs
        assert result["first_pass_rate"] == (0.0 if jobs else None)


def test_first_pass_counts_only_measured_results(tmp_path: Path) -> None:
    store = _store(tmp_path)
    worker = _round("worker", "alpha", duration_ms=None)
    _write_job(store, "empty", {"state": "gate_failed", "rounds": []})
    _write_job(store, "busy", {"state": "running", "rounds": [worker]})
    _write_job(store, "unclear", {"state": "awaiting_review", "rounds": [worker]})
    assert collect_stats(store)["summary"]["first_pass_rate"] is None
    _write_job(store, "good", {"state": "ready_for_final_review", "rounds": [worker]})
    _write_job(store, "review", {"state": "accepted", "rounds": [{"kind": "review", "verdict": "PASS"}]})
    _write_job(store, "bad", {"state": "completed", "rounds": [worker], "last_verify": {"passed": False}})
    _write_job(store, "gate", {"state": "gate_failed", "rounds": [{"gate": {"passed": False}}]})
    summary = collect_stats(store)["summary"]
    assert (summary["first_pass_jobs"], summary["first_pass_eligible"], summary["first_pass_rate"]) == (2, 4, 0.5)
    assert summary["total_duration_ms"] is None
