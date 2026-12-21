"""Storage, authenticated HTTP actions and the real external-review bridge."""
from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from relaypass.core import RelayError, extract_blocking_findings
from relaypass.hub_store import HubStore
from relaypass.store import JobStore
from relaypass.ui_api import action_annotations, build_job_xray, compute_state_revision
from relaypass.ui_server import create_ui_server

BASE = {"path": "src/demo.py", "line": 4, "comment": " validate input "}
SUBMIT = "annotations/submit-rework"


@pytest.fixture
def state(tmp_path):
    store = JobStore(tmp_path)
    for jid in ("a", "b"):
        store.create_job({"job_id": jid, "state": "awaiting_review", "rounds": []})
    return store, HubStore(tmp_path)


@pytest.fixture
def post(state):
    server = create_ui_server(state[0], host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()

    def request(data, suffix="", job="a", **headers):
        conn = http.client.HTTPConnection(server.authority, timeout=5)
        auth = {"Authorization": f"Bearer {server.token}", "Origin": server.url, "Content-Type": "application/json"}
        auth.update(headers)
        try:
            conn.request("POST", f"/api/jobs/{job}/annotations{suffix}", json.dumps(data),
                         {k: v for k, v in auth.items() if v is not None})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_migration_revision_and_atomic_selection(state):
    store, hub = state
    thread = hub.create_thread(title="old")
    with sqlite3.connect(hub.db_path) as conn:
        conn.execute("DROP TABLE diff_annotations")
    hub = HubStore(store.root)
    assert hub.get_thread(thread["thread_id"])["title"] == "old"
    before = compute_state_revision(store, hub)
    row = hub.create_diff_annotation("a", **(BASE | {"path": r".\src//demo.py"}))
    assert row["comment"] == "validate input" and row["path"] == BASE["path"]
    assert (row["side"], row["severity"], row["behavior_tag"]) == ("new", "P1", "")
    assert compute_state_revision(store, hub) != before
    aid = row["annotation_id"]
    other = hub.create_diff_annotation("b", **BASE)["annotation_id"]
    for ids in ([aid, other], [aid, aid], [aid, "missing"]):
        with pytest.raises(RelayError):
            hub.mark_diff_annotations_submitted("a", ids, "rev-1")
        assert hub.list_diff_annotations("a", status="open") == [row]
    assert hub.mark_diff_annotations_submitted("a", [aid], "rev-1") == 1
    with pytest.raises(RelayError):
        hub.delete_diff_annotation("a", aid)


@pytest.mark.parametrize("bad", [
    {"path": p} for p in ("../x", "a/../x", "\x00", "z\n", "a\tb", "/x", r"\\host\a", "C:x", "a"*513, "")
] + [{"line": n} for n in (0, True, 1.1, "1", 2**64)] + [
    {"severity": "P4"}, {"side": []}, {"comment": "  "}, {"comment": "a"*2001},
    {"author": "a"*121}, {"line_excerpt": "a"*513}, {"behavior_tag": "a"*49}, {"behavior_tag": "Bad tag"},
])
def test_validation(state, bad):
    with pytest.raises(RelayError):
        state[1].create_diff_annotation("a", **(BASE | bad))


def test_http_guards_and_delete(post, state):
    for suffix in ("", "/delete", "/submit-rework"):
        for headers in ({"Authorization": None}, {"Authorization": "Bearer wrong"}, {"Origin": None},
                        {"Origin": "https://other.invalid"}):
            assert post({}, suffix, **headers)[0] == 403
        assert post({"author": "override"}, suffix)[0] == 400
    assert post({"comment": "x"*65000})[0] == 413
    assert post(BASE, job="missing")[0] == 404
    for data in ({}, BASE | {"line": True}, BASE | {"path": "/etc/file"}):
        assert post(data)[0] == 400
    status, result = post(BASE)
    assert status == 200 and result["ok"]
    key = {"annotation_id": result["annotation"]["annotation_id"]}
    assert post(key, "/delete", "b")[0] == 404
    assert post(key, "/delete")[0] == 200
    assert not state[1].list_diff_annotations("a")
    assert post({}, "/submit-rework")[0] == 409


def test_mixed_review_and_projection(post, state):
    store, hub = state
    tid = hub.create_thread(title="Review", job_id="a", must_preserve=["keep API"])["thread_id"]
    secret = "ghp_" + "a"*40
    _, result = post(BASE | {"severity": "P3", "comment": "style only", "line_excerpt": secret})
    assert secret not in json.dumps(result)
    aid = result["annotation"]["annotation_id"]
    post(BASE | {"severity": "P2", "side": "old", "line": 2, "behavior_tag": "regression"})
    view = build_job_xray(store, hub, "a")
    assert [r["line"] for r in view["annotations"]] == [2, 4]
    assert secret not in json.dumps(view)
    status, data = post({"thread_id": tid, "summary": "password=hidden"}, "/submit-rework")
    assert status == 200 and data["submitted_count"] == 2
    blocking = "[P2] src/demo.py:2 (old) [tag:regression]: validate input"
    assert data["blocking_findings"] == [blocking]
    assert data["advisory_findings"] == ["[P3] src/demo.py:4 (new): style only"]
    assert blocking in data["rework_prompt"] and "keep API" in data["rework_prompt"]
    assert "style only" not in data["rework_prompt"]
    job = store.load_job("a")
    assert job["state"] == "changes_requested" and "hidden" not in str(job)
    assert job["last_review"]["reviewer"] == "workbench-xray"
    assert extract_blocking_findings(job["last_review"]["findings"]) == [blocking]
    assert hub.get_thread(tid)["state"] == "needs_revision"
    assert hub.list_external_reviews(job_id="a")[0]["review_id"] == data["review_id"]
    assert {r["submitted_review_id"] for r in hub.list_diff_annotations("a")} == {data["review_id"]}
    assert post({"annotation_id": aid}, "/delete")[0] == 409


def test_strict_selection_and_advisory_only(post, state):
    hub = state[1]
    a = hub.create_diff_annotation("a", severity="P3", **BASE)["annotation_id"]
    b = hub.create_diff_annotation("b", **BASE)["annotation_id"]
    hub.create_diff_annotation("a", **BASE)
    for ids in (None, [], [a, a], "all", [True], [a, b]):
        assert post({"annotation_ids": ids}, "/submit-rework")[0] in (400, 409)
    tid = hub.create_thread(title="other", job_id="b")["thread_id"]
    assert post({"thread_id": tid}, "/submit-rework")[0] == 400
    assert not hub.list_external_reviews()
    status, data = post({"annotation_ids": [a]}, "/submit-rework")
    assert status == 200 and data["submitted_count"] == 1
    assert data["blocking_findings"] == [] and data["rework_prompt"] == ""
    assert len(hub.list_diff_annotations("a", status="open")) == 1


@pytest.mark.parametrize("status", ["running", "accepted", "reverted", "cancelled"])
def test_no_partial_review(state, status):
    store, hub = state
    store.save_job({"job_id": "a", "state": status})
    hub.create_diff_annotation("a", **BASE)
    tid = hub.create_thread(title="untouched")["thread_id"]
    with pytest.raises(RelayError):
        action_annotations(store, hub, "a", SUBMIT, {"thread_id": tid})
    assert hub.get_thread(tid)["state"] == "open"
    assert not hub.list_external_reviews() and hub.list_diff_annotations("a", status="open")
    assert store.load_job("a")["state"] == status


def test_racing_submissions(state):
    store, hub = state
    hub.create_diff_annotation("a", **BASE)

    def submit(_):
        try:
            return action_annotations(store, hub, "a", SUBMIT, {})["submitted_count"]
        except RelayError as exc:
            assert exc.code in ("job_running", "annotation_conflict")
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(submit, range(2))) == 1
    assert len(hub.list_external_reviews()) == len(store.load_job("a")["external_reviews"]) == 1


def test_linked_job_and_event_rejected(state):
    store, hub = state
    hub.create_diff_annotation("a", **BASE)
    events = store.job_dir("a") / "events.jsonl"
    target = store.root / "outside"
    target.write_text("unchanged")
    try:
        events.symlink_to(target)
        (store.jobs_dir / "linked").symlink_to(store.job_dir("b"), target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create links")
    with pytest.raises(RelayError):
        action_annotations(store, hub, "a", SUBMIT, {})
    with pytest.raises(RelayError):
        action_annotations(store, hub, "linked", "annotations", BASE)
    assert target.read_text() == "unchanged" and not hub.list_external_reviews()
    assert hub.list_diff_annotations("a", status="open")
