"""End-to-end Hub deliverables and lifecycle on real SQLite WAL databases."""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from relaypass.cli import main
from relaypass.core import RelayError
from relaypass.hub_artifacts import PART_LIMIT
from relaypass.hub_store import HubStore, _SCHEMA
from relaypass.mcp_policy import McpPolicy
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore


@pytest.fixture
def hub(tmp_path: Path) -> HubStore:
    db = HubStore(tmp_path / "state")
    db.create_thread(title="First", thread_id="first", cwd=str(tmp_path))
    return db


def test_upgrade_existing_wal_database(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "hub.db")
    try:
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO threads VALUES ('a','Title','Goal',NULL,'open',NULL,'me','[]','{}','1','1')")
        db.execute("""INSERT INTO messages (message_id,thread_id,seq,sender,role,kind,body,artifact_refs_json,created_at)
                      VALUES ('msg','a',1,'me','human','message','old message','[]','1')""")
        db.commit()
        assert "archived" not in {r[1] for r in db.execute("PRAGMA table_info(threads)")}
    finally:
        db.close()
    for _ in range(2):
        upgraded = HubStore(tmp_path)
        row = upgraded.list_threads(query="OLD MESSAGE")[0]
        assert row["thread_id"] == "a" and row["archived"] is False and row["archived_at"] is None
        assert upgraded.get_thread("a")["messages_count"] == 1
        assert upgraded.list_artifacts("a") == []


def test_search_and_visibility(hub: HubStore, tmp_path: Path) -> None:
    hub.create_thread(title="Other")
    hub.post_message("first", sender="human", role="human", body="Literal A!%_ Straße")
    row = hub.update_thread("first", title="Switch", state="closed", goal="Pending signoff", archived=True)
    assert row["archived_at"] and row["state"] == "closed"
    assert hub.list_threads(query="switch") == []
    for term in ("sWiTcH", "signoff", "First", "A!%_", "STRASSE", tmp_path.name):
        rows = hub.list_threads(include_archived=True, query=term, state="closed")
        assert [r["thread_id"] for r in rows] == ["first"]
    assert not hub.list_threads(include_archived=True, query="A!%X")
    row = hub.update_thread("first", state="open", archived=False)
    assert row["archived_at"] is None and row["archived"] is False
    assert hub.list_threads(cwd=str(tmp_path / "unused" / ".."))[0]["state"] == "open"
    for bad in ({"state": "bogus"}, {"archived": 1}, {"title": " "}, {}):
        with pytest.raises(RelayError):
            hub.update_thread("first", **bad)


def test_unicode_and_integrity(hub: HubStore) -> None:
    text = "文档🌐\n" * 20000
    digest = hashlib.sha256(text.encode()).hexdigest()
    with pytest.raises(RelayError) as error:
        hub.put_artifact("first", name="review", content=text, expected_sha256="0" * 64)
    assert error.value.code == "artifact_hash_mismatch" and not hub.list_artifacts("first")
    saved = hub.put_artifact("first", name="docs/review.patch", content=text, kind="patch",
                             expected_sha256=digest, metadata={"label": "ok"})
    aid = saved["artifact_id"]
    meta, = hub.list_artifacts("first")
    assert meta["sha256"] == digest and "content" not in meta and "storage_relpath" not in meta
    assert hub.get_thread("first")["artifacts_count"] == 1
    page = hub.get_artifact(aid)
    assert page["sha256_verified"] and page["truncated"] and page["next_offset"] == 40000
    assert page["content"] + hub.get_artifact(aid, offset=40000)["content"] == text
    for args in ({"max_chars": 100001}, {"max_chars": 0}, {"offset": -1}, {"offset": True}):
        with pytest.raises(RelayError):
            hub.get_artifact(aid, **args)
    blob = hub.root / "hub_artifacts" / "first" / f"{aid}.blob"
    blob.write_bytes(b"x" * saved["size_bytes"])
    with pytest.raises(RelayError) as error:
        hub.get_artifact(aid, max_chars=1)
    assert error.value.code == "artifact_corrupt"


def test_exact_limit_multipart_and_retries(hub: HubStore) -> None:
    part = bytes(range(256)) * (PART_LIMIT // 256)
    content = base64.b64encode(part).decode()
    args = dict(name="sample.zip", kind="bundle", encoding="base64", content=content,
                expected_sha256=hashlib.sha256(part * 4).hexdigest(), total_parts=4, idempotency_key="upload")
    with pytest.raises(RelayError):
        hub.put_artifact("first", **args, part_index=1)
    for i in range(3):
        result = hub.put_artifact("first", **args, part_index=i)
        assert result["next_part_index"] == i + 1 and not result["complete"]
        assert HubStore(hub.root).put_artifact("first", **args, part_index=i) == result
        assert not hub.list_artifacts("first")
    with pytest.raises(RelayError):
        hub.put_artifact("first", **dict(args, content="YQ=="), part_index=3)
    result = hub.put_artifact("first", **args, part_index=3)
    assert result["complete"] and result["size_bytes"] == 2**21
    assert hub.put_artifact("first", **args, part_index=3) == result
    with pytest.raises(RelayError) as exc:
        hub.put_artifact("first", **dict(args, name="other"))
    assert exc.value.code == "idempotency_conflict"
    assert len(hub.list_artifacts("first")) == 1
    parts = []
    cursor = 0
    while True:
        page = hub.get_artifact(result["artifact_id"], offset=cursor, max_chars=99999)
        parts.append(page["content"])
        if not page["truncated"]:
            break
        cursor = page["next_offset"]
    assert base64.b64decode("".join(parts), validate=True) == part * 4


def test_caps_and_retry_race(hub: HubStore) -> None:
    args = dict(name="a", content="b" * PART_LIMIT, total_parts=5, idempotency_key="too-many")
    for index in range(4):
        hub.put_artifact("first", **args, part_index=index)
    with pytest.raises(RelayError):
        hub.put_artifact("first", **args, part_index=4)
    for values in (dict(content="x" * (PART_LIMIT + 1)), dict(content="%%%!", encoding="base64"),
                   dict(content="x", total_parts=2), dict(content="x", part_index=-1)):
        with pytest.raises(RelayError):
            hub.put_artifact("first", name="a", **values)
    assert not hub.list_artifacts("first")

    def send(_: int) -> str:
        return hub.put_artifact("first", name="one", content="abc", idempotency_key="retry")["artifact_id"]

    with ThreadPoolExecutor(4) as pool:
        assert len(set(pool.map(send, range(8)))) == 1


@pytest.mark.parametrize("name", ["../x", "a/../b", ".", "a//b", "a\\b", "/x", "C:x", "NUL", "x\x00", "x\r"])
def test_labels_are_never_paths(hub: HubStore, name: str) -> None:
    with pytest.raises(RelayError):
        hub.put_artifact("first", name=name, content="abc")


def _link(link: Path, path: Path) -> None:
    try:
        link.symlink_to(path, target_is_directory=path.is_dir())
    except OSError:
        pytest.skip("symlinks unavailable")


def test_linked_storage_and_export(hub: HubStore, tmp_path: Path) -> None:
    outside = tmp_path / "other"
    outside.mkdir()
    storage = hub.root / "hub_artifacts"
    _link(storage, outside)
    with pytest.raises(RelayError):
        hub.put_artifact("first", name="x", content="abc")
    storage.unlink()
    assert not list(outside.iterdir())
    aid = hub.put_artifact("first", name="x", content="abc")["artifact_id"]
    cli = ["hub", "artifact-get", aid, "--state-dir", str(hub.root), "--out"]
    linked = tmp_path / "linked"
    _link(linked, outside)
    assert main([*cli, str(linked / "target")]) == 1
    assert not list(outside.iterdir())
    target = outside / "target"
    assert main([*cli, str(target)]) == 0 and target.read_bytes() == b"abc"
    blob = storage / "first" / f"{aid}.blob"
    blob.unlink()
    _link(blob, target)
    with pytest.raises(RelayError) as exc:
        hub.get_artifact(aid)
    assert exc.value.code == "artifact_corrupt"


def test_mcp_policy_and_cli(hub: HubStore, capsys: pytest.CaptureFixture[str]) -> None:
    def call(tool, readonly=True, **args):
        server = RelaypassMcpServer(JobStore(hub.root), policy=McpPolicy(read_only=readonly))
        response = server.handle_message({"id": 1, "jsonrpc": "2.0", "method": "tools/call",
                                          "params": {"name": "relaypass_" + tool, "arguments": args}})
        return response["result"]

    args = dict(thread_id="first", name="file", content="hello")
    assert call("artifact_put", **args)["isError"]
    assert call("thread_update", thread_id="first", state="closed")["isError"]
    item = call("artifact_put", False, **args)["structuredContent"]
    assert call("artifact_list", thread_id="first")["structuredContent"]["count"] == 1
    assert call("artifact_get", artifact_id=item["artifact_id"])["structuredContent"]["content"] == "hello"
    marker = "sensitive-value"
    assert marker not in str(call("artifact_put", False, **dict(args, content=[marker])))
    assert call("thread_update", False, thread_id="first", goal="New")["structuredContent"]["goal"] == "New"

    def cli(*tokens):
        assert main(["hub", *tokens, "--state-dir", str(hub.root)]) == 0
        return json.loads(capsys.readouterr().out)

    assert cli("artifacts", "first")["count"] == 1
    assert cli("thread-close", "first")["state"] == "closed"
    assert cli("thread-archive", "first")["archived"]
    assert cli("threads", "--query", "new")["count"] == 0
    assert cli("threads", "--cwd", str(hub.root.parent), "--include-archived")["count"] == 1
    assert not cli("thread-archive", "first", "--unarchive")["archived"]


def test_staged_bytes_are_rechecked(hub: HubStore) -> None:
    args = dict(name="report", content="x", total_parts=2, idempotency_key="check")
    hub.put_artifact("first", **args)
    with hub._connect(write=True) as conn:
        conn.execute("UPDATE artifact_uploads SET staging=?", (b"y",))
    with pytest.raises(RelayError) as exc:
        hub.put_artifact("first", **args, part_index=1)
    assert exc.value.code == "artifact_corrupt"
    assert not hub.list_artifacts("first")


def test_do_not_follow_linked_database(hub: HubStore, tmp_path: Path) -> None:
    linked = tmp_path / "indirect"
    linked.mkdir()
    _link(linked / "hub.db", hub.db_path)
    with pytest.raises(RelayError) as exc:
        HubStore(linked)
    assert exc.value.code == "unsafe_path"


def test_thread_close_archive_and_prune(hub: HubStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from datetime import datetime, timedelta, timezone

    def age(tid: str, days: int) -> None:
        stamp = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="microseconds")
        with hub._connect(write=True) as conn:
            conn.execute("UPDATE threads SET updated_at=? WHERE thread_id=?", (stamp, tid))

    repo_a = tmp_path / "repo-a"
    repo_b = tmp_path / "repo-b"
    repo_a.mkdir()
    repo_b.mkdir()
    stale = hub.create_thread(title="stale", cwd=str(repo_a))["thread_id"]
    stale_b = hub.create_thread(title="stale-b", cwd=str(repo_b))["thread_id"]
    fresh = hub.create_thread(title="fresh", cwd=str(repo_a))["thread_id"]
    wait_dec = hub.create_thread(title="wait-dec", cwd=str(repo_a))["thread_id"]
    hub.request_decision(wait_dec, question="q?", requested_by="tester")
    wait_app = hub.create_thread(title="wait-app", cwd=str(repo_a))["thread_id"]
    hub.request_approval(thread_id=wait_app, action="apply", summary="s", payload={})
    active_job = hub.create_thread(title="active-job", cwd=str(repo_a), job_id="job-live")["thread_id"]
    bad_ts = hub.create_thread(title="bad-ts", cwd=str(repo_a))["thread_id"]
    for tid in (stale, stale_b, wait_dec, wait_app, active_job):
        age(tid, 10)
    age(fresh, 1)
    with hub._connect(write=True) as conn:
        conn.execute("UPDATE threads SET updated_at=? WHERE thread_id=?", ("not-a-timestamp", bad_ts))

    preview = hub.prune_threads(older_than_days=7, cwd=str(repo_a), dry_run=True, exclude_job_ids={"job-live"})
    assert preview["dry_run"] is True and preview["count"] == 1
    assert [t["thread_id"] for t in preview["threads"]] == [stale]
    assert hub.get_thread(stale)["archived"] is False and hub.get_thread(stale)["state"] == "open"

    kept = hub.prune_threads(older_than_days=7, cwd=str(repo_a), close=False, dry_run=False, exclude_job_ids={"job-live"})
    assert kept["count"] == 1
    assert hub.get_thread(stale)["archived"] is True and hub.get_thread(stale)["state"] == "open"
    assert hub.get_thread(wait_dec)["archived"] is False
    assert hub.get_thread(wait_app)["archived"] is False
    assert hub.get_thread(active_job)["archived"] is False
    assert hub.get_thread(fresh)["archived"] is False
    assert hub.get_thread(bad_ts)["archived"] is False

    for bad_kwargs in (
        {"older_than_days": 0},
        {"older_than_days": True},
        {"older_than_days": 3651},
        {"close": "yes"},
        {"dry_run": 1},
    ):
        with pytest.raises(RelayError):
            hub.prune_threads(**bad_kwargs)  # type: ignore[arg-type]

    def cli(*tokens: str) -> dict[str, object]:
        assert main(["hub", *tokens, "--state-dir", str(hub.root)]) == 0
        return json.loads(capsys.readouterr().out)

    dry = cli("thread-prune", "--older-than-days", "7", "--cwd", str(repo_b), "--dry-run")
    assert dry["count"] == 1
    done = cli("thread-prune", "--older-than-days", "7", "--cwd", str(repo_b))
    assert done["count"] == 1
    assert hub.get_thread(stale_b)["archived"] is True and hub.get_thread(stale_b)["state"] == "closed"

    one_click = cli("thread-close", fresh, "--archive")
    assert one_click["state"] == "closed" and one_click["archived"] is True
