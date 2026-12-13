"""Tests for persistable phase events, the phase-aware/single-job watch dashboard, and SARIF reports."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.report import FORMATS, generate_job_report
from relaypass.report_sarif import RULES, SARIF_SCHEMA, render_sarif_report
from relaypass.runner_common import attach_events_log
from relaypass.store import JobStore
from relaypass.watch import collect_job_watch_snapshot, collect_watch_snapshot, render_job_watch, render_watch_table, watch_loop

T0 = "2026-12-13T10:00:00+00:00"
CWD = "C:\\repo" if os.name == "nt" else "/repo"


class _FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _tty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _write_job(store: JobStore, job_id: str, **fields: Any) -> None:
    store.job_dir(job_id).mkdir(parents=True, exist_ok=True)
    job = {
        "job_id": job_id, "state": "completed", "backend": "codex", "model": "m", "role": "worker",
        "created_at": T0, "updated_at": T0, "rounds": [], "touched_files": [], **fields,
    }
    store.job_file(job_id).write_text(json.dumps(job), encoding="utf-8")


def _write_events(directory: Path, *lines: str) -> Path:
    path = directory / "events.jsonl"
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _event(name: str, ts: str, **fields: Any) -> str:
    return json.dumps({"ts": ts, "event": name, "job_id": "job-live", **fields})


# --- attach_events_log -------------------------------------------------------------------------


def test_attach_events_log_appends_ndjson_and_forwards_downstream(tmp_path: Path) -> None:
    events_path = tmp_path / "state" / "jobs" / "job-1" / "events.jsonl"
    forwarded: list[dict[str, Any]] = []
    record = attach_events_log(events_path, forwarded.append)

    record({"ts": T0, "event": "worker_started", "round_index": 1})
    record({"ts": T0, "event": "completed", "note": "dóné"})

    assert [event["event"] for event in forwarded] == ["worker_started", "completed"]
    assert events_path.read_text(encoding="utf-8") == (
        '{"ts":"2026-12-13T10:00:00+00:00","event":"worker_started","round_index":1}\n'
        '{"ts":"2026-12-13T10:00:00+00:00","event":"completed","note":"dóné"}\n'
    )


def test_attach_events_log_without_downstream_callback(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    attach_events_log(events_path)({"event": "gate_checked"})
    attach_events_log(events_path, None)({"event": "completed"})

    assert [json.loads(line)["event"] for line in events_path.read_text(encoding="utf-8").splitlines()] == [
        "gate_checked", "completed"
    ]


def test_attach_events_log_refuses_symlink_without_raising(tmp_path: Path) -> None:
    target = tmp_path / "outside.jsonl"
    target.write_text("UNTOUCHED\n", encoding="utf-8")
    events_path = tmp_path / "events.jsonl"
    _symlink(events_path, target)
    forwarded: list[dict[str, Any]] = []

    attach_events_log(events_path, forwarded.append)({"event": "worker_started"})

    assert target.read_text(encoding="utf-8") == "UNTOUCHED\n"
    assert [event["event"] for event in forwarded] == ["worker_started"]


def test_attach_events_log_swallows_disk_write_errors(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")

    attach_events_log(blocker / "events.jsonl")({"event": "worker_started"})

    assert [item.name for item in tmp_path.iterdir()] == ["blocker"]


# --- multi-job dashboard enrichment ------------------------------------------------------------


def _populate_phase_jobs(store: JobStore) -> None:
    _write_job(
        store, "job-live", state="running", updated_at="2026-12-13T10:00:02+00:00",
        rounds=[{"round_index": 1, "duration_ms": 1500}, {"round_index": 2, "duration_ms": 500}],
        credits_summary={"total_credits": 12.5, "total_cost_usd": 0.75},
    )
    _write_events(
        store.job_dir("job-live"),
        _event("worker_started", "2026-12-13T10:00:00+00:00", round_index=1),
        "",
        "{not-json",
        "[1, 2]",
        json.dumps({"event": "gate_checked", "ts": "2026-12-13T10:00:01+00:00", "passed": True}),
    )
    _write_job(store, "job-quiet", updated_at="2026-12-13T10:00:01+00:00", rounds=[{"duration_ms": 20}, "junk"])


def test_collect_watch_snapshot_enriches_jobs_with_phase_telemetry(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate_phase_jobs(store)

    jobs = {job["job_id"]: job for job in collect_watch_snapshot(store)["jobs"]}

    assert jobs["job-live"] == {
        "job_id": "job-live", "state": "running", "backend": "codex", "model": "m", "role": "worker",
        "updated_at": "2026-12-13T10:00:02+00:00", "rounds_count": 2, "touched_files_count": 0,
        "phase": "gate_checked", "phase_ts": "2026-12-13T10:00:01+00:00",
        "duration_ms": 2000, "credits": 12.5, "cost_usd": 0.75,
    }
    assert jobs["job-quiet"]["phase"] is None
    assert jobs["job-quiet"]["phase_ts"] is None
    assert jobs["job-quiet"]["duration_ms"] == 20
    assert jobs["job-quiet"]["credits"] is None
    assert jobs["job-quiet"]["cost_usd"] is None


def test_collect_watch_snapshot_ignores_symlinked_events_log(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _write_job(store, "job-live")
    _symlink(store.job_dir("job-live") / "events.jsonl", _write_events(tmp_path, _event("review_completed", T0)))

    (job,) = collect_watch_snapshot(store)["jobs"]

    assert job["phase"] is None and job["phase_ts"] is None


def test_render_watch_table_shows_phase_column(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _populate_phase_jobs(store)

    table = render_watch_table(collect_watch_snapshot(store))
    lines = table.splitlines()
    header = lines[lines.index("RECENT JOBS") + 1]
    assert "PHASE" in header
    column = header.index("PHASE")
    assert "gate_checked" in next(line for line in lines if line.startswith("job-live") and "running" in line)
    quiet = next(line for line in lines if line.startswith("job-quiet") and "completed" in line)
    assert quiet[column:].startswith("-") and quiet[column + 1] == " "

    colored = render_watch_table(collect_watch_snapshot(store), color=True)
    assert "\x1b[36mrunning" in colored and "gate_checked" in colored


def test_render_watch_table_phase_defaults_to_dash_for_legacy_snapshots() -> None:
    out = render_watch_table({"jobs": [{"job_id": "job-1", "state": "completed"}]})

    assert "PHASE" in out
    row = next(line for line in out.splitlines() if line.startswith("job-1"))
    assert row.split()[-1] == "-"


# --- single-job live watch ----------------------------------------------------------------------


def _snapshot_job(store: JobStore) -> None:
    _write_job(
        store, "job-live", state="running", effort="high", updated_at="2026-12-13T10:00:05+00:00",
        rounds=[{"round_index": 1, "duration_ms": 1500}, {"round_index": 2, "duration_ms": 500}],
        touched_files=["a.py", "b.py", "c.py"],
        credits_summary={"total_credits": 12.5, "total_cost_usd": 0.75},
    )
    _write_events(store.job_dir("job-live"),
        _event("worker_started", "2026-12-13T10:00:00+00:00", round_index=1, role="worker"),
        "corrupt",
        _event("gate_checked", "2026-12-13T10:00:01+00:00", passed=True, touched_count=3),
        _event("verify_started", "2026-12-13T10:00:02+00:00", commands_count=1),
    )


def test_collect_job_watch_snapshot_returns_structured_view(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _snapshot_job(store)
    store.acquire_slot("job-live", cwd=store.root, role="worker", allow_globs=[])

    snapshot = collect_job_watch_snapshot(store, "job-live")

    assert set(snapshot) == {
        "timestamp", "state_dir", "job_id", "state", "phase", "backend", "model", "effort", "role",
        "active_slot", "rounds_count", "touched_files_count", "duration_ms", "credits", "cost_usd",
        "updated_at", "events",
    }
    assert snapshot["state_dir"] == str(store.root) and snapshot["timestamp"]
    assert snapshot["state"] == "running" and snapshot["phase"] == "verify_started"
    assert (snapshot["backend"], snapshot["model"], snapshot["effort"], snapshot["role"]) == ("codex", "m", "high", "worker")
    assert snapshot["active_slot"]["pid"] == os.getpid()
    assert snapshot["rounds_count"] == 2 and snapshot["touched_files_count"] == 3
    assert snapshot["duration_ms"] == 2000
    assert snapshot["credits"] == 12.5 and snapshot["cost_usd"] == 0.75
    assert snapshot["updated_at"] == "2026-12-13T10:00:05+00:00"
    assert [event["event"] for event in snapshot["events"]] == ["worker_started", "gate_checked", "verify_started"]

    store.release_slot("job-live")
    assert collect_job_watch_snapshot(store, "job-live")["active_slot"] is None
    assert [e["event"] for e in collect_job_watch_snapshot(store, "job-live", event_limit=2)["events"]] == [
        "gate_checked", "verify_started"
    ]


def test_collect_job_watch_snapshot_without_events(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _write_job(store, "job-quiet", credits_summary={"total_credits": 3})

    snapshot = collect_job_watch_snapshot(store, "job-quiet")

    assert snapshot["phase"] is None and snapshot["events"] == []
    assert snapshot["duration_ms"] == 0 and snapshot["credits"] == 3.0 and snapshot["cost_usd"] is None


def test_collect_job_watch_snapshot_rejects_missing_job_and_bad_args(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")

    with pytest.raises(RelayError) as missing:
        collect_job_watch_snapshot(store, "job-absent")
    with pytest.raises(RelayError) as invalid:
        collect_job_watch_snapshot(store, "job-absent", event_limit=0)
    with pytest.raises(RelayError) as bad_id:
        collect_job_watch_snapshot(store, "../escape")

    assert missing.value.code == "job_not_found"
    assert invalid.value.code == "invalid_args"
    assert bad_id.value.code == "invalid_job_id"


def test_render_job_watch_shows_metrics_and_event_timeline(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _snapshot_job(store)
    store.acquire_slot("job-live", cwd=store.root, role="worker", allow_globs=[])

    out = render_job_watch(collect_job_watch_snapshot(store, "job-live"))
    slot = store.get_active_slot("job-live")

    assert "\x1b[" not in out
    lines = out.splitlines()
    assert lines[0].startswith("relaypass watch --job job-live  |  ")
    assert "  state: running  |  phase: verify_started  |  updated: 2026-12-13T10:00:05+00:00" in lines
    assert "  backend/model: codex / m  |  effort: high  |  role: worker" in lines
    assert f"  active slot: pid {slot['pid']} (role worker, started {slot['started_at']})" in lines
    assert "  rounds: 2  |  files: 3  |  duration: 2000 ms  |  credits: 12.5  |  cost_usd: 0.75" in lines
    timeline = lines[lines.index("PHASE EVENTS"):]
    assert timeline[1].startswith("TS") and "EVENT" in timeline[1] and timeline[1].rstrip().endswith("DETAILS")
    assert [line.split()[1] for line in timeline[2:]] == ["worker_started", "gate_checked", "verify_started"]
    assert "2026-12-13T10:00:00+00:00" in timeline[2] and "round_index=1 role=worker" in timeline[2]
    assert "passed=true touched_count=3" in timeline[3]


def test_render_job_watch_without_slot_or_events_and_with_color() -> None:
    snapshot = {
        "job_id": "job-1", "timestamp": T0, "state": "error", "phase": None, "backend": None, "model": None,
        "effort": None, "role": None, "active_slot": None, "rounds_count": 0, "touched_files_count": 0,
        "duration_ms": 0, "credits": None, "cost_usd": None, "updated_at": None, "events": [],
    }

    plain = render_job_watch(snapshot)
    colored = render_job_watch(snapshot, color=True)

    assert "  state: error  |  phase: -  |  updated: -" in plain
    assert "  backend/model: - / -  |  effort: -  |  role: -" in plain
    assert "  active slot: none" in plain
    assert "  rounds: 0  |  files: 0  |  duration: 0 ms  |  credits: -  |  cost_usd: -" in plain
    assert "(no phase events recorded)" in plain
    assert "\x1b[31merror\x1b[0m" in colored and colored.count("\x1b[") == 2


def test_render_job_watch_truncates_long_event_details() -> None:
    out = render_job_watch({"job_id": "job-1", "events": [{"ts": T0, "event": "fix_round_started", "reason": "x" * 300}]})

    details = out.splitlines()[-1].split("fix_round_started", 1)[1].strip()
    assert details.startswith("reason=") and len(details) == 120 and details.endswith("…")


def test_watch_loop_job_id_renders_table_and_json_frames(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _snapshot_job(store)
    table = io.StringIO()

    assert watch_loop(store, stream=table, once=True, job_id="job-live") == 0

    assert table.getvalue().count("relaypass watch --job job-live") == 1
    assert "RECENT JOBS" not in table.getvalue()
    assert "PHASE EVENTS" in table.getvalue()

    payload = io.StringIO()
    assert watch_loop(store, stream=payload, once=True, fmt="json", job_id="job-live", event_limit=1) == 0

    (frame,) = payload.getvalue().splitlines()
    snapshot = json.loads(frame)
    assert snapshot["job_id"] == "job-live" and snapshot["phase"] == "verify_started"
    assert [event["event"] for event in snapshot["events"]] == ["verify_started"]

    colored = _FakeTty()
    assert watch_loop(store, stream=colored, max_ticks=2, job_id="job-live", interval=0.01) == 0

    rendered = colored.getvalue()
    assert rendered.count("\x1b[2J\x1b[H") == 2 and rendered.count("relaypass watch --job job-live") == 2
    assert "\x1b[36mrunning" in rendered


def test_watch_loop_job_id_propagates_errors(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")

    with pytest.raises(RelayError) as missing:
        watch_loop(store, stream=io.StringIO(), once=True, job_id="job-absent")
    with pytest.raises(RelayError) as invalid:
        watch_loop(store, stream=io.StringIO(), once=True, job_id=None, event_limit=0)

    assert missing.value.code == "job_not_found"
    assert invalid.value.code == "invalid_args"


# --- SARIF 2.1.0 audit report -------------------------------------------------------------------

_FINDINGS = "\n".join(
    (
        f"- **P1 Null deref**: {CWD}\\src\\foo.py:42 must be guarded",
        "- P2: /repo/lib/bar.py missing docstring at lib/bar.py:7",
        "- P3: tidy src/baz.py",
        "- MEDIUM: consider caching",
        "not a finding",
    )
)
GATE_VIOLATIONS = [
    "Modified path outside --allow whitelist: src/outside.py",
    "Modified forbidden path: docs/plan.md",
    "Protected audit log changed during run: logs/audit.md (before=1, after=2)",
    "Potential secret detected (api_key): src/secrets.py:12",
    "Read-only role 'reviewer' modified workspace files: a.py",
]


def _sarif_job(store: JobStore, *, state: str = "gate_failed", error_code: str | None = "unexpected_error") -> str:
    job_dir = store.job_dir("job-sarif")
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "review-2.md").write_text(_FINDINGS, encoding="utf-8")
    (job_dir / "review-3.md").write_text("", encoding="utf-8")
    review = {"kind": "review", "backend": "claude", "model": "review-model", "gate": {"passed": True, "violations": []}}
    store.create_job(
        {
            "job_id": "job-sarif", "created_at": T0, "updated_at": T0, "state": state, "cwd": CWD,
            "role": "worker", "backend": "codex", "model": "test-model", "effort": "high",
            "allow_globs": ["src/**"], "deny_globs": [], "verify_cmds": [], "brief": "SARIF audit.",
            "touched_files": ["src/foo.py"], "patch_path": None,
            "rounds": [
                {
                    "round_index": 1, "kind": "worker", "backend": "codex", "model": "test-model", "duration_ms": 1000,
                    "credits": 5.0, "cost_usd": 0.25, "parsed": {"status": "DONE"},
                    "gate": {"passed": False, "violations": GATE_VIOLATIONS},
                },
                {
                    **review, "round_index": 2, "duration_ms": 500,
                    "parsed": {"status": "CHANGES_REQUESTED", "summary": "Several issues."},
                    "response_path": str(job_dir / "review-2.md"),
                },
                {
                    **review, "round_index": 3, "duration_ms": 100,
                    "parsed": {"status": "FAIL", "summary": "Still broken."},
                    "response_path": str(job_dir / "review-3.md"),
                },
                {**review, "round_index": 4, "duration_ms": 100, "parsed": {"status": "PASS", "summary": "Fine."}},
            ],
            "last_verify": {
                "passed": False,
                "results": [
                    {"command": "python -m pytest -q", "passed": False, "exit_code": 1, "timed_out": False,
                     "duration_ms": 900, "stdout_tail": "1 failed", "stderr_tail": "E AssertionError"},
                    {"command": "ruff check .", "passed": True, "exit_code": 0, "timed_out": False, "duration_ms": 5},
                    {"command": "slow-suite", "passed": False, "exit_code": None, "timed_out": True, "duration_ms": 60000},
                ],
            },
            "last_review": None,
            "last_error": None if error_code is None else {"code": error_code, "message": "boom <b>", "details": {}},
        }
    )
    return "job-sarif"


def _sarif(store: JobStore, job_id: str, **kwargs: Any) -> dict[str, Any]:
    return json.loads(generate_job_report(store, job_id, fmt="sarif", **kwargs)["content"])


def _run(document: dict[str, Any]) -> dict[str, Any]:
    return document["runs"][0]


def test_sarif_clean_job_has_no_results_and_succeeds(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    _write_job(store, "job-clean", state="completed", rounds=[{"round_index": 1, "duration_ms": 30}])

    document = _sarif(store, "job-clean")

    assert document["$schema"] == SARIF_SCHEMA and document["version"] == "2.1.0"
    run = _run(document)
    assert run["results"] == []
    assert run["invocations"][0]["executionSuccessful"] is True
    assert run["invocations"][0]["properties"] == {
        "job_id": "job-clean", "state": "completed", "backend": "codex", "model": "m", "rounds_count": 1,
        "duration_ms": 30, "credits": None, "cost_usd": None,
    }


def test_sarif_tool_driver_declares_deterministic_rule_catalog(tmp_path: Path) -> None:
    from relaypass import __version__

    store = JobStore(tmp_path / "state")
    _write_job(store, "job-clean")

    driver = _run(_sarif(store, "job-clean"))["tool"]["driver"]

    assert driver["name"] == "relaypass" and driver["version"] == __version__
    assert driver["informationUri"] == "https://github.com/YOIMIYA66/relaypass"
    assert [(rule["id"], rule["name"], rule["defaultConfiguration"]["level"]) for rule in driver["rules"]] == [
        ("RLP001", "gate-violation", "error"),
        ("RLP002", "verify-failed", "error"),
        ("RLP003", "review-finding", "warning"),
        ("RLP004", "job-error", "error"),
    ]
    assert all(rule["shortDescription"]["text"] for rule in RULES)
    assert "sarif" in FORMATS


def test_sarif_reports_gate_verify_review_and_error_results(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    job_id = _sarif_job(store)

    document = _sarif(store, job_id)
    run = _run(document)
    results = run["results"]

    assert run["invocations"][0]["executionSuccessful"] is False
    assert run["invocations"][0]["properties"]["credits"] == 5.0
    assert [result["ruleId"] for result in results] == ["RLP001"] * 5 + ["RLP002"] * 2 + ["RLP003"] * 5 + ["RLP004"]

    gates = results[:5]
    assert [gate["level"] for gate in gates] == ["error"] * 5
    assert [gate.get("locations") for gate in gates] == [
        [{"physicalLocation": {"artifactLocation": {"uri": "src/outside.py"}}}],
        [{"physicalLocation": {"artifactLocation": {"uri": "docs/plan.md"}}}],
        [{"physicalLocation": {"artifactLocation": {"uri": "logs/audit.md"}}}],
        [{"physicalLocation": {"artifactLocation": {"uri": "src/secrets.py"}, "region": {"startLine": 12}}}],
        None,
    ]
    assert gates[0]["message"]["text"] == "Round 1 gate violation: Modified path outside --allow whitelist: src/outside.py"

    verify = results[5:7]
    assert all(item["level"] == "error" and "locations" not in item for item in verify)
    assert verify[0]["message"]["text"] == "Verification command exit 1: python -m pytest -q"
    assert verify[0]["properties"] == {
        "command": "python -m pytest -q", "exit_code": 1, "timed_out": False, "duration_ms": 900,
        "stdout": "1 failed", "stderr": "E AssertionError",
    }
    assert verify[1]["message"]["text"] == "Verification command timed out: slow-suite"
    assert verify[1]["properties"]["timed_out"] is True

    reviews = results[7:12]
    assert [review["level"] for review in reviews] == ["error", "warning", "note", "warning", "warning"]
    assert reviews[0]["locations"] == [{"physicalLocation": {"artifactLocation": {"uri": "src/foo.py"}, "region": {"startLine": 42}}}]
    assert "P1 Null deref" in reviews[0]["message"]["text"] and reviews[0]["message"]["text"].startswith("P1")
    assert reviews[1]["locations"] == [{"physicalLocation": {"artifactLocation": {"uri": "lib/bar.py"}, "region": {"startLine": 7}}}]
    assert "P2" in reviews[1]["message"]["text"]
    assert reviews[2].get("locations") is None and "P3" in reviews[2]["message"]["text"]
    assert "MEDIUM" in reviews[3]["message"]["text"]
    assert reviews[4]["message"]["text"] == "Round 3 review verdict FAIL: Still broken."

    assert results[-1]["level"] == "error"
    assert results[-1]["message"]["text"] == "unexpected_error: boom <b>"
    assert results[-1]["properties"] == {"phase": ""}


def test_sarif_normalizes_artifact_uris_to_relative_posix(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    job_id = _sarif_job(store)

    document_text = generate_job_report(store, job_id, fmt="sarif")["content"]
    uris = [
        location["physicalLocation"]["artifactLocation"]["uri"]
        for result in _run(json.loads(document_text))["results"]
        for location in result.get("locations", [])
    ]

    assert "src/foo.py" in uris and "lib/bar.py" in uris
    assert all(not uri.startswith(("/", "\\")) and ":" not in uri and "\\" not in uri for uri in uris)


@pytest.mark.parametrize(
    ("state", "successful"),
    [("completed", True), ("accepted", True), ("awaiting_review", True), ("error", False), ("verify_failed", False)],
)
def test_sarif_execution_success_reflects_job_state(tmp_path: Path, state: str, successful: bool) -> None:
    store = JobStore(tmp_path / "state")
    _write_job(store, "job-state", state=state)

    assert _run(_sarif(store, "job-state"))["invocations"][0]["executionSuccessful"] is successful


def test_sarif_gate_failed_error_is_not_duplicated(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    job_id = _sarif_job(store, state="gate_failed", error_code="gate_failed")

    assert [r["ruleId"] for r in _run(_sarif(store, job_id))["results"]].count("RLP004") == 0
    assert "RLP001" in [r["ruleId"] for r in _run(_sarif(store, job_id))["results"]]


def test_sarif_review_results_depend_on_findings_not_verdict() -> None:
    def review(verdict: str, findings: str) -> dict[str, Any]:
        return {"round_index": 2, "verdict": verdict, "summary": "", "findings": findings}

    data = {
        "state": "completed", "job_id": "job-1", "backend": "b", "model": "m", "duration_ms": 0,
        "credits": None, "cost_usd": None, "cwd": "/repo", "rounds": [], "verify": None, "last_error": None,
        "reviews": [review("PASS", ""), review("PASS", "P1: real finding"), review("approved", "")],
    }

    results = json.loads(render_sarif_report(data))["runs"][0]["results"]

    assert [(r["ruleId"], r["level"], r["message"]["text"]) for r in results] == [
        ("RLP003", "error", "P1: real finding")
    ]


def test_sarif_writes_output_file(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    job_id = _sarif_job(store)
    output = tmp_path / "reports" / "audit.sarif"

    result = generate_job_report(store, job_id, fmt="sarif", output_path=output)

    assert result["format"] == "sarif" and result["content"] is None
    assert result["output_path"] == str(output.resolve())
    written = output.read_bytes()
    assert result["bytes"] == len(written) and written.endswith(b"\n")
    assert json.loads(written.decode("utf-8"))["version"] == "2.1.0"


def test_sarif_truncates_long_stream_excerpts() -> None:
    data = {
        "job_id": "j", "state": "verify_failed", "backend": "b", "model": "m", "cwd": "/repo", "duration_ms": 0,
        "credits": None, "cost_usd": None, "rounds": [], "reviews": [], "last_error": None,
        "verify": {"passed": False, "results": [
            {"cmd": "x", "returncode": 1, "passed": False, "timed_out": False, "duration_ms": 1,
             "stdout": "o" * 5000, "stderr": ""},
        ]},
    }

    (result,) = json.loads(render_sarif_report(data))["runs"][0]["results"]

    assert result["properties"]["stderr"] == ""
    assert len(result["properties"]["stdout"]) < 700
    assert result["properties"]["stdout"].endswith("[truncated at 600 characters]")
