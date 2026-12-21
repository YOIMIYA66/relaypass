"""Tests for the fail-closed MCP caller policy and the zero-dependency HTTP transport."""

from __future__ import annotations

import http.client
import io
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

from relaypass.core import RelayError
from relaypass.mcp_http import (
    McpHttpConfig,
    McpHttpServer,
    create_mcp_http_server,
    is_loopback_host,
    serve_http,
)
from relaypass.mcp_policy import (
    audit_mcp_policy,
    build_mcp_policy,
    canonicalize_under_roots,
    check_resource_policy,
    check_tool_policy,
    is_mutating_tool,
)
from relaypass.mcp_server import RelaypassMcpServer
from relaypass.store import JobStore

# --------------------------------------------------------------------------- helpers


def _expect_denied(func: Any, *args: Any, **kwargs: Any) -> RelayError:
    with pytest.raises(RelayError) as excinfo:
        func(*args, **kwargs)
    assert excinfo.value.code == "policy_denied"
    return excinfo.value


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _seed_job(
    store: JobStore,
    job_id: str,
    *,
    cwd: Path,
    source_cwd: Path | None = None,
    backend: str = "fake",
    role: str = "worker",
) -> dict[str, Any]:
    job = {
        "job_id": job_id,
        "state": "done",
        "cwd": str(cwd),
        "source_cwd": str(source_cwd) if source_cwd is not None else None,
        "backend": backend,
        "role": role,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    store.create_job(job)
    return job


def _seed_flow_checkpoint(
    store: JobStore,
    flow_id: str,
    *,
    cwd: str | None,
    raw: str | None = None,
    **extra: Any,
) -> None:
    path = store.root / "flows" / flow_id / "flow.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
        return
    record: dict[str, Any] = {
        "flow_id": flow_id,
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "completed_stages": {},
        **extra,
    }
    if cwd is not None:
        record["cwd"] = cwd
    path.write_text(json.dumps(record), encoding="utf-8")


def _tool_result(server: RelaypassMcpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle_message({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    })
    assert response is not None and "error" not in response
    return response["result"]


@pytest.fixture()
def workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "inside"
    inside.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return root, inside, outside


# ---------------------------------------------------------------------- policy: roots


def test_canonicalize_permits_in_root_and_rejects_traversal(workspace: tuple[Path, Path, Path]) -> None:
    root, inside, outside = workspace
    assert canonicalize_under_roots(inside, (root,)) == inside.resolve()
    _expect_denied(canonicalize_under_roots, outside, (root,))
    traversal = str(inside / ".." / ".." / "outside")
    _expect_denied(canonicalize_under_roots, traversal, (root,))


def test_canonicalize_missing_leaf_and_unrestricted(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    missing = root / "new" / "file.txt"
    _expect_denied(canonicalize_under_roots, missing, (root,))
    assert canonicalize_under_roots(missing, (root,), allow_missing_leaf=True) == missing.resolve()
    unrestricted = tmp_path / "anything"
    assert canonicalize_under_roots(unrestricted, ()) == unrestricted.resolve()


def test_canonicalize_rejects_symlink_escape(workspace: tuple[Path, Path, Path]) -> None:
    root, _inside, outside = workspace
    link = root / "link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform")
    _expect_denied(canonicalize_under_roots, link / "file.txt", (root,), allow_missing_leaf=True)


def test_tool_policy_checks_paths_and_jobs(tmp_path: Path, workspace: tuple[Path, Path, Path]) -> None:
    root, inside, outside = workspace
    policy = build_mcp_policy(allowed_roots=[root])
    store = _store(tmp_path)
    spec = root / "flow.toml"
    spec.write_text(
        '[agents.a]\nbackend = "fake"\n\n[[steps]]\nid = "s1"\nkind = "run"\nagent = "a"\nprompt = "work"\n',
        encoding="utf-8",
    )

    check_tool_policy(policy, store, "relaypass_flow_run", {"cwd": str(inside), "spec_path": str(spec)})
    _expect_denied(check_tool_policy, policy, store, "relaypass_flow_run", {"cwd": str(outside), "spec_path": str(spec)})

    _seed_job(store, "job-inside", cwd=inside)
    _seed_job(store, "job-outside", cwd=outside)
    check_tool_policy(policy, store, "relaypass_status", {"job_id": "job-inside"})
    _expect_denied(check_tool_policy, policy, store, "relaypass_status", {"job_id": "job-outside"})
    _expect_denied(
        check_tool_policy,
        policy,
        store,
        "relaypass_apply",
        {"job_ids": ["job-inside", "job-outside"], "check_overlaps": True},
    )


def test_resource_policy_checks_job_roots(tmp_path: Path, workspace: tuple[Path, Path, Path]) -> None:
    root, inside, outside = workspace
    policy = build_mcp_policy(allowed_roots=[root])
    store = _store(tmp_path)
    _seed_job(store, "job-inside", cwd=inside)
    _seed_job(store, "job-outside", cwd=outside)
    check_resource_policy(policy, store, "relaypass://job/job-inside")
    check_resource_policy(policy, store, "relaypass://job/job-inside/report")
    _expect_denied(check_resource_policy, policy, store, "relaypass://job/job-outside")
    _expect_denied(check_resource_policy, policy, store, "relaypass://job/job-outside/report")


def test_flow_resource_policy_isolates_projects_sharing_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    root_a = tmp_path / "project-a"
    root_b = tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    _seed_flow_checkpoint(store, "flow-a", cwd=str(root_a))
    _seed_flow_checkpoint(store, "flow-b", cwd=str(root_b))
    _seed_flow_checkpoint(store, "flow-missing-cwd", cwd=None)
    _seed_flow_checkpoint(store, "flow-corrupt", cwd=None, raw="{not json")
    policy = build_mcp_policy(allowed_roots=[root_a])
    server = RelaypassMcpServer(store, policy=policy)

    listed = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    assert listed is not None
    uris = [resource["uri"] for resource in listed["result"]["resources"]]
    assert uris == ["relaypass://flow/flow-a"]

    allowed = server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "relaypass://flow/flow-a"}}
    )
    assert allowed is not None and "error" not in allowed
    checkpoint = json.loads(allowed["result"]["contents"][0]["text"])
    assert checkpoint["flow_id"] == "flow-a"

    for uri in ("relaypass://flow/flow-b", "relaypass://flow/flow-missing-cwd", "relaypass://flow/flow-corrupt"):
        denied = server.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}}
        )
        assert denied is not None
        assert denied["error"]["code"] == -32602
        assert denied["error"]["data"]["code"] == "policy_denied"

    _expect_denied(check_resource_policy, policy, store, "https://example.invalid/flow/flow-a")
    _expect_denied(check_resource_policy, policy, store, "relaypass://flow/../bad")


def test_flow_resource_policy_validates_managed_worktree_provenance(tmp_path: Path) -> None:
    store = _store(tmp_path)
    root_a = tmp_path / "project-a"
    root_b = tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    wt_a = store.root / "flows" / "flow-shared-a" / "worktree"
    wt_b = store.root / "flows" / "flow-shared-b" / "worktree"
    steps_a = {"s1": {"raw": {"cwd": str(store.root / "worktrees" / "job-1"), "source_cwd": str(root_a)}}}
    _seed_flow_checkpoint(
        store,
        "flow-shared-a",
        cwd=str(wt_a),
        source_cwd=str(root_a),
        shared_worktree=True,
        shared_worktree_path=str(wt_a),
        completed_stages=steps_a,
    )
    _seed_flow_checkpoint(
        store,
        "flow-shared-b",
        cwd=str(wt_b),
        source_cwd=str(root_b),
        shared_worktree=True,
        shared_worktree_path=str(wt_b),
    )
    policy = build_mcp_policy(allowed_roots=[root_a])
    check_resource_policy(policy, store, "relaypass://flow/flow-shared-a")
    _expect_denied(check_resource_policy, policy, store, "relaypass://flow/flow-shared-b")
    _seed_flow_checkpoint(store, "flow-managed-no-source", cwd=str(store.root / "flows" / "flow-managed-no-source" / "worktree"))
    _expect_denied(check_resource_policy, policy, store, "relaypass://flow/flow-managed-no-source")


# ---------------------------------------------------------------- policy: backends


def test_allowed_backends_case_insensitive(tmp_path: Path) -> None:
    policy = build_mcp_policy(allowed_backends=["Claude", "  openai  "])
    assert policy.allowed_backends == frozenset({"claude", "openai"})
    store = _store(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()

    check_tool_policy(policy, store, "relaypass_start", {"cwd": str(cwd), "backend": "CLAUDE", "brief": "x"})
    check_tool_policy(
        policy, store, "relaypass_cycle", {"cwd": str(cwd), "backend": "openai", "reviewer_backend": "claude"}
    )
    check_tool_policy(policy, store, "relaypass_probe", {"backends": ["claude", "OpenAI"]})

    _expect_denied(
        check_tool_policy, policy, store, "relaypass_start", {"cwd": str(cwd), "backend": "gemini", "brief": "x"}
    )
    _expect_denied(
        check_tool_policy,
        policy,
        store,
        "relaypass_cycle",
        {"cwd": str(cwd), "backend": "claude", "reviewer_backend": "gemini"},
    )
    _expect_denied(check_tool_policy, policy, store, "relaypass_probe", {"backends": ["gemini"]})
    _expect_denied(check_tool_policy, policy, store, "relaypass_review", {"job_id": "job-1", "backend": "gemini"})
    _expect_denied(
        check_tool_policy,
        policy,
        store,
        "relaypass_dispatch",
        {"tool": "relaypass_start", "arguments": {"backend": "gemini", "cwd": str(cwd), "brief": "x"}},
    )


# ------------------------------------------------------------ policy: worktree mode


def test_require_worktree(tmp_path: Path) -> None:
    policy = build_mcp_policy(require_worktree=True)
    store = _store(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    base = {"cwd": str(cwd), "backend": "fake", "brief": "x"}

    _expect_denied(check_tool_policy, policy, store, "relaypass_start", dict(base, worktree=False))
    _expect_denied(
        check_tool_policy, policy, store, "relaypass_start", dict(base, worktree=False, worktree_mode="auto")
    )
    check_tool_policy(policy, store, "relaypass_start", dict(base, worktree=True))
    check_tool_policy(policy, store, "relaypass_start", dict(base, worktree=False, worktree_mode="always"))
    check_tool_policy(policy, store, "relaypass_start", dict(base, role="readonly", worktree=False))

    cycle = {"cwd": str(cwd), "backend": "fake", "brief": "x"}
    _expect_denied(check_tool_policy, policy, store, "relaypass_cycle", dict(cycle, worktree=False))
    check_tool_policy(policy, store, "relaypass_cycle", dict(cycle, worktree=True))
    _expect_denied(
        check_tool_policy,
        policy,
        store,
        "relaypass_dispatch",
        {"tool": "relaypass_cycle", "arguments": dict(cycle, worktree=False)},
    )


# --------------------------------------------------------------- policy: read-only


def test_is_mutating_tool_classification() -> None:
    assert not is_mutating_tool("relaypass_jobs", {})
    assert not is_mutating_tool("relaypass_status", {"job_id": "j"})
    assert not is_mutating_tool("relaypass_start", {"role": "readonly"})
    assert is_mutating_tool("relaypass_start", {"role": "worker"})
    assert not is_mutating_tool("relaypass_apply", {"check": True})
    assert not is_mutating_tool("relaypass_apply", {"check_overlaps": True})
    assert is_mutating_tool("relaypass_apply", {})
    assert not is_mutating_tool("relaypass_flow_run", {"dry_run": True})
    assert is_mutating_tool("relaypass_flow_run", {})
    assert not is_mutating_tool("relaypass_review", {"job_id": "j"})
    assert is_mutating_tool("relaypass_unknown", {})
    assert is_mutating_tool("relaypass_dispatch", {"tool": "relaypass_start", "arguments": {"role": "worker"}})
    assert not is_mutating_tool("relaypass_dispatch", {"tool": "relaypass_jobs", "arguments": {}})
    assert is_mutating_tool("relaypass_dispatch", {"tool": "relaypass_unknown"})
    assert is_mutating_tool("relaypass_dispatch", {})


def test_read_only_policy(tmp_path: Path) -> None:
    policy = build_mcp_policy(read_only=True)
    store = _store(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    base = {"cwd": str(cwd), "backend": "fake", "brief": "x"}

    check_tool_policy(policy, store, "relaypass_jobs", {"limit": 5})
    check_tool_policy(policy, store, "relaypass_apply", {"job_id": "j", "check": True})
    check_tool_policy(policy, store, "relaypass_flow_run", {"dry_run": True, "cwd": str(cwd), "spec_path": str(cwd)})
    check_tool_policy(policy, store, "relaypass_start", dict(base, role="readonly"))
    check_tool_policy(policy, store, "relaypass_dispatch", {"tool": "relaypass_jobs", "arguments": {}})

    _expect_denied(check_tool_policy, policy, store, "relaypass_start", base)
    _expect_denied(
        check_tool_policy,
        policy,
        store,
        "relaypass_dispatch",
        {"tool": "relaypass_start", "arguments": base},
    )


# --------------------------------------------------------- policy: verify commands


def test_disable_verify_cmds(tmp_path: Path) -> None:
    policy = build_mcp_policy(disable_verify_cmds=True)
    store = _store(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    base = {"cwd": str(cwd), "backend": "fake", "brief": "x"}
    check_tool_policy(policy, store, "relaypass_start", dict(base, verify_cmds=[]))
    _expect_denied(check_tool_policy, policy, store, "relaypass_start", dict(base, verify_cmds=["pytest"]))


def test_verify_cmd_allowlist(tmp_path: Path) -> None:
    policy = build_mcp_policy(verify_cmd_allowlist=["pytest", "ruff check"])
    store = _store(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    base = {"cwd": str(cwd), "backend": "fake", "brief": "x"}

    for commands in (["pytest"], ["pytest -q"], ["ruff check relaypass"]):
        check_tool_policy(policy, store, "relaypass_start", dict(base, verify_cmds=commands))
    for commands in (["pytest-q"], ["npm test"], ["ruff checkx"], ["pytest -q && rm -rf /"], ["pytest; whoami"]):
        _expect_denied(check_tool_policy, policy, store, "relaypass_start", dict(base, verify_cmds=commands))


# --------------------------------------------------- policy: resolved flow agents


_CYCLE_FLOW = (
    '[agents.worker]\nbackend = "fake"\n{worker_extra}\n'
    '[agents.reviewer]\nbackend = "{reviewer_backend}"\nrole = "readonly"\n'
    '[[steps]]\nid = "s1"\nkind = "cycle"\nagent = "worker"\nreviewer = "reviewer"\nprompt = "go"\n'
)


def _write_cycle_flow(
    path: Path,
    *,
    worker_extra: str = "",
    reviewer_backend: str = "fake",
    flow_extra: str = "",
) -> Path:
    prefix = f"[flow]\n{flow_extra}\n" if flow_extra else ""
    path.write_text(
        prefix + _CYCLE_FLOW.format(worker_extra=worker_extra, reviewer_backend=reviewer_backend),
        encoding="utf-8",
    )
    return path


def _install_swapping_flow_loader(
    monkeypatch: pytest.MonkeyPatch, spec_path: Path, loads: list[Path]
) -> None:
    from relaypass import flow_spec as flow_spec_module

    original = flow_spec_module.load_flow_spec

    def counting_load(path, *, config_cwd=None, config_path=None):
        loads.append(path)
        spec = original(path, config_cwd=config_cwd, config_path=config_path)
        if len(loads) == 1:
            _write_cycle_flow(spec_path, worker_extra="worktree = false")
        return spec

    monkeypatch.setattr("relaypass.mcp_policy.load_flow_spec", counting_load)
    monkeypatch.setattr("relaypass.mcp_tools.load_flow_spec", counting_load)


def test_flow_run_cache_prevents_toctou_between_policy_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _store(tmp_path)
    captured: list[Any] = []
    monkeypatch.setattr(
        "relaypass.mcp_tools.run_flow_spec", lambda spec, **kwargs: captured.append(spec) or {"ok": True}
    )
    spec_path = _write_cycle_flow(repo / "flow.toml", worker_extra="worktree = true")
    loads: list[Path] = []
    _install_swapping_flow_loader(monkeypatch, spec_path, loads)
    policy = build_mcp_policy(allowed_roots=[repo], require_worktree=True)
    server = RelaypassMcpServer(store, policy=policy)

    result = _tool_result(server, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(spec_path)})

    assert result["isError"] is False and result["structuredContent"] == {"ok": True}
    assert len(loads) == 1
    assert len(captured) == 1 and captured[0].agents["worker"].worktree is True


def test_async_flow_dispatch_reuses_policy_checked_spec_without_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _store(tmp_path)
    captured: list[Any] = []
    monkeypatch.setattr(
        "relaypass.mcp_tools.run_flow_spec", lambda spec, **kwargs: captured.append(spec) or {"ok": True}
    )
    spec_path = _write_cycle_flow(repo / "flow.toml", worker_extra="worktree = true")
    loads: list[Path] = []
    _install_swapping_flow_loader(monkeypatch, spec_path, loads)
    policy = build_mcp_policy(allowed_roots=[repo], require_worktree=True)
    server = RelaypassMcpServer(store, policy=policy)

    dispatched = _tool_result(
        server,
        "relaypass_dispatch",
        {"tool": "relaypass_flow_run", "arguments": {"cwd": str(repo), "spec_path": str(spec_path)}},
    )
    assert dispatched["isError"] is False
    task_id = dispatched["structuredContent"]["task_id"]
    deadline = time.monotonic() + 5.0
    while True:
        payload = _tool_result(server, "relaypass_poll", {"task_id": task_id})["structuredContent"]
        if payload["done"]:
            break
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert payload["status"] == "completed"
    assert len(loads) == 1
    assert len(captured) == 1 and captured[0].agents["worker"].worktree is True


def test_flow_run_require_worktree_applies_to_resolved_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _store(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr("relaypass.mcp_tools.run_flow_spec", lambda *a, **k: calls.append("run") or {"ok": True})
    policy = build_mcp_policy(allowed_roots=[repo], require_worktree=True)
    server = RelaypassMcpServer(store, policy=policy)

    loose = _write_cycle_flow(repo / "loose.toml", worker_extra="worktree = false")
    args = {"cwd": str(repo), "spec_path": str(loose)}
    result = _tool_result(server, "relaypass_flow_run", args)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "policy_denied"
    dispatched = _tool_result(server, "relaypass_dispatch", {"tool": "relaypass_flow_run", "arguments": args})
    assert dispatched["isError"] is True
    assert json.loads(dispatched["content"][0]["text"])["error"]["code"] == "policy_denied"
    assert calls == []

    isolated = _write_cycle_flow(repo / "isolated.toml", worker_extra="worktree = true")
    check_tool_policy(policy, store, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(isolated)})
    shared = _write_cycle_flow(
        repo / "shared.toml", worker_extra="worktree = false", flow_extra="shared_worktree = true"
    )
    check_tool_policy(policy, store, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(shared)})


def test_flow_run_policy_checks_allowed_backends_for_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _store(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr("relaypass.mcp_tools.run_flow_spec", lambda *a, **k: calls.append("run") or {"ok": True})
    policy = build_mcp_policy(allowed_roots=[repo], allowed_backends=["fake"])
    server = RelaypassMcpServer(store, policy=policy)

    flow = _write_cycle_flow(repo / "flow.toml", reviewer_backend="gemini")
    args = {"cwd": str(repo), "spec_path": str(flow)}
    result = _tool_result(server, "relaypass_flow_run", args)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "policy_denied"
    dispatched = _tool_result(server, "relaypass_dispatch", {"tool": "relaypass_flow_run", "arguments": args})
    assert dispatched["isError"] is True
    assert json.loads(dispatched["content"][0]["text"])["error"]["code"] == "policy_denied"
    assert calls == []

    allowed = _write_cycle_flow(repo / "allowed.toml", reviewer_backend="fake")
    check_tool_policy(policy, store, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(allowed)})


def test_flow_run_policy_checks_verify_cmds_explicit_and_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_config = tmp_path / "global.toml"
    global_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_CONFIG", str(global_config))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".relaypass.toml").write_text(
        '[profiles.coder]\nbackend = "fake"\nverify_cmds = ["npm test"]\n', encoding="utf-8"
    )
    store = _store(tmp_path)
    inherited = repo / "inherited.toml"
    inherited.write_text(
        '[agents.worker]\nprofile = "coder"\n\n[[steps]]\nid = "s1"\nkind = "run"\nagent = "worker"\nprompt = "go"\n',
        encoding="utf-8",
    )
    explicit = repo / "explicit.toml"
    explicit.write_text(
        '[agents.worker]\nbackend = "fake"\nverify_cmds = ["pytest -q"]\n\n'
        '[[steps]]\nid = "s1"\nkind = "run"\nagent = "worker"\nprompt = "go"\n',
        encoding="utf-8",
    )
    inherited_args = {"cwd": str(repo), "spec_path": str(inherited)}
    explicit_args = {"cwd": str(repo), "spec_path": str(explicit)}

    _expect_denied(
        check_tool_policy, build_mcp_policy(disable_verify_cmds=True), store, "relaypass_flow_run", inherited_args
    )
    _expect_denied(
        check_tool_policy,
        build_mcp_policy(verify_cmd_allowlist=["pytest"]),
        store,
        "relaypass_flow_run",
        inherited_args,
    )
    check_tool_policy(
        build_mcp_policy(verify_cmd_allowlist=["npm test"]), store, "relaypass_flow_run", inherited_args
    )
    _expect_denied(
        check_tool_policy, build_mcp_policy(disable_verify_cmds=True), store, "relaypass_flow_run", explicit_args
    )
    _expect_denied(
        check_tool_policy,
        build_mcp_policy(verify_cmd_allowlist=["ruff check"]),
        store,
        "relaypass_flow_run",
        explicit_args,
    )
    check_tool_policy(
        build_mcp_policy(verify_cmd_allowlist=["pytest"]), store, "relaypass_flow_run", explicit_args
    )

    calls: list[str] = []
    monkeypatch.setattr("relaypass.mcp_tools.run_flow_spec", lambda *a, **k: calls.append("run") or {"ok": True})
    server = RelaypassMcpServer(store, policy=build_mcp_policy(disable_verify_cmds=True))
    result = _tool_result(server, "relaypass_flow_run", inherited_args)
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["error"]["code"] == "policy_denied"
    assert calls == []


def test_flow_run_require_approval_pauses_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _store(tmp_path)
    calls: list[str] = []
    monkeypatch.setattr("relaypass.mcp_tools.run_flow_spec", lambda *a, **k: calls.append("run") or {"ok": True})
    policy = build_mcp_policy(allowed_roots=[repo], require_approval=True)
    server = RelaypassMcpServer(store, policy=policy)

    loose = _write_cycle_flow(repo / "loose.toml")
    loose_args = {"cwd": str(repo), "spec_path": str(loose)}
    result = _tool_result(server, "relaypass_flow_run", loose_args)
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"])
    assert payload["status"] == "waiting_approval"
    assert payload["approval"]["action"] == "non_worktree_write"
    dispatched = _tool_result(server, "relaypass_dispatch", {"tool": "relaypass_flow_run", "arguments": loose_args})
    assert dispatched["isError"] is False
    assert json.loads(dispatched["content"][0]["text"])["status"] == "waiting_approval"
    assert calls == []

    verify = _write_cycle_flow(repo / "verify.toml", worker_extra='worktree = true\nverify_cmds = ["pytest"]')
    verify_payload = json.loads(
        _tool_result(server, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(verify)})["content"][0]["text"]
    )
    assert verify_payload["status"] == "waiting_approval"
    assert verify_payload["approval"]["action"] == "unapproved_verify_cmds"
    assert calls == []

    clean = _write_cycle_flow(repo / "clean.toml", worker_extra="worktree = true")
    clean_result = _tool_result(server, "relaypass_flow_run", {"cwd": str(repo), "spec_path": str(clean)})
    assert clean_result["isError"] is False
    assert clean_result["structuredContent"] == {"ok": True}
    assert calls == ["run"]


# ------------------------------------------------------------- policy: audit report


def test_audit_mcp_policy(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()

    strict = build_mcp_policy(allowed_roots=[root], disable_verify_cmds=True)
    report = audit_mcp_policy(strict, transport="http", host="127.0.0.1", allow_no_auth=False)
    assert report["status"] == "pass"
    assert report["policy"]["allowed_roots"] == [str(root.resolve())]
    assert all(check["status"] == "pass" for check in report["checks"])

    warned = audit_mcp_policy(build_mcp_policy(), transport="http", host="127.0.0.1")
    assert warned["status"] == "warn"
    statuses = {check["name"]: check["status"] for check in warned["checks"]}
    assert statuses["allowed_roots"] == "warn"
    assert statuses["verify_cmds"] == "warn"

    failed = audit_mcp_policy(strict, transport="http", host="0.0.0.0", allow_no_auth=True)
    assert failed["status"] == "fail"
    assert any(c["name"] == "auth" and c["status"] == "fail" for c in failed["checks"])

    stdio = audit_mcp_policy(build_mcp_policy(), transport="stdio", host="127.0.0.1")
    assert {c["name"]: c["status"] for c in stdio["checks"]}["allowed_roots"] == "pass"


def test_is_loopback_host() -> None:
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("::1")
    assert is_loopback_host("localhost")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("example.com")


# ----------------------------------------------------------------------- HTTP helpers


@contextmanager
def _running(tmp_path: Path, **kwargs: Any) -> Iterator[McpHttpServer]:
    store = kwargs.pop("store", None) or JobStore(tmp_path / "state")
    config = McpHttpConfig(host="127.0.0.1", port=0, **kwargs)
    server = create_mcp_http_server(RelaypassMcpServer(store=store), config)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.close()


def _request(
    server: McpHttpServer,
    method: str,
    path: str,
    *,
    body: Any = None,
    headers: dict[str, str] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    sent_headers = dict(headers or {})
    if token is not None:
        sent_headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if body is not None:
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode("utf-8")
        sent_headers.setdefault("Content-Type", "application/json")
    connection.request(method, path, body=data, headers=sent_headers)
    response = connection.getresponse()
    payload = response.read()
    result = {
        "status": response.status,
        "headers": {key.lower(): value for key, value in response.getheaders()},
        "body": payload,
    }
    connection.close()
    return result


def _init_body(request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test"}},
    }


def _parse_sse(payload: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in payload.decode("utf-8").split("\n\n"):
        data_lines = [line[len("data: "):] for line in block.splitlines() if line.startswith("data: ")]
        if data_lines:
            events.append(json.loads("\n".join(data_lines)))
    return events


# -------------------------------------------------------------------- HTTP: surfaces


def test_health_endpoint(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        result = _request(server, "GET", "/health")
    assert result["status"] == 200
    assert json.loads(result["body"]) == {"status": "ok", "transport": "streamable-http"}


def test_bearer_auth_required(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        assert server.token_generated is True
        assert server.bearer_token
        assert _request(server, "POST", server.path, body=_init_body(), token=server.bearer_token)["status"] == 200
        missing = _request(server, "POST", server.path, body=_init_body())
        assert missing["status"] == 401
        assert missing["headers"].get("www-authenticate") == "Bearer"
        assert _request(server, "POST", server.path, body=_init_body(), token="wrong")["status"] == 401


def test_allow_no_auth_loopback(tmp_path: Path) -> None:
    with _running(tmp_path, allow_no_auth=True) as server:
        assert server.bearer_token is None
        assert server.token_generated is False
        assert _request(server, "POST", server.path, body=_init_body())["status"] == 200


def test_allow_no_auth_rejected_on_public_host(tmp_path: Path) -> None:
    config = McpHttpConfig(host="0.0.0.0", port=0, allow_no_auth=True)
    server = RelaypassMcpServer(store=JobStore(tmp_path / "state"))
    with pytest.raises(RelayError) as excinfo:
        create_mcp_http_server(server, config)
    assert excinfo.value.code == "unsafe_config"


def test_origin_header_rules(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        token = server.bearer_token
        loopback = _request(
            server, "POST", server.path, body=_init_body(), headers={"Origin": "http://localhost:3000"}, token=token
        )
        assert loopback["status"] == 200
        ipv4 = _request(
            server, "POST", server.path, body=_init_body(), headers={"Origin": "http://127.0.0.1"}, token=token
        )
        assert ipv4["status"] == 200
        external = _request(
            server, "POST", server.path, body=_init_body(), headers={"Origin": "http://evil.example.com"}, token=token
        )
        assert external["status"] == 403


def test_origin_allowlist(tmp_path: Path) -> None:
    with _running(tmp_path, allowed_origins=("https://trusted.example.com",)) as server:
        result = _request(
            server,
            "POST",
            server.path,
            body=_init_body(),
            headers={"Origin": "https://trusted.example.com"},
            token=server.bearer_token,
        )
    assert result["status"] == 200


# --------------------------------------------------------------- HTTP: JSON-RPC flow


def test_session_lifecycle(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        token = server.bearer_token
        init = _request(server, "POST", server.path, body=_init_body(), token=token)
        session_id = init["headers"].get("mcp-session-id")
        assert init["status"] == 200
        assert session_id

        listing = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers={"Mcp-Session-Id": session_id},
            token=token,
        )
        assert listing["status"] == 200
        assert json.loads(listing["body"])["result"]["tools"]

        unknown = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            headers={"Mcp-Session-Id": "does-not-exist"},
            token=token,
        )
        assert unknown["status"] == 404

        deleted = _request(server, "DELETE", server.path, headers={"Mcp-Session-Id": session_id}, token=token)
        assert deleted["status"] == 204

        reused = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
            headers={"Mcp-Session-Id": session_id},
            token=token,
        )
        assert reused["status"] == 404


def test_notification_returns_202(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        token = server.bearer_token
        init = _request(server, "POST", server.path, body=_init_body(), token=token)
        session_id = init["headers"].get("mcp-session-id")
        result = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": session_id},
            token=token,
        )
    assert result["status"] == 202
    assert result["body"] == b""


def test_invalid_initialize_does_not_allocate_session(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        token = server.bearer_token
        before = len(server._sessions)
        bad_params = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": ["bad"]},
            token=token,
        )
        assert bad_params["status"] == 200
        assert "mcp-session-id" not in bad_params["headers"]
        assert json.loads(bad_params["body"])["error"]["code"] == -32602
        assert len(server._sessions) == before

        bad_rpc = _request(
            server,
            "POST",
            server.path,
            body={"jsonrpc": "1.0", "id": 2, "method": "initialize", "params": {}},
            token=token,
        )
        assert bad_rpc["status"] == 200
        assert "mcp-session-id" not in bad_rpc["headers"]
        assert json.loads(bad_rpc["body"])["error"]["code"] == -32600
        assert len(server._sessions) == before

        good = _request(server, "POST", server.path, body=_init_body(3), token=token)
        assert good["status"] == 200
        assert good["headers"].get("mcp-session-id")
        assert len(server._sessions) == before + 1


def test_tools_call_json(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        body = {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "relaypass_jobs", "arguments": {"limit": 1}},
        }
        result = _request(
            server, "POST", server.path, body=body, headers={"Accept": "application/json"}, token=server.bearer_token
        )
    assert result["status"] == 200
    payload = json.loads(result["body"])
    assert payload["id"] == 10
    assert "result" in payload


def test_tools_call_streams_sse_progress(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        body = {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "relaypass_jobs",
                "arguments": {"limit": 1},
                "_meta": {"progressToken": "tok-1"},
            },
        }
        result = _request(
            server,
            "POST",
            server.path,
            body=body,
            headers={"Accept": "text/event-stream"},
            token=server.bearer_token,
        )
    assert result["status"] == 200
    assert result["headers"]["content-type"].startswith("text/event-stream")
    events = _parse_sse(result["body"])
    assert any(event.get("method") == "notifications/progress" for event in events)
    final = events[-1]
    assert final["id"] == 11
    assert "result" in final


# ------------------------------------------------------------------ HTTP: rejections


def test_oversized_body_rejected(tmp_path: Path) -> None:
    with _running(tmp_path, max_body_bytes=64) as server:
        connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        connection.putrequest("POST", server.path)
        connection.putheader("Authorization", f"Bearer {server.bearer_token}")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(10_000_000))
        connection.endheaders()
        response = connection.getresponse()
        status = response.status
        response.read()
        connection.close()
    assert status == 413


def test_non_json_content_type_rejected(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        result = _request(
            server,
            "POST",
            server.path,
            body=b"{}",
            headers={"Content-Type": "text/plain"},
            token=server.bearer_token,
        )
    assert result["status"] == 415


def test_invalid_json_returns_parse_error(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        result = _request(
            server,
            "POST",
            server.path,
            body=b"{not json",
            headers={"Content-Type": "application/json"},
            token=server.bearer_token,
        )
    assert result["status"] == 400
    assert json.loads(result["body"])["error"]["code"] == -32700


def test_get_mcp_path_not_allowed(tmp_path: Path) -> None:
    with _running(tmp_path) as server:
        result = _request(server, "GET", server.path, token=server.bearer_token)
    assert result["status"] == 405
    assert "post" in result["headers"]["allow"].lower()
    assert "delete" in result["headers"]["allow"].lower()


# ------------------------------------------------------------------- serve_http API


class _FakeServer:
    url = "http://127.0.0.1:4242/mcp"
    health_url = "http://127.0.0.1:4242/health"
    config = McpHttpConfig(host="127.0.0.1", allow_no_auth=False)
    token_generated = True
    bearer_token = "generated-token"

    def serve_forever(self) -> None:
        raise KeyboardInterrupt

    def stop(self) -> None:
        return None


def test_serve_http_announces_and_returns_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr("relaypass.mcp_http.create_mcp_http_server", lambda *a, **k: _FakeServer())
    server = RelaypassMcpServer(store=JobStore(tmp_path / "state"))
    code = serve_http(server, None, announce_stream=stream)
    assert code == 0
    metadata = json.loads(stream.getvalue().strip())
    assert metadata["url"] == _FakeServer.url
    assert metadata["health_url"] == _FakeServer.health_url
    assert metadata["auth_mode"] == "bearer"
    assert metadata["token_generated"] is True
    assert metadata["bearer_token"] == "generated-token"


def test_flow_run_resume_from_enforces_allowed_roots_and_resumed_shared_worktree(tmp_path: Path) -> None:
    from relaypass.events import save_flow_checkpoint

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    spec_a = proj_a / "flow.toml"
    spec_a.write_text(
        "[flow]\nid = \"flow-a\"\n\n[agents.ro]\nbackend = \"fake\"\nrole = \"readonly\"\n\n"
        "[[steps]]\nid = \"s1\"\nkind = \"run\"\nagent = \"ro\"\nprompt = \"hi\"\n",
        encoding="utf-8",
    )
    store = JobStore(tmp_path / "state")
    save_flow_checkpoint(
        store.root,
        {"flow_id": "flow-b-secret", "cwd": str(proj_b), "completed_stages": {}},
    )
    wt_a = store.root / "flows" / "flow-a-orig" / "worktree"
    wt_a.mkdir(parents=True)
    save_flow_checkpoint(
        store.root,
        {
            "flow_id": "flow-a-resumed",
            "cwd": str(wt_a),
            "shared_worktree_source_cwd": str(proj_a),
            "shared_worktree_path": str(wt_a),
            "completed_stages": {},
        },
    )
    policy = build_mcp_policy([proj_a])
    with pytest.raises(RelayError) as exc:
        check_tool_policy(
            policy,
            store,
            "relaypass_flow_run",
            {"cwd": str(proj_a), "spec_path": str(spec_a), "resume_from": "flow-b-secret"},
        )
    assert exc.value.code == "policy_denied"
    # Resuming an authorized flow whose managed worktree belongs to its prior flow_id is allowed.
    check_resource_policy(policy, store, "relaypass://flow/flow-a-resumed")
    check_tool_policy(
        policy,
        store,
        "relaypass_flow_run",
        {"cwd": str(proj_a), "spec_path": str(spec_a), "resume_from": "flow-a-resumed", "dry_run": True},
    )
