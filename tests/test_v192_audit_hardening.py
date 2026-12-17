"""Regression tests for v1.9.2 audit hardening (P1-1..P1-3 and P2-1..P2-8)."""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from relaypass import mcp_repo_tools
from relaypass.core import RelayError
from relaypass.hub_cli import build_workbench_snapshot
from relaypass.hub_store import HubStore
from relaypass.hub_workbench import render_workbench_html
from relaypass.mcp_async import AsyncJobManager
from relaypass.mcp_http import McpHttpConfig, create_mcp_http_server
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore


def _make_job(store: JobStore, job_id: str, *, state: str = "completed", cwd: Path | None = None) -> dict[str, Any]:
    job_dir = store.root / "jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "backend": "codex",
        "cwd": str(cwd or store.root),
        "created_at": "2026-12-14T10:00:00+00:00",
        "updated_at": "2026-12-14T10:00:00+00:00",
        "rounds": [],
    }
    store.save_job(record)
    return record


def _call_tool(server: RelaypassMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    )
    assert resp is not None
    return resp["result"]


def _wait_terminal(mgr: AsyncJobManager, store: JobStore, task_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        polled = mgr.poll(store, task_id=task_id)
        if polled["status"] in ("completed", "failed", "aborted", "cancelled"):
            return polled
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id} did not terminate within {timeout}s")


def test_p1_1_async_startup_write_failure_releases_live_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "state")
    mgr = AsyncJobManager()
    orig_update = mgr._update_record
    failed_once = {"flag": False}
    executed = {"count": 0}

    def flaky_update(st: JobStore, tid: str, **changes: Any) -> dict[str, Any]:
        if changes.get("status") == "running" and not failed_once["flag"]:
            failed_once["flag"] = True
            raise OSError("transient disk error")
        return orig_update(st, tid, **changes)

    monkeypatch.setattr(mgr, "_update_record", flaky_update)

    def executor(args: dict[str, Any], on_event: Any) -> dict[str, Any]:
        executed["count"] += 1
        return {"state": "completed"}

    res = mgr.dispatch(
        store,
        tool="relaypass_start",
        arguments={"cwd": str(tmp_path), "brief": "hi", "backend": "codex", "job_id": "job-p1-1"},
        execute=executor,
    )
    polled = _wait_terminal(mgr, store, res["task_id"])
    assert polled["status"] == "failed"
    assert executed["count"] == 0
    # Wait briefly for finally block to release the handle
    for _ in range(50):
        if mgr._get_live(res["task_id"]) is None:
            break
        time.sleep(0.01)
    assert mgr._get_live(res["task_id"]) is None

    # Subsequent dispatch on the same job_id must not deadlock with task_already_running
    res2 = mgr.dispatch(
        store,
        tool="relaypass_start",
        arguments={"cwd": str(tmp_path), "brief": "hi", "backend": "codex", "job_id": "job-p1-1"},
        execute=executor,
    )
    polled2 = _wait_terminal(mgr, store, res2["task_id"])
    assert polled2["status"] == "completed"
    assert executed["count"] == 1


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_p1_1_async_persistent_write_failure_still_releases_live_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(tmp_path / "state")
    mgr = AsyncJobManager()

    def always_fail(st: JobStore, tid: str, **changes: Any) -> dict[str, Any]:
        raise OSError("persistent disk failure")

    monkeypatch.setattr(mgr, "_update_record", always_fail)
    res = mgr.dispatch(
        store,
        tool="relaypass_start",
        arguments={"cwd": str(tmp_path), "brief": "hi", "backend": "codex", "job_id": "job-p1-1b"},
        execute=lambda args, on_event: {"state": "completed"},
    )
    for _ in range(100):
        if mgr._get_live(res["task_id"]) is None:
            break
        time.sleep(0.01)
    assert mgr._get_live(res["task_id"]) is None


def test_p1_2_superseded_idempotency_key_raises_conflict(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    mgr = AsyncJobManager()
    calls = {"count": 0}

    def executor(args: dict[str, Any], on_event: Any) -> dict[str, Any]:
        calls["count"] += 1
        return {"state": "completed", "round": calls["count"]}

    args_round1 = {"cwd": str(tmp_path), "brief": "round1", "backend": "codex", "job_id": "job-multi"}
    r1 = mgr.dispatch(store, tool="relaypass_start", arguments=args_round1, execute=executor, idempotency_key="key-r1")
    _wait_terminal(mgr, store, r1["task_id"])

    args_round2 = {"job_id": "job-multi", "message": "follow up"}
    r2 = mgr.dispatch(store, tool="relaypass_reply", arguments=args_round2, execute=executor, idempotency_key="key-r2")
    _wait_terminal(mgr, store, r2["task_id"])

    # Replaying superseded key-r1 must fail closed instead of returning round 2's receipt
    with pytest.raises(RelayError) as exc_info:
        mgr.dispatch(store, tool="relaypass_start", arguments=args_round1, execute=executor, idempotency_key="key-r1")
    assert exc_info.value.code == "idempotency_conflict"

    # Replaying current key-r2 deduplicates normally
    r2_dup = mgr.dispatch(
        store, tool="relaypass_reply", arguments=args_round2, execute=executor, idempotency_key="key-r2"
    )
    assert r2_dup["deduplicated"] is True
    assert r2_dup["tool"] == "relaypass_reply"
    assert calls["count"] == 2


def test_p2_1_async_jsonl_preserves_unicode_line_separators(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "state")
    mgr = AsyncJobManager()
    task_id = "job-unicode-events"
    path = mgr._events_path(store, task_id)
    mgr._write_event(store, task_id, {"event": "phase", "detail": "line1\u2028line2\u2029end"})
    mgr._write_event(store, task_id, {"event": "done", "detail": "ok"})

    assert mgr._count_events(path) == 2
    batch1, cur1, more1 = mgr._read_events(path, cursor=0, max_events=1)
    assert len(batch1) == 1
    assert batch1[0]["seq"] == 1
    assert batch1[0]["detail"] == "line1\u2028line2\u2029end"
    assert cur1 == 1
    assert more1 is True

    batch2, cur2, more2 = mgr._read_events(path, cursor=cur1, max_events=1)
    assert len(batch2) == 1
    assert batch2[0]["seq"] == 2
    assert batch2[0]["detail"] == "ok"
    assert cur2 == 2
    assert more2 is False


def test_p2_2_http_server_binds_ipv6_loopback(tmp_path: Path) -> None:
    if not socket.has_ipv6:
        pytest.skip("IPv6 not supported in this Python build")
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.bind(("::1", 0))
        probe.close()
    except OSError:
        pytest.skip("IPv6 loopback ::1 unavailable on host")

    store = JobStore(tmp_path / "state")
    mcp = RelaypassMcpServer(store)
    server = create_mcp_http_server(mcp, McpHttpConfig(host="::1", port=0, allow_no_auth=True))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert server.url.startswith("http://[::1]:")
        with urllib.request.urlopen(server.health_url, timeout=3) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["status"] == "ok"
    finally:
        server.stop()
        thread.join(timeout=2)


def test_p2_3_repo_read_caps_actual_stream_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    exact_file = repo / "exact.txt"
    exact_file.write_bytes(b"a" * mcp_repo_tools.MAX_READ_FILE_BYTES)
    ok = mcp_repo_tools.repo_read(repo, path="exact.txt", max_bytes=1024)
    assert ok["total_lines"] == 1

    growing = repo / "growing.txt"
    growing.write_bytes(b"small")
    requested_sizes: list[int] = []
    orig_open = Path.open

    class _GrowingStream(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            requested_sizes.append(-1 if size is None else size)
            return super().read(size)

    def fake_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self.resolve() == growing.resolve() and "rb" in mode:
            return _GrowingStream(b"x" * (mcp_repo_tools.MAX_READ_FILE_BYTES + 128))
        return orig_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    with pytest.raises(RelayError) as exc_info:
        mcp_repo_tools.repo_read(repo, path="growing.txt")
    assert exc_info.value.code == "file_too_large"
    assert requested_sizes == [mcp_repo_tools.MAX_READ_FILE_BYTES + 1]


def test_p2_7_repo_diff_disables_ext_diff_and_textconv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    captured: list[tuple[str, ...]] = []

    class _FakeCompleted:
        returncode = 0
        stdout = "diff --git a/a.py b/a.py\n+ok\n"
        stderr = ""

    def fake_git(cwd: Path, *args: str) -> Any:
        captured.append(args)
        if args == ("rev-parse", "--show-toplevel"):
            out = _FakeCompleted()
            out.stdout = str(repo) + "\n"
            return out
        return _FakeCompleted()

    monkeypatch.setattr(mcp_repo_tools, "_is_git_repo", lambda _root: True)
    monkeypatch.setattr(mcp_repo_tools, "_git", fake_git)
    res = mcp_repo_tools.repo_diff(repo, staged=True)
    assert res["staged"] is True
    diff_calls = [c for c in captured if "diff" in c]
    assert len(diff_calls) == 1
    assert diff_calls[0][:4] == ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv")


def test_p1_3_external_review_locks_job_and_rejects_corrupt_reviews(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store1 = JobStore(state_dir)
    store2 = JobStore(state_dir)
    hub = HubStore(state_dir)
    server2 = RelaypassMcpServer(store2)
    _make_job(store1, "job-lock-test")

    # While store1 holds job lock, store2 review must fail with job_running and write nothing to SQLite
    with store1.hold_job("job-lock-test", op="test"):
        res = _call_tool(
            server2,
            "relaypass_submit_review",
            {"job_id": "job-lock-test", "verdict": "PASS", "reviewer": "ext", "review_id": "rev-blocked"},
        )
        assert res["isError"] is True
        err = json.loads(res["content"][0]["text"])["error"]
        assert err["code"] == "job_running"
        assert hub.list_external_reviews(job_id="job-lock-test") == []

    # After lock release, two distinct reviews are both preserved in SQLite and job.json
    r1 = _call_tool(
        server2,
        "relaypass_submit_review",
        {"job_id": "job-lock-test", "verdict": "PASS", "reviewer": "ext1", "review_id": "rev-one"},
    )
    r2 = _call_tool(
        server2,
        "relaypass_submit_review",
        {"job_id": "job-lock-test", "verdict": "PASS", "reviewer": "ext2", "review_id": "rev-two"},
    )
    assert r1["isError"] is False and r2["isError"] is False
    assert len(hub.list_external_reviews(job_id="job-lock-test")) == 2
    job_data = store1.load_job("job-lock-test")
    assert [item["review_id"] for item in job_data["external_reviews"]] == ["rev-one", "rev-two"]

    # Corrupt external_reviews field fails closed before writing SQLite
    corrupt_job = _make_job(store1, "job-corrupt")
    corrupt_job["external_reviews"] = "not-a-list"
    store1.save_job(corrupt_job)
    bad = _call_tool(
        server2,
        "relaypass_submit_review",
        {"job_id": "job-corrupt", "verdict": "PASS", "reviewer": "ext", "review_id": "rev-corrupt"},
    )
    assert bad["isError"] is True
    assert json.loads(bad["content"][0]["text"])["error"]["code"] == "invalid_args"
    assert hub.list_external_reviews(job_id="job-corrupt") == []


def test_p2_4_cumulative_thread_must_preserve_flows_to_review_job_and_rework(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = JobStore(state_dir)
    hub = HubStore(state_dir)
    server = RelaypassMcpServer(store)
    _make_job(store, "job-preserve")

    thread = hub.create_thread(title="invariants", cwd=str(tmp_path), job_id="job-preserve", must_preserve=["A"])
    dec = hub.request_decision(thread["thread_id"], question="Q?", requested_by="impl")
    hub.submit_decision(dec["decision_id"], decision="Go", decided_by="arch", must_preserve=["B"])

    res = _call_tool(
        server,
        "relaypass_request_revision",
        {
            "job_id": "job-preserve",
            "thread_id": thread["thread_id"],
            "reviewer": "ext",
            "findings": ["[P1] Fix null check"],
            "must_preserve": ["B", "C"],
        },
    )
    assert res["isError"] is False
    payload = res["structuredContent"]
    assert payload["review"]["must_preserve"] == ["A", "B", "C"]
    job_after = store.load_job("job-preserve")
    assert job_after["last_review"]["must_preserve"] == ["A", "B", "C"]
    rework = payload["rework_prompt"]
    assert rework.index("A") < rework.index("B") < rework.index("C")
    assert rework.count("- A") == 1 and rework.count("- B") == 1 and rework.count("- C") == 1

    # Omitting must_preserve on a follow-up review still inherits A, B, C
    res2 = _call_tool(
        server,
        "relaypass_submit_review",
        {"job_id": "job-preserve", "thread_id": thread["thread_id"], "verdict": "PASS", "reviewer": "ext"},
    )
    assert res2["isError"] is False
    assert res2["structuredContent"]["review"]["must_preserve"] == ["A", "B", "C"]
    assert store.load_job("job-preserve")["last_review"]["must_preserve"] == ["A", "B", "C"]


def test_p2_5_workbench_review_card_deduplicates_blocking_and_advisory() -> None:
    snapshot = {
        "external_reviews": [
            {
                "review_id": "rev-mix",
                "job_id": "job-1",
                "verdict": "CHANGES_REQUESTED",
                "reviewer": "ext",
                "blocking_findings": ["[P1] Real blocker"],
                "findings": ["[P1] Real blocker", "[P3] Optional nit"],
            },
            {
                "review_id": "rev-block-only",
                "job_id": "job-2",
                "verdict": "CHANGES_REQUESTED",
                "reviewer": "ext",
                "blocking_findings": ["[P0] Critical issue"],
                "findings": ["[P0] Critical issue"],
            },
        ]
    }
    html = render_workbench_html(snapshot)
    assert html.count("[P1] Real blocker") == 1
    assert html.count("[P3] Optional nit") == 1
    assert html.count("[P0] Critical issue") == 1
    # rev-block-only should have Advisory findings count == 0
    block_card = html[html.index("rev-block-only") :]
    assert 'Advisory findings <span class="count">0</span>' in block_card


def test_p2_6_workbench_snapshot_resolves_older_linked_job_exec_state(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = JobStore(state_dir)
    hub = HubStore(state_dir)

    old_job = _make_job(store, "job-old", state="completed")
    old_job["updated_at"] = "2026-12-14T08:00:00+00:00"
    store.job_file("job-old").write_text(json.dumps(old_job), encoding="utf-8")

    new_job = _make_job(store, "job-new", state="running")
    new_job["updated_at"] = "2026-12-14T12:00:00+00:00"
    store.job_file("job-new").write_text(json.dumps(new_job), encoding="utf-8")

    hub.create_thread(title="active-on-old-job", job_id="job-old")
    snap = build_workbench_snapshot(store, hub, limit=1)
    assert len(snap["jobs"]) == 1
    assert snap["jobs"][0]["job_id"] == "job-new"
    assert snap["threads"][0]["exec_state"] == "completed"


def test_p2_8_multi_approval_rejection_order_independence(tmp_path: Path) -> None:
    hub = HubStore(tmp_path / "state")

    # Order 1: reject first, approve second -> must stay needs_revision
    t1 = hub.create_thread(title="t1")
    a1 = hub.request_approval(action="apply", summary="s1", thread_id=t1["thread_id"])
    a2 = hub.request_approval(action="apply", summary="s2", thread_id=t1["thread_id"])
    hub.decide_approval(a1["approval_id"], approve=False, note="nope")
    assert hub.get_thread(t1["thread_id"])["state"] == "needs_revision"
    hub.decide_approval(a2["approval_id"], approve=True, note="ok")
    assert hub.get_thread(t1["thread_id"])["state"] == "needs_revision"

    # Order 2: approve first, reject second -> needs_revision
    t2 = hub.create_thread(title="t2")
    b1 = hub.request_approval(action="apply", summary="s1", thread_id=t2["thread_id"])
    b2 = hub.request_approval(action="apply", summary="s2", thread_id=t2["thread_id"])
    hub.decide_approval(b1["approval_id"], approve=True, note="ok")
    assert hub.get_thread(t2["thread_id"])["state"] == "waiting_approval"
    hub.decide_approval(b2["approval_id"], approve=False, note="nope")
    assert hub.get_thread(t2["thread_id"])["state"] == "needs_revision"

    # Order 3: both approve -> waiting_approval after first, approved after second
    t3 = hub.create_thread(title="t3")
    c1 = hub.request_approval(action="apply", summary="s1", thread_id=t3["thread_id"])
    c2 = hub.request_approval(action="apply", summary="s2", thread_id=t3["thread_id"])
    hub.decide_approval(c1["approval_id"], approve=True, note="ok1")
    assert hub.get_thread(t3["thread_id"])["state"] == "waiting_approval"
    hub.decide_approval(c2["approval_id"], approve=True, note="ok2")
    assert hub.get_thread(t3["thread_id"])["state"] == "approved"
