"""Regression tests for the local SQLite WAL collaboration hub store."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.hub_store import (
    MAX_CONTEXT_PACKET_BYTES,
    MAX_DIFF_EXCERPT_BYTES,
    MAX_MESSAGE_BYTES,
    HubStore,
)


def _store(tmp_path: Path) -> HubStore:
    return HubStore(tmp_path / "state")


def _thread_id(store: HubStore, title: str = "Thread") -> str:
    return store.create_thread(title=title)["thread_id"]


def test_wal_mode_and_clean_connection_closing(tmp_path: Path):
    state_dir = tmp_path / "state"
    store = HubStore(state_dir)
    store.create_thread(title="WAL thread")
    assert (state_dir / "hub.db").is_file()
    raw = sqlite3.connect(store.db_path)
    try:
        mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        raw.close()
    assert mode.lower() == "wal"
    assert store.summary()["threads_total"] == 1
    for name in ("hub.db", "hub.db-wal", "hub.db-shm"):
        path = state_dir / name
        if path.exists():
            path.unlink()


@pytest.mark.parametrize(
    "bad", ["", ".", "..", "a..b", "../x", "a/b", "a\\b", "has space", "x" * 121]
)
def test_validate_id_rejects_bad_values(tmp_path: Path, bad: str):
    store = _store(tmp_path)
    with pytest.raises(RelayError) as exc:
        store.validate_id(bad, "thread_id")
    assert exc.value.code == "invalid_args"


def test_validate_id_accepts_safe_values(tmp_path: Path):
    store = _store(tmp_path)
    assert store.validate_id("thr-1.A_b", "thread_id") == "thr-1.A_b"


def test_thread_crud_state_transitions_and_must_preserve(tmp_path: Path):
    store = _store(tmp_path)
    thread = store.create_thread(
        title="Refactor auth",
        goal="make safe",
        cwd="/repo",
        job_id="job-1",
        must_preserve=["api stable", "api stable", "no deps"],
        metadata={"owner": "backend"},
        thread_id="thr-main",
    )
    assert thread["thread_id"] == "thr-main"
    assert thread["state"] == "open"
    assert thread["goal"] == "make safe"
    assert thread["cwd"] == "/repo"
    assert thread["created_by"] == "coordinator"
    assert thread["must_preserve"] == ["api stable", "no deps"]
    assert thread["metadata"] == {"owner": "backend"}
    detail = store.get_thread("thr-main")
    assert detail["messages_count"] == 0
    assert detail["pending_decisions"] == 0
    assert detail["pending_approvals"] == 0
    assert detail["external_reviews"] == 0
    assert detail["active_reservations"] == 0
    assert store.get_thread("thr-main", include_details=False) == thread

    with pytest.raises(RelayError) as exc:
        store.create_thread(title="dup", thread_id="thr-main")
    assert exc.value.code == "thread_exists"

    updated = store.update_thread_state(
        "thr-main", "planning", job_id="job-2", must_preserve=["x", "api stable", "x"]
    )
    assert updated["state"] == "planning"
    assert updated["job_id"] == "job-2"
    assert updated["must_preserve"] == ["api stable", "no deps", "x"]
    assert store.list_threads(state="planning", job_id="job-2") == [updated]
    assert store.list_threads(job_id="job-1") == []
    assert store.list_threads(cwd="/repo") == [updated]

    other = store.create_thread(title="Other", cwd="/other")
    assert {t["thread_id"] for t in store.list_threads(limit=10)} == {"thr-main", other["thread_id"]}
    assert store.list_threads(cwd="/other", limit=5)[0]["thread_id"] == other["thread_id"]
    assert store.list_threads(limit=0) == []

    with pytest.raises(RelayError) as exc:
        store.update_thread_state("missing", "open")
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError) as exc:
        store.get_thread("missing")
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError) as exc:
        store.create_thread(title="bad", state="nope")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.create_thread(title="   ")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.create_thread(title="bad job", job_id="not a job")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.update_thread_state("thr-main", "bogus")
    assert exc.value.code == "invalid_args"


def test_mailbox_seq_pagination_and_filters(tmp_path: Path):
    store = _store(tmp_path)
    thread_a = _thread_id(store, "A")
    thread_b = _thread_id(store, "B")
    m1 = store.post_message(
        thread_a, sender="arch", role="architect", body="one", recipient="impl", artifact_refs=["a.py"]
    )
    m2 = store.post_message(thread_a, sender="impl", role="implementer", body="two", kind="status")
    m3 = store.post_message(thread_b, sender="arch", role="architect", body="three")
    assert [m1["seq"], m2["seq"], m3["seq"]] == [1, 2, 1]
    assert [m1["deduplicated"], m2["deduplicated"], m3["deduplicated"]] == [False, False, False]
    assert m1["artifact_refs"] == ["a.py"]

    page1 = store.list_inbox(thread_id=thread_a, limit=1)
    assert [m["body"] for m in page1["messages"]] == ["one"]
    assert page1["cursor"] == 0
    assert page1["next_cursor"] == 1
    assert page1["has_more"] is True
    page2 = store.list_inbox(thread_id=thread_a, cursor=1, limit=10)
    assert [m["body"] for m in page2["messages"]] == ["two"]
    assert page2["next_cursor"] == 2
    assert page2["has_more"] is False
    empty = store.list_inbox(thread_id=thread_a, cursor=2)
    assert empty["messages"] == []
    assert empty["next_cursor"] == 2
    assert empty["has_more"] is False

    global_page1 = store.list_inbox(limit=2)
    assert [m["body"] for m in global_page1["messages"]] == ["one", "two"]
    assert global_page1["has_more"] is True
    global_page2 = store.list_inbox(cursor=global_page1["next_cursor"], limit=2)
    assert [m["body"] for m in global_page2["messages"]] == ["three"]
    assert global_page2["has_more"] is False

    assert [m["body"] for m in store.list_inbox(recipient="impl")["messages"]] == ["one"]
    assert [m["body"] for m in store.list_inbox(role="implementer")["messages"]] == ["two"]
    assert store.get_thread(thread_a)["messages_count"] == 2


def test_mailbox_idempotency_dedup_and_conflict(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    kwargs = dict(
        sender="coord",
        role="coordinator",
        body="payload",
        recipient="impl",
        artifact_refs=["x.py"],
        idempotency_key="key-1",
    )
    first = store.post_message(tid, **kwargs)
    again = store.post_message(tid, **kwargs)
    assert first["deduplicated"] is False
    assert again["deduplicated"] is True
    assert again["message_id"] == first["message_id"]
    assert again["seq"] == first["seq"]
    assert store.get_thread(tid)["messages_count"] == 1

    for change in (
        {"body": "different"},
        {"artifact_refs": []},
        {"recipient": "other"},
        {"kind": "status"},
        {"role": "human"},
    ):
        with pytest.raises(RelayError) as exc:
            store.post_message(tid, **{**kwargs, **change})
        assert exc.value.code == "idempotency_conflict"

    tid2 = _thread_id(store, "T2")
    other = store.post_message(tid2, **kwargs)
    assert other["seq"] == 1
    assert other["deduplicated"] is False


def test_mailbox_validation_and_size_limit(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    exact = "a" * MAX_MESSAGE_BYTES
    message = store.post_message(tid, sender="s", role="human", body=exact)
    assert len(message["body"]) == MAX_MESSAGE_BYTES
    with pytest.raises(RelayError) as exc:
        store.post_message(tid, sender="s", role="human", body=exact + "b")
    assert exc.value.code == "invalid_args"

    bad_cases = [
        dict(sender="", role="human", body="x"),
        dict(sender="s", role="human", body="   "),
        dict(sender="s", role="nope", body="x"),
        dict(sender="s", role="human", body="x", kind="nope"),
        dict(sender="s", role="human", body="x", idempotency_key="has space"),
        dict(sender="s", role="human", body="x", idempotency_key="x" * 129),
        dict(sender="s", role="human", body="x", idempotency_key="bad\tkey"),
    ]
    for kwargs in bad_cases:
        with pytest.raises(RelayError) as exc:
            store.post_message(tid, **kwargs)
        assert exc.value.code == "invalid_args"

    with pytest.raises(RelayError) as exc:
        store.post_message("missing", sender="s", role="human", body="x")
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError):
        store.list_inbox(cursor=-1)
    with pytest.raises(RelayError):
        store.list_inbox(limit=0)
    with pytest.raises(RelayError):
        store.list_inbox(role="nope")


def test_decision_lifecycle_and_must_preserve(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    first = store.request_decision(
        tid,
        question="Which API?",
        requested_by="architect",
        options=["v1", "v2"],
        context_packet="ctx",
        diff_excerpt="+x",
        job_id="job-1",
    )
    assert first["decision_id"].startswith("dec-")
    assert first["status"] == "pending"
    assert first["options"] == ["v1", "v2"]
    assert first["context_packet"] == "ctx"
    thread = store.get_thread(tid)
    assert thread["state"] == "waiting_decision"
    assert thread["pending_decisions"] == 1

    second = store.request_decision(tid, question="Second?", requested_by="architect")
    resolved = store.submit_decision(
        first["decision_id"],
        decision="v1",
        decided_by="human",
        rationale="stable",
        must_preserve=["compat", "compat"],
    )
    assert resolved["status"] == "resolved"
    assert resolved["decision"] == "v1"
    assert resolved["rationale"] == "stable"
    assert resolved["decided_by"] == "human"
    assert resolved["resolved_at"]
    assert resolved["must_preserve"] == ["compat"]
    thread = store.get_thread(tid)
    assert thread["state"] == "waiting_decision"
    assert thread["must_preserve"] == ["compat"]
    assert thread["pending_decisions"] == 1

    with pytest.raises(RelayError) as exc:
        store.submit_decision(first["decision_id"], decision="v2", decided_by="human")
    assert exc.value.code == "decision_not_pending"

    resolved2 = store.submit_decision(
        second["decision_id"], decision="ok", decided_by="human",
        must_preserve=["compat", "perf"], next_state="planning",
    )
    assert resolved2["status"] == "resolved"
    thread = store.get_thread(tid)
    assert thread["state"] == "planning"
    assert thread["must_preserve"] == ["compat", "perf"]
    assert thread["pending_decisions"] == 0
    assert store.get_decision(first["decision_id"])["decision"] == "v1"

    resolved_ids = {d["decision_id"] for d in store.list_decisions(thread_id=tid, status="resolved")}
    assert resolved_ids == {first["decision_id"], second["decision_id"]}
    assert store.list_decisions(status="pending") == []

    with pytest.raises(RelayError) as exc:
        store.get_decision("dec-missing")
    assert exc.value.code == "decision_not_found"
    with pytest.raises(RelayError) as exc:
        store.submit_decision("dec-missing", decision="x", decided_by="human")
    assert exc.value.code == "decision_not_found"


def test_decision_packet_size_limits(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    decision = store.request_decision(
        tid,
        question="q",
        requested_by="a",
        context_packet="c" * MAX_CONTEXT_PACKET_BYTES,
        diff_excerpt="d" * MAX_DIFF_EXCERPT_BYTES,
    )
    assert len(decision["context_packet"]) == MAX_CONTEXT_PACKET_BYTES
    assert len(decision["diff_excerpt"]) == MAX_DIFF_EXCERPT_BYTES
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="q", requested_by="a",
            context_packet="c" * (MAX_CONTEXT_PACKET_BYTES + 1),
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="q", requested_by="a",
            diff_excerpt="d" * (MAX_DIFF_EXCERPT_BYTES + 1),
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.request_decision("missing", question="q", requested_by="a")
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError) as exc:
        store.request_decision(tid, question="", requested_by="a")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.submit_decision("dec-x", decision="x", decided_by="u", next_state="bogus")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.list_decisions(status="bogus")
    assert exc.value.code == "invalid_args"


def test_external_review_state_transitions_and_listing(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    review = store.record_external_review(
        job_id="job-1",
        verdict="CHANGES_REQUESTED",
        reviewer="external-bot",
        summary="fix tests",
        findings=["P1 bug"],
        blocking_findings=["P1 bug"],
        thread_id=tid,
        must_preserve=["no regressions"],
        body="details",
    )
    assert review["review_id"].startswith("rev-")
    assert review["findings"] == ["P1 bug"]
    assert review["blocking_findings"] == ["P1 bug"]
    assert review["body"] == "details"
    thread = store.get_thread(tid)
    assert thread["state"] == "needs_revision"
    assert thread["must_preserve"] == ["no regressions"]
    assert thread["external_reviews"] == 1

    passed = store.record_external_review(
        job_id="job-1",
        verdict="PASS",
        reviewer="external-bot",
        summary="looks good",
        findings=[],
        blocking_findings=[],
        thread_id=tid,
        must_preserve=["no regressions", "keep docs"],
    )
    thread = store.get_thread(tid)
    assert thread["state"] == "waiting_approval"
    assert thread["must_preserve"] == ["no regressions", "keep docs"]

    store.update_thread_state(tid, "approved")
    store.record_external_review(
        job_id="job-1", verdict="PASS", reviewer="ext", summary="ok",
        findings=[], blocking_findings=[], thread_id=tid,
    )
    assert store.get_thread(tid)["state"] == "approved"
    store.update_thread_state(tid, "closed")
    store.record_external_review(
        job_id="job-1", verdict="PASS", reviewer="ext", summary="ok",
        findings=[], blocking_findings=[], thread_id=tid,
    )
    assert store.get_thread(tid)["state"] == "closed"

    standalone = store.record_external_review(
        job_id="job-2", verdict="PASS", reviewer="ext", summary="ok",
        findings=["P3 nit"], blocking_findings=[],
    )
    assert standalone["thread_id"] is None
    job_reviews = store.list_external_reviews(job_id="job-1", limit=20)
    assert {r["review_id"] for r in job_reviews} >= {review["review_id"], passed["review_id"]}
    thread_reviews = store.list_external_reviews(thread_id=tid, limit=20)
    assert {r["review_id"] for r in thread_reviews} >= {review["review_id"], passed["review_id"]}
    assert store.list_external_reviews(job_id="job-2")[0]["review_id"] == standalone["review_id"]


def test_review_and_approval_validation_errors(tmp_path: Path):
    store = _store(tmp_path)
    with pytest.raises(RelayError) as exc:
        store.record_external_review(
            job_id="bad id", verdict="PASS", reviewer="r", summary="s",
            findings=[], blocking_findings=[],
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.record_external_review(
            job_id="job-1", verdict="FAIL", reviewer="r", summary="s",
            findings=[], blocking_findings=[],
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.record_external_review(
            job_id="job-1", verdict="PASS", reviewer="", summary="s",
            findings=[], blocking_findings=[],
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.record_external_review(
            job_id="job-1", verdict="PASS", reviewer="r", summary="s",
            findings=[], blocking_findings=[], thread_id="missing",
        )
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError) as exc:
        store.request_approval(action="", summary="x")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.request_approval(action="x", summary="")
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.request_approval(action="x", summary="y", thread_id="missing")
    assert exc.value.code == "thread_not_found"
    with pytest.raises(RelayError) as exc:
        store.list_approvals(status="weird")
    assert exc.value.code == "invalid_args"


def test_approval_lifecycle_approve_and_reject(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    approval = store.request_approval(
        action="push",
        summary="Push branch",
        requested_by="worker-1",
        thread_id=tid,
        job_id="job-1",
        payload={"branch": "feat"},
    )
    assert approval["approval_id"].startswith("apr-")
    assert approval["status"] == "pending"
    assert approval["payload"] == {"branch": "feat"}
    thread = store.get_thread(tid)
    assert thread["state"] == "waiting_approval"
    assert thread["pending_approvals"] == 1

    decided = store.decide_approval(approval["approval_id"], approve=True, decided_by="human", note="ok")
    assert decided["status"] == "approved"
    assert decided["decision_note"] == "ok"
    assert decided["decided_by"] == "human"
    assert decided["decided_at"]
    assert store.get_thread(tid)["state"] == "approved"

    with pytest.raises(RelayError) as exc:
        store.decide_approval(approval["approval_id"], approve=False)
    assert exc.value.code == "approval_not_pending"

    tid2 = _thread_id(store, "T2")
    approval2 = store.request_approval(action="delete", summary="Delete branch", thread_id=tid2)
    rejected = store.decide_approval(approval2["approval_id"], approve=False, note="not yet")
    assert rejected["status"] == "rejected"
    assert store.get_thread(tid2)["state"] == "needs_revision"

    standalone = store.request_approval(action="info", summary="FYI")
    assert standalone["thread_id"] is None
    assert store.get_approval(standalone["approval_id"])["status"] == "pending"
    assert {a["approval_id"] for a in store.list_approvals(status="rejected")} == {approval2["approval_id"]}
    assert {a["approval_id"] for a in store.list_approvals(thread_id=tid, job_id="job-1")} == {
        approval["approval_id"]
    }
    assert {a["approval_id"] for a in store.list_approvals(job_id="job-1")} == {approval["approval_id"]}

    with pytest.raises(RelayError) as exc:
        store.get_approval("apr-missing")
    assert exc.value.code == "approval_not_found"
    with pytest.raises(RelayError) as exc:
        store.decide_approval("apr-missing", approve=True)
    assert exc.value.code == "approval_not_found"


def test_file_reservations_conflicts_expiry_and_release(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    reservation = store.reserve_files(
        tid, agent="alice", paths=["src\\a.py", "./src//b.py", "src/a.py"], reason="edit"
    )
    assert reservation["reservation_id"].startswith("res-")
    assert reservation["paths"] == ["src/a.py", "src/b.py"]
    assert reservation["conflicts"] == []
    assert reservation["expires_at"]
    assert reservation["released_at"] is None
    assert store.get_thread(tid)["active_reservations"] == 1

    same_agent = store.reserve_files(tid, agent="alice", paths=["src/a.py"])
    assert same_agent["conflicts"] == []

    clash = store.reserve_files(tid, agent="bob", paths=["src/a.py", "src/c.py"])
    assert len(clash["conflicts"]) >= 1
    assert clash["conflicts"][0]["agent"] == "alice"
    assert "src/a.py" in clash["conflicts"][0]["paths"]

    dir_clash = store.reserve_files(tid, agent="carol", paths=["src"])
    assert dir_clash["conflicts"]

    released = store.release_reservation(reservation["reservation_id"])
    assert released["released_at"] is not None
    released_again = store.release_reservation(reservation["reservation_id"])
    assert released_again["released_at"] == released["released_at"]
    active_ids = {r["reservation_id"] for r in store.list_reservations(thread_id=tid)}
    assert reservation["reservation_id"] not in active_ids
    all_ids = {r["reservation_id"] for r in store.list_reservations(thread_id=tid, active_only=False)}
    assert reservation["reservation_id"] in all_ids

    bob_res = next(r for r in store.list_reservations(active_only=False) if r["agent"] == "bob")
    raw = sqlite3.connect(store.db_path)
    try:
        raw.execute(
            "UPDATE reservations SET expires_at=? WHERE reservation_id=?",
            ("2000-01-01T00:00:00+00:00", bob_res["reservation_id"]),
        )
        raw.commit()
    finally:
        raw.close()
    fresh = store.reserve_files(tid, agent="dave", paths=["src/c.py"])
    assert all(c["reservation_id"] != bob_res["reservation_id"] for c in fresh["conflicts"])
    assert {r["reservation_id"] for r in store.list_reservations(thread_id=tid)} >= {fresh["reservation_id"]}

    with pytest.raises(RelayError) as exc:
        store.release_reservation("res-missing")
    assert exc.value.code == "reservation_not_found"


def test_reservation_validation_errors(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    bad_cases = [
        dict(agent="", paths=["a.py"]),
        dict(agent="a", paths=[]),
        dict(agent="a", paths=["../escape.py"]),
        dict(agent="a", paths=["."]),
        dict(agent="a", paths=["a.py"], ttl_seconds=0),
        dict(agent="a", paths=["a.py"], ttl_seconds=86401),
        dict(agent="a", paths=["a.py"], ttl_seconds=True),
    ]
    for kwargs in bad_cases:
        with pytest.raises(RelayError) as exc:
            store.reserve_files(tid, **kwargs)
        assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.reserve_files("missing", agent="a", paths=["a.py"])
    assert exc.value.code == "thread_not_found"


def test_summary_counts(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    store.create_thread(title="T2", state="planning")
    decision = store.request_decision(tid, question="q", requested_by="a")
    store.request_approval(action="act", summary="sum", thread_id=tid)
    store.record_external_review(
        job_id="job-1", verdict="PASS", reviewer="r", summary="s", findings=[], blocking_findings=[]
    )
    store.reserve_files(tid, agent="agent", paths=["a.py"])
    summary = store.summary()
    assert summary["db_path"] == str(store.db_path)
    assert summary["threads_total"] == 2
    assert summary["threads_by_state"] == {"waiting_approval": 1, "planning": 1}
    assert summary["pending_decisions"] == 1
    assert summary["pending_approvals"] == 1
    assert summary["external_reviews"] == 1
    assert summary["active_reservations"] == 1

    store.submit_decision(decision["decision_id"], decision="yes", decided_by="human")
    pending_approval = store.list_approvals(status="pending")[0]["approval_id"]
    store.decide_approval(pending_approval, approve=True)
    summary = store.summary()
    assert summary["pending_decisions"] == 0
    assert summary["pending_approvals"] == 0


def test_concurrent_threads_and_messages_have_no_lost_writes(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store, "Shared")
    workers = 8
    per_worker = 6

    def work(index: int) -> list[int]:
        seqs: list[int] = []
        for j in range(per_worker):
            message = store.post_message(
                tid, sender=f"agent-{index}", role="implementer", body=f"{index}:{j}"
            )
            assert message["deduplicated"] is False
            seqs.append(message["seq"])
        if index % 2 == 0:
            store.create_thread(title=f"concurrent-{index}")
        return seqs

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(work, range(workers)))

    all_seqs = sorted(seq for seqs in results for seq in seqs)
    assert all_seqs == list(range(1, workers * per_worker + 1))
    inbox = store.list_inbox(thread_id=tid, limit=workers * per_worker + 10)
    assert len(inbox["messages"]) == workers * per_worker
    assert [m["seq"] for m in inbox["messages"]] == list(range(1, workers * per_worker + 1))
    assert len({m["message_id"] for m in inbox["messages"]}) == workers * per_worker
    assert len(store.list_threads(limit=100)) == 1 + workers // 2
    assert store.get_thread(tid)["messages_count"] == workers * per_worker


def test_cancel_decision_transitions_thread_and_rejects_non_pending(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    first = store.request_decision(tid, question="First?", requested_by="architect")
    second = store.request_decision(tid, question="Second?", requested_by="architect")

    cancelled = store.cancel_decision(
        first["decision_id"], cancelled_by="human", reason="superseded", next_state="needs_revision"
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["decided_by"] == "human"
    assert cancelled["rationale"] == "superseded"
    assert cancelled["resolved_at"]
    assert cancelled["thread_state"] == "waiting_decision"
    assert cancelled["remaining_pending_decisions"] == 1
    assert store.get_thread(tid)["state"] == "waiting_decision"

    last = store.cancel_decision(second["decision_id"], next_state="needs_revision")
    assert last["status"] == "cancelled"
    assert last["thread_state"] == "needs_revision"
    assert last["remaining_pending_decisions"] == 0
    assert store.get_thread(tid)["state"] == "needs_revision"

    with pytest.raises(RelayError) as exc:
        store.cancel_decision("dec-missing")
    assert exc.value.code == "decision_not_found"
    with pytest.raises(RelayError) as exc:
        store.cancel_decision(second["decision_id"])
    assert exc.value.code == "decision_not_pending"

    tid2 = _thread_id(store, "Resolved")
    decision = store.request_decision(tid2, question="Q", requested_by="a")
    store.submit_decision(decision["decision_id"], decision="yes", decided_by="human")
    with pytest.raises(RelayError) as exc:
        store.cancel_decision(decision["decision_id"])
    assert exc.value.code == "decision_not_pending"
    with pytest.raises(RelayError) as exc:
        store.cancel_decision("dec-1", reason=123)
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.cancel_decision("dec-1", next_state="bogus")
    assert exc.value.code == "invalid_args"


def test_request_decision_supersede_is_atomic_and_thread_scoped(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store, "A")
    other_tid = _thread_id(store, "B")
    old = store.request_decision(tid, question="Old?", requested_by="architect", decision_id="dec-old")
    old2 = store.request_decision(tid, question="Old2?", requested_by="architect", decision_id="dec-old2")
    foreign = store.request_decision(
        other_tid, question="Foreign?", requested_by="architect", decision_id="dec-foreign"
    )

    replacement = store.request_decision(
        tid, question="New?", requested_by="architect", decision_id="dec-new",
        supersede_decision_ids=[old["decision_id"], old2["decision_id"], old["decision_id"]],
    )
    assert replacement["status"] == "pending"
    assert replacement["superseded_decision_ids"] == ["dec-old", "dec-old2"]
    for decision_id in ("dec-old", "dec-old2"):
        cancelled = store.get_decision(decision_id)
        assert cancelled["status"] == "cancelled"
        assert cancelled["decided_by"] == "architect"
        assert cancelled["rationale"] == "Superseded by dec-new"
    assert store.get_thread(tid)["state"] == "waiting_decision"

    snapshot = {d["decision_id"]: d["status"] for d in store.list_decisions(thread_id=tid)}
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Cross?", requested_by="architect", decision_id="dec-cross",
            supersede_decision_ids=[foreign["decision_id"]],
        )
    assert exc.value.code == "invalid_args"
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Again?", requested_by="architect", decision_id="dec-again",
            supersede_decision_ids=[old["decision_id"]],
        )
    assert exc.value.code == "decision_not_pending"
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Missing?", requested_by="architect", decision_id="dec-missing-sup",
            supersede_decision_ids=["dec-nope"],
        )
    assert exc.value.code == "decision_not_found"
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Self?", requested_by="architect", decision_id="dec-self",
            supersede_decision_ids=["dec-self"],
        )
    assert exc.value.code == "invalid_args"
    assert {d["decision_id"]: d["status"] for d in store.list_decisions(thread_id=tid)} == snapshot
    assert store.get_decision(foreign["decision_id"])["status"] == "pending"


def test_submit_decision_atomic_writeback_cancels_obsolete_and_attaches_message(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Ship?", requested_by="architect", decision_id="dec-current")
    obsolete = store.request_decision(tid, question="Old?", requested_by="architect", decision_id="dec-obsolete")

    result = store.submit_decision(
        current["decision_id"],
        decision="ship",
        decided_by="human",
        rationale="ready",
        must_preserve=["compat"],
        next_state="planning",
        message_body="Approved with evidence",
        message_sender="reviewer-1",
        message_role="reviewer",
        message_kind="review",
        artifact_refs=["reports/verify.txt"],
        idempotency_key="submit-1",
        cancel_decision_ids=[obsolete["decision_id"]],
    )
    assert result["status"] == "resolved"
    assert result["decision"] == "ship"
    assert result["decided_by"] == "human"
    assert result["rationale"] == "ready"
    assert result["must_preserve"] == ["compat"]
    assert result["idempotency_key"] == "submit-1"
    assert result["thread_state"] == "planning"
    assert result["remaining_pending_decisions"] == 0
    assert result["cancelled_decision_ids"] == ["dec-obsolete"]
    assert result["deduplicated"] is False
    assert result["writeback_verified"] is True
    assert result["message_id"]
    message = result["message"]
    assert message["message_id"] == result["message_id"]
    assert message["thread_id"] == tid
    assert message["sender"] == "reviewer-1"
    assert message["role"] == "reviewer"
    assert message["kind"] == "review"
    assert message["body"] == "Approved with evidence"
    assert message["artifact_refs"] == ["reports/verify.txt"]

    cancelled = store.get_decision(obsolete["decision_id"])
    assert cancelled["status"] == "cancelled"
    assert cancelled["decided_by"] == "human"
    assert cancelled["rationale"] == "Superseded by dec-current"
    thread = store.get_thread(tid)
    assert thread["state"] == "planning"
    assert thread["must_preserve"] == ["compat"]
    assert thread["messages_count"] == 1
    assert [m["message_id"] for m in store.list_inbox(thread_id=tid)["messages"]] == [result["message_id"]]


def test_submit_decision_keeps_waiting_state_when_pending_remains(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Ship?", requested_by="a", decision_id="dec-current")
    store.request_decision(tid, question="Other?", requested_by="a", decision_id="dec-other")
    result = store.submit_decision(
        current["decision_id"], decision="ship", decided_by="human",
        message_body="note", next_state="planning",
    )
    assert result["thread_state"] == "waiting_decision"
    assert result["remaining_pending_decisions"] == 1
    assert result["cancelled_decision_ids"] == []
    assert store.get_thread(tid)["state"] == "waiting_decision"


def test_submit_decision_rolls_back_on_invalid_cancel_or_message(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store, "A")
    other_tid = _thread_id(store, "B")
    current = store.request_decision(tid, question="Current?", requested_by="a", decision_id="dec-current")
    foreign = store.request_decision(other_tid, question="Foreign?", requested_by="a", decision_id="dec-foreign")

    with pytest.raises(RelayError) as exc:
        store.submit_decision(
            current["decision_id"], decision="yes", decided_by="human",
            message_body="should not persist", idempotency_key="rollback-1",
            cancel_decision_ids=[foreign["decision_id"]],
        )
    assert exc.value.code == "invalid_args"
    assert store.get_decision(current["decision_id"])["status"] == "pending"
    assert store.get_thread(tid)["messages_count"] == 0
    assert store.get_thread(tid)["state"] == "waiting_decision"

    resolved = store.request_decision(tid, question="Done?", requested_by="a", decision_id="dec-done")
    store.submit_decision(resolved["decision_id"], decision="ok", decided_by="human")
    with pytest.raises(RelayError) as exc:
        store.submit_decision(
            current["decision_id"], decision="yes", decided_by="human",
            message_body="also should not persist", cancel_decision_ids=[resolved["decision_id"]],
        )
    assert exc.value.code == "decision_not_pending"
    assert store.get_decision(current["decision_id"])["status"] == "pending"
    assert store.get_decision(resolved["decision_id"])["status"] == "resolved"
    assert store.get_thread(tid)["messages_count"] == 0

    pending = store.request_decision(tid, question="Cancel me?", requested_by="a", decision_id="dec-cancel")
    with pytest.raises(RelayError) as exc:
        store.submit_decision(
            current["decision_id"], decision="yes", decided_by="human",
            message_body="x", message_role="not-a-role", cancel_decision_ids=[pending["decision_id"]],
        )
    assert exc.value.code == "invalid_args"
    assert store.get_decision(current["decision_id"])["status"] == "pending"
    assert store.get_decision(pending["decision_id"])["status"] == "pending"
    assert store.get_thread(tid)["messages_count"] == 0


def test_submit_decision_message_idempotency_conflict_rolls_back(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    store.post_message(
        tid, sender="s", role="reviewer", body="existing", kind="review", idempotency_key="shared-key"
    )
    decision = store.request_decision(tid, question="Q?", requested_by="a")
    with pytest.raises(RelayError) as exc:
        store.submit_decision(
            decision["decision_id"], decision="yes", decided_by="human",
            message_body="different body", idempotency_key="shared-key",
        )
    assert exc.value.code == "idempotency_conflict"
    assert store.get_decision(decision["decision_id"])["status"] == "pending"
    assert store.get_thread(tid)["messages_count"] == 1


def test_submit_decision_reuses_matching_idempotent_message(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    posted = store.post_message(
        tid, sender="human", role="reviewer", body="Approved", kind="review",
        artifact_refs=["a.txt"], idempotency_key="msg-reuse",
    )
    decision = store.request_decision(tid, question="Q?", requested_by="a")
    result = store.submit_decision(
        decision["decision_id"], decision="yes", decided_by="human",
        message_body="Approved", message_kind="review", artifact_refs=["a.txt"],
        idempotency_key="msg-reuse",
    )
    assert result["message_id"] == posted["message_id"]
    assert result["message"]["message_id"] == posted["message_id"]
    assert store.get_thread(tid)["messages_count"] == 1


def test_submit_decision_idempotent_replay_and_conflict(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Ship?", requested_by="a", decision_id="dec-current")
    obsolete = store.request_decision(tid, question="Old?", requested_by="a", decision_id="dec-obsolete")
    kwargs = dict(
        decision="ship", decided_by="human", rationale="ready", must_preserve=["compat"],
        next_state="planning", message_body="Approved", message_sender="reviewer-1",
        message_role="reviewer", message_kind="review", artifact_refs=["a.txt"],
        idempotency_key="submit-1", cancel_decision_ids=[obsolete["decision_id"]],
    )
    first = store.submit_decision(current["decision_id"], **kwargs)
    again = store.submit_decision(current["decision_id"], **kwargs)
    assert first["deduplicated"] is False
    assert again["deduplicated"] is True
    assert again["writeback_verified"] is True
    assert again["message_id"] == first["message_id"]
    assert again["message"] == first["message"]
    assert again["thread_state"] == first["thread_state"] == "planning"
    assert again["remaining_pending_decisions"] == 0
    assert again["cancelled_decision_ids"] == ["dec-obsolete"]
    assert store.get_thread(tid)["messages_count"] == 1

    for change in (
        {"decision": "hold"},
        {"rationale": "different"},
        {"message_body": "Different"},
        {"message_sender": "other"},
        {"artifact_refs": []},
        {"must_preserve": ["new-requirement"]},
        {"cancel_decision_ids": ["dec-missing"]},
    ):
        with pytest.raises(RelayError) as exc:
            store.submit_decision(current["decision_id"], **{**kwargs, **change})
        assert exc.value.code == "idempotency_conflict"
    assert store.get_thread(tid)["messages_count"] == 1

    other = store.request_decision(tid, question="Another?", requested_by="a", decision_id="dec-another")
    with pytest.raises(RelayError) as exc:
        store.submit_decision(other["decision_id"], decision="x", decided_by="human", idempotency_key="submit-1")
    assert exc.value.code == "idempotency_conflict"
    assert store.get_decision(other["decision_id"])["status"] == "pending"


def test_submit_decision_idempotent_replay_rejects_payload_drift(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Ship?", requested_by="a", decision_id="dec-current")
    doomed = store.request_decision(tid, question="B?", requested_by="a", decision_id="dec-b")
    independent = store.request_decision(tid, question="C?", requested_by="a", decision_id="dec-c")
    store.cancel_decision(independent["decision_id"], cancelled_by="human", reason="independent")

    kwargs = dict(
        decision="revise", decided_by="human", rationale="needs work", must_preserve=["compat"],
        next_state="needs_revision", message_body="Please revise", message_sender="reviewer-1",
        message_role="reviewer", message_kind="review", artifact_refs=["a.txt"],
        idempotency_key="submit-1", cancel_decision_ids=[doomed["decision_id"]],
    )
    first = store.submit_decision(current["decision_id"], **kwargs)
    assert first["cancelled_decision_ids"] == ["dec-b"]
    assert first["thread_state"] == "needs_revision"

    for change in (
        {"cancel_decision_ids": [independent["decision_id"]]},
        {"cancel_decision_ids": []},
        {"must_preserve": []},
        {"next_state": "closed"},
    ):
        with pytest.raises(RelayError) as exc:
            store.submit_decision(current["decision_id"], **{**kwargs, **change})
        assert exc.value.code == "idempotency_conflict"

    replay = store.submit_decision(current["decision_id"], **kwargs)
    assert replay["deduplicated"] is True
    assert replay["writeback_verified"] is True
    assert replay["cancelled_decision_ids"] == ["dec-b"]
    assert store.get_decision(independent["decision_id"])["status"] == "cancelled"
    assert store.get_thread(tid)["state"] == "needs_revision"
    assert store.get_thread(tid)["messages_count"] == 1


def test_submit_decision_thread_update_failure_rolls_back_all_writes(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Current?", requested_by="a", decision_id="dec-current")
    obsolete = store.request_decision(tid, question="Old?", requested_by="a", decision_id="dec-obsolete")
    raw = sqlite3.connect(store.db_path)
    try:
        raw.execute(
            "CREATE TRIGGER fail_thread_update BEFORE UPDATE ON threads "
            "BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(sqlite3.IntegrityError):
        store.submit_decision(
            current["decision_id"], decision="ship", decided_by="human",
            message_body="never persisted", idempotency_key="rollback-2",
            cancel_decision_ids=[obsolete["decision_id"]],
        )
    assert store.get_decision(current["decision_id"])["status"] == "pending"
    assert store.get_decision(obsolete["decision_id"])["status"] == "pending"
    thread = store.get_thread(tid)
    assert thread["messages_count"] == 0
    assert thread["state"] == "waiting_decision"


def test_request_decision_duplicate_id_rolls_back_supersede(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    store.request_decision(tid, question="Existing?", requested_by="a", decision_id="dec-dup")
    old = store.request_decision(tid, question="Old?", requested_by="a", decision_id="dec-old")
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Duplicate?", requested_by="a", decision_id="dec-dup",
            supersede_decision_ids=[old["decision_id"]],
        )
    assert exc.value.code == "decision_exists"
    assert store.get_decision(old["decision_id"])["status"] == "pending"


def test_submit_decision_pre_resolve_check_runs_only_on_fresh_resolution(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    current = store.request_decision(tid, question="Q?", requested_by="a", decision_id="dec-current")
    obsolete = store.request_decision(tid, question="Old?", requested_by="a", decision_id="dec-old")
    calls: list[str] = []

    def reject(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        calls.append(str(row["decision_id"]))
        raise RelayError("head_mismatch", "stale")

    with pytest.raises(RelayError) as exc:
        store.submit_decision(
            current["decision_id"], decision="ship", decided_by="human",
            message_body="blocked", idempotency_key="check-1",
            cancel_decision_ids=[obsolete["decision_id"]], pre_resolve_check=reject,
        )
    assert exc.value.code == "head_mismatch"
    assert calls == ["dec-current"]
    assert store.get_decision(current["decision_id"])["status"] == "pending"
    assert store.get_decision(obsolete["decision_id"])["status"] == "pending"
    assert store.get_thread(tid)["messages_count"] == 0

    store.submit_decision(
        current["decision_id"], decision="ship", decided_by="human",
        idempotency_key="check-1", pre_resolve_check=lambda conn, row: calls.append("fresh"),
    )
    calls.clear()
    replay = store.submit_decision(
        current["decision_id"], decision="ship", decided_by="human",
        idempotency_key="check-1", pre_resolve_check=reject,
    )
    assert replay["deduplicated"] is True
    assert calls == []


def test_latest_resolved_decision_orders_by_resolved_at_across_full_thread(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    raw = sqlite3.connect(store.db_path)
    try:
        for index in range(51):
            decision_id = f"dec-{index:03d}"
            resolved_at = (
                "2099-01-02T00:00:00+00:00" if index == 0 else "2099-01-01T00:00:00+00:00"
            )
            raw.execute(
                "INSERT INTO decisions (decision_id, thread_id, job_id, status, question, options_json, "
                "context_packet, diff_excerpt, requested_by, decision, rationale, must_preserve_json, "
                "decided_by, created_at, resolved_at) VALUES (?, ?, NULL, 'resolved', 'Q?', '[]', '', '', "
                "'a', 'yes', '', '[]', 'human', ?, ?)",
                (decision_id, tid, f"2026-01-01T00:00:{index:02d}+00:00", resolved_at),
            )
        raw.commit()
    finally:
        raw.close()

    latest = store.latest_resolved_decision(tid)
    assert latest is not None
    assert latest["decision_id"] == "dec-000"
    assert "idempotency_payload_json" not in latest

    raw = sqlite3.connect(store.db_path)
    try:
        raw.execute(
            "UPDATE decisions SET resolved_at='2099-01-03T00:00:00+00:00' "
            "WHERE decision_id IN ('dec-010', 'dec-020')"
        )
        raw.commit()
    finally:
        raw.close()
    tied = store.latest_resolved_decision(tid)
    assert tied is not None
    assert tied["decision_id"] == "dec-020"
    assert store.latest_resolved_decision("thr-missing") is None


def test_schema_migration_adds_decision_idempotency_columns(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "hub.db"
    raw = sqlite3.connect(db_path)
    try:
        raw.execute(
            "CREATE TABLE threads (thread_id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, "
            "cwd TEXT, state TEXT NOT NULL, job_id TEXT, created_by TEXT NOT NULL, "
            "must_preserve_json TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        raw.execute(
            "CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, job_id TEXT, "
            "status TEXT NOT NULL, question TEXT NOT NULL, options_json TEXT NOT NULL, "
            "context_packet TEXT NOT NULL, diff_excerpt TEXT NOT NULL, requested_by TEXT NOT NULL, "
            "decision TEXT, rationale TEXT, must_preserve_json TEXT NOT NULL, decided_by TEXT, "
            "created_at TEXT NOT NULL, resolved_at TEXT)"
        )
        raw.execute(
            "INSERT INTO threads VALUES ('thr-old', 'Old', '', NULL, 'waiting_decision', NULL, 'coord', "
            "'[]', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        raw.execute(
            "INSERT INTO decisions VALUES ('dec-old', 'thr-old', NULL, 'pending', 'Q?', '[]', '', '', "
            "'arch', NULL, NULL, '[]', NULL, '2026-01-01T00:00:00+00:00', NULL)"
        )
        raw.commit()
    finally:
        raw.close()

    store = HubStore(state_dir)
    raw = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in raw.execute("PRAGMA table_info(decisions)")}
        indexes = {row[1] for row in raw.execute("PRAGMA index_list(decisions)")}
    finally:
        raw.close()
    assert {"idempotency_key", "message_id", "idempotency_payload_json"} <= columns
    assert "idx_decisions_thread_idempotency" in indexes
    existing = store.get_decision("dec-old")
    assert existing["question"] == "Q?"
    assert existing["idempotency_key"] is None
    assert existing["message_id"] is None
    assert "idempotency_payload_json" not in existing

    resolved = store.submit_decision(
        "dec-old", decision="yes", decided_by="human", message_body="Done", idempotency_key="idem-1"
    )
    assert resolved["status"] == "resolved"
    assert resolved["idempotency_key"] == "idem-1"
    assert resolved["message_id"]
    assert resolved["thread_state"] == "planning"
    reopened = HubStore(state_dir)
    assert reopened.get_decision("dec-old")["idempotency_key"] == "idem-1"
    assert "idempotency_payload_json" not in reopened.get_decision("dec-old")
    assert all("idempotency_payload_json" not in d for d in reopened.list_decisions(thread_id="thr-old"))


def test_schema_migration_adds_review_target_and_scope_paths_columns(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    db_path = state_dir / "hub.db"
    raw = sqlite3.connect(db_path)
    try:
        raw.execute(
            "CREATE TABLE threads (thread_id TEXT PRIMARY KEY, title TEXT NOT NULL, goal TEXT NOT NULL, "
            "cwd TEXT, state TEXT NOT NULL, job_id TEXT, created_by TEXT NOT NULL, "
            "must_preserve_json TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        raw.execute(
            "CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, job_id TEXT, "
            "status TEXT NOT NULL, question TEXT NOT NULL, options_json TEXT NOT NULL, "
            "context_packet TEXT NOT NULL, diff_excerpt TEXT NOT NULL, requested_by TEXT NOT NULL, "
            "decision TEXT, rationale TEXT, must_preserve_json TEXT NOT NULL, decided_by TEXT, "
            "created_at TEXT NOT NULL, resolved_at TEXT)"
        )
        raw.execute(
            "INSERT INTO threads VALUES ('thr-legacy', 'Legacy', '', NULL, 'waiting_decision', NULL, 'coord', "
            "'[]', '{}', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        raw.execute(
            "INSERT INTO decisions VALUES ('dec-legacy', 'thr-legacy', NULL, 'pending', 'Legacy Q?', '[]', '', '', "
            "'arch', NULL, NULL, '[]', NULL, '2026-01-01T00:00:00+00:00', NULL)"
        )
        raw.commit()
    finally:
        raw.close()

    HubStore(state_dir)
    store = HubStore(state_dir)
    raw = sqlite3.connect(db_path)
    try:
        columns = {row[1] for row in raw.execute("PRAGMA table_info(decisions)")}
    finally:
        raw.close()
    assert {"review_target", "scope_paths_json"} <= columns

    existing = store.get_decision("dec-legacy")
    assert existing["review_target"] is None
    assert existing["scope_paths"] == []
    listed = store.list_decisions(thread_id="thr-legacy")
    assert listed[0]["review_target"] is None
    assert listed[0]["scope_paths"] == []

    created = store.request_decision(
        "thr-legacy",
        question="Scoped?",
        requested_by="arch",
        decision_id="dec-scoped",
        review_target="a1b2c3d",
        scope_paths=["scripts/a.py", "scripts/b.py"],
    )
    assert created["review_target"] == "a1b2c3d"
    assert created["scope_paths"] == ["scripts/a.py", "scripts/b.py"]

    reopened = HubStore(state_dir)
    persisted = reopened.get_decision("dec-scoped")
    assert persisted["review_target"] == "a1b2c3d"
    assert persisted["scope_paths"] == ["scripts/a.py", "scripts/b.py"]


def test_request_decision_scoped_round_trip_and_normalization(tmp_path: Path):
    store = _store(tmp_path)
    tid = _thread_id(store)
    sha = "a1b2c3d"
    decision = store.request_decision(
        tid,
        question="Scoped change?",
        requested_by="architect",
        decision_id="dec-scoped",
        review_target=sha,
        scope_paths=["scripts\\a.py", "./scripts//b.py", "scripts/a.py"],
    )
    assert decision["review_target"] == sha
    assert decision["scope_paths"] == ["scripts/a.py", "scripts/b.py"]

    fetched = store.get_decision("dec-scoped")
    assert fetched["review_target"] == sha
    assert fetched["scope_paths"] == ["scripts/a.py", "scripts/b.py"]

    listed = store.list_decisions(thread_id=tid)
    assert [item["decision_id"] for item in listed] == ["dec-scoped"]
    assert listed[0]["review_target"] == sha
    assert listed[0]["scope_paths"] == ["scripts/a.py", "scripts/b.py"]

    unscoped = store.request_decision(
        tid, question="Unscoped?", requested_by="architect", decision_id="dec-unscoped"
    )
    assert unscoped["review_target"] is None
    assert unscoped["scope_paths"] == []


@pytest.mark.parametrize("bad_target", ["zzzzzzz", "abc123", "a" * 41, "deadbee!"])
def test_request_decision_rejects_invalid_review_target(tmp_path: Path, bad_target: str):
    store = _store(tmp_path)
    tid = _thread_id(store)
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Q?", requested_by="architect", review_target=bad_target
        )
    assert exc.value.code == "invalid_args"
    assert store.list_decisions(thread_id=tid) == []


@pytest.mark.parametrize(
    "bad_scope",
    [
        [],
        "not-a-list",
        ["   "],
        ["../escape.py"],
        ["a/../b.py"],
        ["/abs/path.py"],
        ["C:/win.py"],
        ["-leading-dash"],
        ["nul\x00byte.py"],
        [f"f{i}.py" for i in range(201)],
    ],
)
def test_request_decision_rejects_invalid_scope_paths(tmp_path: Path, bad_scope: Any):
    store = _store(tmp_path)
    tid = _thread_id(store)
    with pytest.raises(RelayError) as exc:
        store.request_decision(
            tid, question="Q?", requested_by="architect", scope_paths=bad_scope
        )
    assert exc.value.code == "invalid_args"
    assert store.list_decisions(thread_id=tid) == []
