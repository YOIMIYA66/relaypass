"""Loopback integration checks for the authenticated Hub projections and lifecycle actions."""

from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch
from urllib.parse import urlencode

import pytest

from relaypass.core import RelayError
from relaypass.store import JobStore
from relaypass.ui_api import compute_state_revision
from relaypass.ui_hub_api import prune_threads_action
from relaypass.ui_server import _WorkbenchServer, create_ui_server


@pytest.fixture
def server(tmp_path: Path) -> Iterator[_WorkbenchServer]:
    with create_ui_server(JobStore(tmp_path / "state")) as app:
        worker = threading.Thread(target=app.serve_forever, args=(0.02,), daemon=True)
        worker.start()
        try:
            yield app
        finally:
            app.shutdown()
            worker.join(timeout=3)


def request(
    server: _WorkbenchServer,
    path: str,
    data: dict[str, Any] | None = None,
    *,
    expected: int = 200,
    auth: bool = True,
    **extra: str,
) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "Origin": server.url, "Sec-Fetch-Site": "same-origin"}
    if auth:
        headers["Authorization"] = "Bearer " + server.token
    headers.update(extra)
    client = HTTPConnection(server.authority, timeout=5)
    try:
        method = "GET" if data is None else "POST"
        client.request(method, path, headers=headers, body=None if data is None else json.dumps(data))
        response = client.getresponse()
        result = json.loads(response.read())
        assert response.status == expected, result
        assert response.headers["Cache-Control"] == "no-store"
        return result
    finally:
        client.close()


def test_thread_search_recent_messages_and_artifact_preview(server: _WorkbenchServer, tmp_path: Path) -> None:
    hub = server.hub
    root = tmp_path / "project"
    root.mkdir()
    tid = hub.create_thread(title="review", cwd=str(root), must_preserve=["scope"])["thread_id"]
    hub.create_thread(title="Other")
    for body in ("First", "Needle", "Last"):
        hub.post_message(tid, sender="fixture", role="human", body=body, idempotency_key="hidden-" + body)
    hub.request_decision(tid, question="When?", requested_by="fixture")
    hub.request_approval(thread_id=tid, action="apply", summary="Patch", payload={"hidden": True})
    item = hub.put_artifact(tid, name="review.patch", content="a中bc", kind="patch")
    aid = item["artifact_id"]
    filters = urlencode({"query": "needle", "cwd": str(root), "state": "waiting_approval", "include_archived": 0, "limit": 1})
    view = request(server, "/api/threads?" + filters)
    assert view["repos"] == [{"name": "project", "path": str(root)}]
    (row,) = view["threads"]
    assert row["thread_id"] == tid and row["repo_name"] == "project"
    assert not row["archived"]
    assert row["messages_count"] == 3
    assert row["pending_decisions"] == row["pending_approvals"] == row["artifacts_count"] == 1
    detail = request(server, f"/api/threads/{tid}?messages_limit=2")
    assert detail["must_preserve"] == ["scope"]
    assert [m["body"] for m in detail["messages"]] == ["Needle", "Last"]
    assert tid in detail["wakeup_prompt"] and "cursor=3" in detail["wakeup_prompt"]
    assert detail["artifacts"][0]["artifact_id"] == aid
    assert "content" not in detail["artifacts"][0]
    assert detail["decisions"] and detail["approvals"] and "hidden" not in str(detail)
    page = request(server, f"/api/artifacts/{aid}?offset=1&max_chars=2")
    assert page["content"] == "中b" and page["truncated"] and page["next_offset"] == 3
    assert page["sha256_verified"] and page["sha256"] == item["sha256"]
    assert "storage_relpath" not in page


def test_redact_before_slicing_and_skip_binary_preview(server: _WorkbenchServer) -> None:
    hub = server.hub
    token = "ghp_" + "A" * 40
    tid = hub.create_thread(title=token, metadata={"ignored": token})["thread_id"]
    hub.post_message(tid, sender="fixture", role="human", body="api_key=private-value")
    aid = hub.put_artifact(tid, name="note", content=token)["artifact_id"]
    detail = request(server, f"/api/threads/{tid}")
    assert token not in str(detail) and "private-value" not in str(detail)
    page = request(server, f"/api/artifacts/{aid}?offset=4&max_chars=4")
    assert page["redacted"] and page["content"] != "AAAA"
    aid = hub.put_artifact(tid, name="raw", content="AAEC", encoding="base64")["artifact_id"]
    page = request(server, f"/api/artifacts/{aid}")
    assert page["sha256_verified"] and not page["preview_available"] and page["content"] == ""


def test_actions_and_security(server: _WorkbenchServer) -> None:
    tid = server.hub.create_thread(title="review")["thread_id"]
    route = f"/api/threads/{tid}"
    archive = route + "/archive"
    for path in (route, "/api/threads", "/api/artifacts/unknown", "/api/tunnel", "/api/inbox"):
        request(server, path, auth=False, expected=403)
        request(server, path, expected=403, **{"Sec-Fetch-Site": "cross-site"})
    data = {"archived": True}
    request(server, archive, data, auth=False, expected=403)
    request(server, archive, data, expected=403, **{"Sec-Fetch-Site": "same-site"})
    request(server, archive, data, expected=403, Host="wrong.invalid")
    request(server, archive, data, expected=403, Origin="https://wrong.invalid")
    request(server, archive, data, expected=415, **{"Content-Type": "text/plain"})
    request(server, archive, {"archived": 1}, expected=400)
    request(server, archive, {"archived": True, "extra": ""}, expected=400)
    request(server, route + "/state", {"state": "approved"}, expected=400)
    assert not server.hub.get_thread(tid)["archived"]
    assert request(server, archive, data)["archived"]
    assert request(server, "/api/threads")["threads"] == []
    assert request(server, "/api/threads?include_archived=1")["threads"][0]["archived"]
    assert not request(server, archive, {"archived": False})["archived"]
    for state in ("closed", "open"):
        assert request(server, route + "/state", {"state": state})["state"] == state


def test_reject_bad_queries(server: _WorkbenchServer) -> None:
    for path in (
        "threads?include_archived=true",
        "threads?limit=0",
        "threads?query=x&query=y",
        "threads?state=bad",
        "threads?query=%zz",
        "threads/id?messages_limit=-1",
        "artifacts/id?offset=-1",
        "artifacts/id?max_chars=100001",
        "tunnel?path=anything",
        "inbox?status=expired",
    ):
        request(server, "/api/" + path, expected=400)


def test_inbox_history(server: _WorkbenchServer) -> None:
    hub = server.hub
    tid = hub.create_thread(title="test")["thread_id"]
    did = hub.request_decision(tid, question="One?", requested_by="fixture")["decision_id"]
    hub.submit_decision(did, decision="Yes", decided_by="operator")
    for approve in (True, False):
        aid = hub.request_approval(action="apply", summary="Test")["approval_id"]
        hub.decide_approval(aid, approve=approve, decided_by="operator")
    hub.request_approval(action="apply", summary="New")
    assert [r["status"] for r in request(server, "/api/inbox")["inbox"]] == ["pending"]
    recent = request(server, "/api/inbox?status=resolved")["inbox"]
    assert {r["status"] for r in recent} == {"resolved", "approved", "rejected"}
    assert len(request(server, "/api/inbox?status=all")["inbox"]) == 4


def test_tunnel_no_setup_no_secrets(server: _WorkbenchServer, tmp_path: Path) -> None:
    d = server.store.root / "tunnel"
    assert not request(server, "/api/tunnel")["configured"] and not d.exists()
    d.mkdir()
    (d / "profile.json").write_text('{"key": "private-value"}', encoding="utf-8")
    (d / "projects.txt").write_text(str(tmp_path), encoding="utf-8")
    with patch("relaypass.tunnel._task", return_value="Ready"):
        view = request(server, "/api/tunnel")
        assert view["configured"] and view["roots_valid"]
        assert view["roots"] == [{"path": str(tmp_path.resolve()), "name": tmp_path.name, "exists": True}]
        assert "private-value" not in str(view)
        assert not view["ready"] and view["task"] == "Ready"
        try:
            (d / "health-url.txt").symlink_to(d / "profile.json")
        except OSError:
            return
        assert not request(server, "/api/tunnel")["configured"]


def test_revision_independent_of_timestamp_resolution(server: _WorkbenchServer) -> None:
    hub = server.hub
    with patch("relaypass.ui_api._stamp", return_value="fixed"):
        revisions = {compute_state_revision(server.store, hub)}
        tid = hub.create_thread(title="initial")["thread_id"]
        revisions.add(compute_state_revision(server.store, hub))
        hub.update_thread(tid, title="changed")
        revisions.add(compute_state_revision(server.store, hub))
        hub.post_message(tid, sender="fixture", role="human", body="message")
        revisions.add(compute_state_revision(server.store, hub))
        hub.put_artifact(tid, name="note", content="test")
        revisions.add(compute_state_revision(server.store, hub))
        assert len(revisions) == 5


def test_close_archive_and_prune_endpoints(server: _WorkbenchServer) -> None:
    from datetime import datetime, timedelta, timezone

    hub = server.hub
    t_one = hub.create_thread(title="one")["thread_id"]
    t_old = hub.create_thread(title="old")["thread_id"]
    t_busy = hub.create_thread(title="busy", job_id="job-active")["thread_id"]
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(timespec="microseconds")
    with hub._connect(write=True) as conn:
        conn.execute("UPDATE threads SET updated_at=? WHERE thread_id IN (?, ?)", (old_stamp, t_old, t_busy))

    res = request(server, f"/api/threads/{t_one}/close-archive", {})
    assert res["state"] == "closed" and res["archived"] is True
    request(server, f"/api/threads/{t_one}/close-archive", {"extra": 1}, expected=400)

    request(server, "/api/threads/prune", {"older_than_days": 7}, expected=403, auth=False)
    request(server, "/api/threads/prune", {"older_than_days": 7, "nope": True}, expected=400)
    request(server, "/api/threads/prune", {"older_than_days": True}, expected=400)

    with patch.object(server.store, "_read_active_unlocked", return_value={"job-active": {}}):
        preview = request(server, "/api/threads/prune", {"older_than_days": 7, "dry_run": True})
        assert preview["dry_run"] is True and preview["count"] == 1
        assert preview["threads"][0]["thread_id"] == t_old
        done = request(server, "/api/threads/prune", {"older_than_days": 7, "dry_run": False})
        assert done["dry_run"] is False and done["count"] == 1
    assert hub.get_thread(t_old)["archived"] is True and hub.get_thread(t_old)["state"] == "closed"
    assert hub.get_thread(t_busy)["archived"] is False


def test_prune_threads_action_holds_store_lock_and_excludes_live_slots(
    server: _WorkbenchServer, tmp_path: Path
) -> None:
    from datetime import datetime, timedelta, timezone

    hub = server.hub
    t_old = hub.create_thread(title="old")["thread_id"]
    t_busy = hub.create_thread(title="busy", job_id="job-live")["thread_id"]
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(timespec="microseconds")
    with hub._connect(write=True) as conn:
        conn.execute("UPDATE threads SET updated_at=? WHERE thread_id IN (?, ?)", (old_stamp, t_old, t_busy))
    repo = tmp_path / "repo"
    repo.mkdir()
    server.store.acquire_slot("job-live", cwd=repo, role="worker", allow_globs=["src/**"])
    try:
        real_prune = hub.prune_threads
        locked_during_prune: list[bool] = []

        def spy_prune(*args: Any, **kwargs: Any) -> dict[str, Any]:
            locked_during_prune.append(server.store.lock_path.exists())
            return real_prune(*args, **kwargs)

        with patch.object(hub, "prune_threads", side_effect=spy_prune):
            result = prune_threads_action(server.store, hub, {"older_than_days": 7, "dry_run": False})
    finally:
        server.store.release_slot("job-live")

    assert locked_during_prune == [True]
    assert result["count"] == 1
    assert hub.get_thread(t_old)["archived"] is True
    assert hub.get_thread(t_busy)["archived"] is False


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("failure", ["oserror", "relayerror", "corrupt_file"])
def test_prune_threads_action_fails_closed_on_active_slot_errors(
    server: _WorkbenchServer, monkeypatch: pytest.MonkeyPatch, failure: str, dry_run: bool
) -> None:
    from datetime import datetime, timedelta, timezone

    hub = server.hub
    tid = hub.create_thread(title="old", job_id="job-active")["thread_id"]
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(timespec="microseconds")
    with hub._connect(write=True) as conn:
        conn.execute("UPDATE threads SET updated_at=? WHERE thread_id=?", (old_stamp, tid))

    corrupt_payload = "{not json"
    if failure == "oserror":
        expected_code = "active_slots_unreadable"

        def unreadable() -> dict[str, Any]:
            raise OSError("active file unavailable")

        monkeypatch.setattr(server.store, "_read_active_unlocked", unreadable)
    elif failure == "relayerror":
        expected_code = "active_slots_corrupt"

        def corrupt() -> dict[str, Any]:
            raise RelayError("active_slots_corrupt", "boom")

        monkeypatch.setattr(server.store, "_read_active_unlocked", corrupt)
    else:
        expected_code = "active_slots_corrupt"
        server.store.active_path.write_text(corrupt_payload, encoding="utf-8")

    with pytest.raises(RelayError) as exc:
        prune_threads_action(server.store, hub, {"older_than_days": 7, "dry_run": dry_run, "close": True})
    assert exc.value.code == expected_code

    thread = hub.get_thread(tid)
    assert thread["archived"] is False
    assert thread["state"] != "closed"
    if failure == "corrupt_file":
        assert server.store.active_path.read_text(encoding="utf-8") == corrupt_payload
