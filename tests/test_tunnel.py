"""Offline tunnel and MCP policy tests. Never contact a control plane or start a client."""

from __future__ import annotations

import json
import os
import plistlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from relaypass import cli, tunnel, tunnel_service
from relaypass.cli_parsers import build_parser
from relaypass.core import RelayError
from relaypass.mcp_http import run_mcp_command
from relaypass.mcp_policy import load_allowed_roots_file
from relaypass.store import JobStore


def _fake_client_init(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    argv = list(map(str, command))
    if len(argv) > 1 and argv[1] == "init" and "--profile-dir" in argv:
        stage = Path(argv[argv.index("--profile-dir") + 1])
        profile = argv[argv.index("--profile") + 1]
        stage.mkdir(parents=True, exist_ok=True)
        (stage / f"{profile}.yaml").write_text("profile: ok\n", encoding="utf-8")
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


def _init_and_help_side_effect(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
    argv = list(map(str, command))
    if len(argv) > 1 and argv[1] == "init" and "--profile-dir" in argv:
        return _fake_client_init(command)
    if "--help" in argv:
        flags = ("sample_mcp_stdio_local --profile-dir" if argv[1] == "init"
                 else "--profile-dir --health.url-file --mcp.stdio-send-initialized-notification")
        return subprocess.CompletedProcess(command, 0, stdout=flags, stderr="")
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


def test_load_roots_keeps_first_canonical_occurrence(tmp_path: Path) -> None:
    first, second = tmp_path / "first repo", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    source = tmp_path / "roots.txt"
    source.write_text(f"  # projects\n\n {second}  \n{first}\n{first / '..' / 'second'}\n", encoding="utf-8-sig")
    assert load_allowed_roots_file(source) == [second.resolve(), first.resolve()]


@pytest.mark.parametrize("content", [None, b"", b"\n \t# comment\r\n", b"\xff", b"\x00"])
def test_bad_roots_file_fails_even_with_an_explicit_root(tmp_path: Path, content: bytes | None) -> None:
    source = tmp_path / "roots.txt"
    if content is not None:
        source.write_bytes(content)
    args = build_parser().parse_args(["mcp", "--allowed-root", str(tmp_path), "--allowed-roots-file", str(source)])
    serve = Mock()
    with pytest.raises(RelayError):
        run_mcp_command(args, JobStore(tmp_path / "state"), stdio_fn=serve)
    serve.assert_not_called()


def test_one_invalid_entry_rejects_the_whole_file(tmp_path: Path) -> None:
    source = tmp_path / "roots.txt"
    for bad in (source, tmp_path / "missing"):
        source.write_text(f"{tmp_path}\n{bad}\n", encoding="utf-8")
        with pytest.raises(RelayError):
            load_allowed_roots_file(source)
    with pytest.raises(RelayError):
        load_allowed_roots_file(tmp_path)


@pytest.mark.parametrize("linked_parent", [True, False])
def test_linked_roots_file_rejected(tmp_path: Path, linked_parent: bool) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    source = folder / "roots.txt"
    source.write_text(str(tmp_path), encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(folder if linked_parent else source, target_is_directory=linked_parent)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(RelayError):
        load_allowed_roots_file(link / source.name if linked_parent else link)


@pytest.mark.parametrize("with_flags", [False, True])
def test_stdio_policy_composes_roots(tmp_path: Path, with_flags: bool) -> None:
    one, two, three = (tmp_path / name for name in ("one", "two", "three"))
    for root in (one, two, three):
        root.mkdir()
    source = tmp_path / "roots.txt"
    source.write_text(f"{two}\n{three}\n", encoding="utf-8")
    flags = ["--allowed-root", str(one), "--allowed-root", str(two)] if with_flags else []
    args = build_parser().parse_args(["mcp", "--allowed-roots-file", str(source), *flags])
    serve = Mock(return_value=0)
    assert run_mcp_command(args, JobStore(tmp_path / "state"), stdio_fn=serve) == 0
    policy = serve.call_args.args[0].policy
    expected = [one, two, three] if with_flags else [two, three]
    assert policy.allowed_roots == tuple(p.resolve() for p in expected)


def test_edit_roots_and_recover_stale_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    source = state / "tunnel" / "projects.txt"
    a, b = tmp_path / "project one", tmp_path / "project two"
    a.mkdir()
    b.mkdir()

    def run(*args: str) -> int:
        return cli.main(["tunnel", *args, "--state-dir", str(state)])

    for path in (a, b, a):
        assert run("add-root", str(path)) == 0
    assert load_allowed_roots_file(source) == [a.resolve(), b.resolve()]
    before = source.read_bytes()
    for bad in (source, tmp_path / "missing"):
        assert run("add-root", str(bad)) == 1
        assert source.read_bytes() == before
    capsys.readouterr()
    assert run("roots") == 0
    listing = json.loads(capsys.readouterr().out)["roots"]
    assert listing == [{"path": str(p.resolve()), "exists": True} for p in (a, b)]
    a.rmdir()
    assert run("roots") == 0
    assert json.loads(capsys.readouterr().out)["roots"][0]["exists"] is False
    assert run("remove-root", str(a)) == 0
    assert load_allowed_roots_file(source) == [b.resolve()]


def test_tunnel_parser() -> None:
    parser = build_parser()
    init = ["tunnel", "init", "--tunnel-id", "tunnel_" + "0" * 32, "--state-dir", "state"]
    args = parser.parse_args(init)
    assert args.api_key_env == "CONTROL_PLANE_API_KEY"
    assert args.tunnel_profile == "relaypass"
    with pytest.raises(RelayError):
        parser.parse_args([*init, "--api-key", "value"])
    assert parser.parse_args(["tunnel", "restart", "--state-dir", "state"]).wait_seconds == 20
    assert parser.parse_args(["tunnel", "supervise", "--state-dir", "state"]).state_dir == Path("state")


def test_init_delegates_with_only_a_key_reference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "private state"
    root = tmp_path / "project"
    root.mkdir()
    secret = secrets.token_urlsafe()
    monkeypatch.setenv("TEST_TUNNEL_KEY", secret)
    run = Mock(side_effect=_fake_client_init)
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main([
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--root", str(root), "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ]) == 0
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    for path in state.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()
    assert load_allowed_roots_file(state / "tunnel" / "projects.txt") == [root.resolve()]
    assert (state / "tunnel" / "profiles" / "relaypass.yaml").is_file()
    commands = [list(map(str, c.args[0])) for c in run.call_args_list]
    assert secret not in str(commands)
    assert "TEST_TUNNEL_KEY" not in run.call_args.kwargs["env"]
    argv, = [cmd for cmd in commands if cmd[1] == "init"]
    assert argv[argv.index("--sample") + 1] == "sample_mcp_stdio_local"
    staging = Path(argv[argv.index("--profile-dir") + 1])
    assert staging.parent == state.resolve() / "tunnel"
    assert staging.name.startswith(".init-stage-")
    assert argv[argv.index("--control-plane-api-key-ref") + 1] == "env:TEST_TUNNEL_KEY"
    assert argv[argv.index("--health-listen-addr") + 1] == "127.0.0.1:0"
    assert "--force" in argv
    command = argv[argv.index("--mcp-command") + 1]
    assert "\\" not in command
    for part in ("-m relaypass mcp", "--state-dir", "--allowed-roots-file", "--require-worktree",
                 "--disable-verify-cmds", "projects.txt"):
        assert part in command


def test_windows_proxy_formats() -> None:
    assert tunnel._parse_proxy("127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert tunnel._parse_proxy("http=127.0.0.1:8000;https=127.0.0.1:8080") == "http://127.0.0.1:8080"
    assert not tunnel._parse_proxy("")
    assert not tunnel._parse_proxy("http://user:password@127.0.0.1:8080")
    assert not tunnel._parse_proxy("127.0.0.1:99999")
    if os.name != "nt":
        assert tunnel.detect_windows_proxy() is None


def test_status_probes_only_loopback_readyz(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tunnel, "_task", Mock(return_value="Running"))
    runtime = tmp_path / "tunnel"
    runtime.mkdir()
    (runtime / "projects.txt").write_text(str(tmp_path), encoding="utf-8")
    address = runtime / "health-url.txt"
    requests: list[str] = []

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200 if len(requests) == 1 else 503)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Health) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        try:
            for endpoint, ready in (
                (f"http://127.0.0.1:{server.server_port}", True),
                (f"http://127.0.0.1:{server.server_port}", False),
                ("file:///invalid", False),
            ):
                address.write_text(endpoint, encoding="utf-8")
                cli.main(["tunnel", "status", "--state-dir", str(tmp_path)])
                assert json.loads(capsys.readouterr().out)["ready"] is ready
        finally:
            server.shutdown()
            worker.join(timeout=2)
    assert requests == ["/readyz", "/readyz"]


def test_client_uses_environment_and_respects_proxy_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = {"binary": "tunnel-client", "profile": "test", "key": "TEST_TUNNEL_KEY", "protected": None}
    for key in list(os.environ):
        if key.upper() in ("TEST_TUNNEL_KEY", "HTTP_PROXY", "HTTPS_PROXY"):
            monkeypatch.delenv(key)
    with pytest.raises(RelayError):
        tunnel._client(profile, tmp_path)
    secret = secrets.token_urlsafe()
    monkeypatch.setenv("TEST_TUNNEL_KEY", secret)
    proxy = Mock(return_value="http://127.0.0.1:8080")
    monkeypatch.setattr(tunnel, "detect_windows_proxy", proxy)
    command, env = tunnel._client(profile, tmp_path)
    assert command[command.index("--profile-dir") + 1] == str(tmp_path / "profiles")
    assert command[command.index("--health.url-file") + 1] == str(tmp_path / "health-url.txt")
    assert "--mcp.stdio-send-initialized-notification" in command
    assert "--http-proxy" in command
    assert secret not in str(command) and env["TEST_TUNNEL_KEY"] == secret
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9000")
    assert "--http-proxy" not in tunnel._client(profile, tmp_path)[0]
    assert proxy.call_count == 1


def test_restart_replaces_stale_health_and_waits_for_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "projects.txt").write_text(str(tmp_path), encoding="utf-8")
    (tmp_path / "profile.json").write_text(json.dumps({"task": True}), encoding="utf-8")
    address = tmp_path / "health-url.txt"
    address.write_text("http://127.0.0.1:1234", encoding="utf-8")
    task = Mock()
    monkeypatch.setattr(tunnel, "_task", task)
    monkeypatch.setattr(tunnel, "_ready", Mock(return_value=True))
    assert tunnel._restart(tmp_path, 1)["ready"]
    assert not address.exists()
    assert [c.args[1] for c in task.call_args_list] == ["stop", "start"]


def test_mismatched_creation_time_never_signals_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid_file = tmp_path / "tunnel.pid"
    pid_file.write_text(json.dumps({"pid": os.getpid() + 1, "born": "old"}), encoding="utf-8")
    monkeypatch.setattr(tunnel, "pid_alive", Mock(return_value=True))
    monkeypatch.setattr(tunnel, "_born", Mock(return_value="new"))
    signal = Mock()
    monkeypatch.setattr(os, "killpg", signal, raising=False)
    monkeypatch.setattr(subprocess, "run", signal)
    with pytest.raises(RelayError):
        tunnel.stop_pid_file(pid_file)
    signal.assert_not_called()
    assert pid_file.exists()


def test_cli_does_not_echo_rejected_key(capsys: pytest.CaptureFixture[str]) -> None:
    secret = secrets.token_hex(20)
    assert cli.main(["tunnel", "init", "--tunnel-id", "sample", "--api-key", secret]) == 1
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err


@pytest.mark.parametrize("mode", ["env", "dpapi", "timeout", "missing_flag", "bad_key", "no_yaml", "offline"])
def test_doctor_checks_and_redaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    import base64

    d = tmp_path / "tunnel"
    (d / "profiles").mkdir(parents=True)
    secret = secrets.token_hex(16)
    if mode != "no_yaml":
        (d / "profiles" / "sample.yaml").write_text(secret, encoding="utf-8")
    blob = base64.b64encode(os.urandom(12)).decode()
    profile = {"profile": "sample", "binary": "missing", "key": "TEST_TUNNEL_KEY", "task": True,
               "protected": blob if mode in ("dpapi", "bad_key") else None}
    (d / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    (d / "projects.txt").write_text(str(tmp_path), encoding="utf-8")
    monkeypatch.setenv("TEST_TUNNEL_KEY", secret)
    monkeypatch.setenv("HTTP_PROXY", secret)
    monkeypatch.setattr(tunnel, "_dpapi", Mock(return_value=b"" if mode == "bad_key" else secret.encode()))
    monkeypatch.setattr(tunnel, "_task", Mock(return_value="Running"))
    monkeypatch.setattr(tunnel, "_pid", Mock(return_value=123))
    monkeypatch.setattr(tunnel, "_ready", Mock(return_value=mode != "offline"))

    def help_probe(argv, **options):
        assert argv[-1] == "--help" and 0 < options["timeout"] <= 5
        assert secret not in str(options["env"])
        if mode == "timeout":
            raise subprocess.TimeoutExpired(argv, 4, output=secret)
        flags = "sample_mcp_stdio_local" if argv[1] == "init" else "--mcp.stdio-send-initialized-notification"
        if mode != "missing_flag":
            flags += " --health.url-file"
        return subprocess.CompletedProcess(argv, 0, f"--profile-dir {flags} {secret}")

    monkeypatch.setattr(subprocess, "run", help_probe)
    rc = cli.main(["tunnel", "doctor", "--state-dir", str(tmp_path), "--tunnel-bin", sys.executable])
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err and blob not in captured.out + captured.err
    report = json.loads(captured.out)
    checks = {row["name"]: row for row in report["checks"]}
    assert set(checks) == {"profile", "roots", "binary", "client_flags", "credentials", "health", "proxy", "mcp_tools"}
    assert checks["roots"]["count"] == 1
    assert checks["proxy"]["source"] == "environment"
    assert checks["mcp_tools"]["tool_profile"] == "full"
    assert checks["mcp_tools"]["tool_count"] == 40
    assert checks["mcp_tools"]["changed"] is False
    assert all(row["hint"] for row in checks.values())
    failure = {"timeout": "client_flags", "missing_flag": "client_flags", "bad_key": "credentials",
               "no_yaml": "profile", "offline": "health"}.get(mode)
    assert {k for k, v in checks.items() if v["status"] == "fail"} == ({failure} if failure else set())
    assert report["ok"] is (failure is None)
    assert rc == int(bool(failure))


def test_doctor_missing_profile(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnel, "_task", Mock(return_value="unavailable"))
    monkeypatch.setattr(tunnel.shutil, "which", Mock(return_value=None))
    assert cli.main(["tunnel", "doctor", "--state-dir", str(tmp_path)]) == 1
    results = {row["name"]: row["status"] for row in json.loads(capsys.readouterr().out)["checks"]}
    assert results["client_flags"] == "skip"
    assert results["mcp_tools"] == "pass"
    for name in ("profile", "roots", "binary", "health", "credentials"):
        assert results[name] == "fail"
    assert not (tmp_path / "tunnel").exists()


def test_init_with_tool_profile_and_doctor_refresh_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("TEST_TUNNEL_KEY", "dummy-key")
    run = Mock(side_effect=_fake_client_init)
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main([
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--root", str(root), "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
        "--tool-profile", "hub-review",
    ]) == 0
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["tool_profile"] == "hub-review"
    argv = [list(map(str, c.args[0])) for c in run.call_args_list if c.args[0][1] == "init"][0]
    mcp_cmd = argv[argv.index("--mcp-command") + 1]
    assert "--tool-profile hub-review" in mcp_cmd

    d = state / "tunnel"
    (d / "profiles").mkdir(parents=True, exist_ok=True)
    (d / "profiles" / "relaypass.yaml").write_text("ok: true\n", encoding="utf-8")
    # Simulate an older snapshot from a previous release/profile to trigger refresh warning.
    (d / "mcp_tools_snapshot.json").write_text(
        json.dumps({"version": "2.4.0", "tool_profile": "full", "tool_count": 37, "tools_hash": "0" * 16}),
        encoding="utf-8",
    )
    monkeypatch.setattr(tunnel, "_task", Mock(return_value="Running"))
    monkeypatch.setattr(tunnel, "_pid", Mock(return_value=123))
    monkeypatch.setattr(tunnel, "_ready", Mock(return_value=True))
    monkeypatch.setattr(
        subprocess,
        "run",
        Mock(return_value=subprocess.CompletedProcess(
            [], 0, "--profile-dir sample_mcp_stdio_local --health.url-file --mcp.stdio-send-initialized-notification"
        )),
    )
    rc = cli.main(["tunnel", "doctor", "--state-dir", str(state), "--tunnel-bin", sys.executable])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    mcp_check = next(row for row in report["checks"] if row["name"] == "mcp_tools")
    assert mcp_check["status"] == "warn"
    assert mcp_check["changed"] is True
    assert mcp_check["refresh_recommended"] is True
    assert mcp_check["tool_profile"] == "hub-review"
    assert mcp_check["tool_count"] == 16
    assert mcp_check["previous_version"] == "2.4.0"
    assert mcp_check["previous_tool_count"] == 37
    assert "Refresh the connector" in mcp_check["hint"]

    # Second run sees the updated baseline and returns pass without warning.
    assert cli.main(["tunnel", "doctor", "--state-dir", str(state), "--tunnel-bin", sys.executable]) == 0
    report2 = json.loads(capsys.readouterr().out)
    mcp_check2 = next(row for row in report2["checks"] if row["name"] == "mcp_tools")
    assert mcp_check2["status"] == "pass"
    assert mcp_check2["changed"] is False
    assert mcp_check2["refresh_recommended"] is False


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "missing_yaml"])
def test_init_failure_preserves_existing_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    state = tmp_path / "state"
    d = state / "tunnel"
    (d / "profiles").mkdir(parents=True)
    yaml_path = d / "profiles" / "relaypass.yaml"
    yaml_path.write_text("name: relaypass\n", encoding="utf-8")
    snapshot_path = d / "mcp_tools_snapshot.json"
    snapshot_path.write_text(json.dumps({
        "version": "2.4.1", "tool_profile": "hub-review", "tool_count": 16, "tools_hash": "abcd",
    }), encoding="utf-8")
    existing = {
        "binary": "tunnel-client", "profile": "relaypass", "key": "TEST_TUNNEL_KEY",
        "task": False, "tool_profile": "hub-review", "protected": "cHJvdGVjdGVk",
    }
    profile_path = d / "profile.json"
    profile_path.write_text(json.dumps(existing), encoding="utf-8")
    before = {
        "profile": profile_path.read_bytes(),
        "yaml": yaml_path.read_bytes(),
        "snapshot": snapshot_path.read_bytes(),
    }
    if failure == "nonzero":
        run = Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr=""))
    elif failure == "timeout":
        run = Mock(side_effect=subprocess.TimeoutExpired([], 60))
    else:
        run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(subprocess, "run", run)
    rc = cli.main([
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ])
    assert rc == 1
    capsys.readouterr()
    assert profile_path.read_bytes() == before["profile"]
    assert yaml_path.read_bytes() == before["yaml"]
    assert snapshot_path.read_bytes() == before["snapshot"]
    preserved = json.loads(profile_path.read_text("utf-8"))
    assert preserved["tool_profile"] == "hub-review"
    assert preserved["protected"] == "cHJvdGVjdGVk"
    assert not [path for path in d.iterdir() if path.name.startswith(".init-stage-")]


def test_init_missing_profile_with_traces_never_widens_to_full(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    d = state / "tunnel"
    (d / "profiles").mkdir(parents=True)
    yaml_path = d / "profiles" / "relaypass.yaml"
    yaml_path.write_text("name: relaypass\n", encoding="utf-8")
    run = Mock(side_effect=_fake_client_init)
    monkeypatch.setattr(subprocess, "run", run)
    base = [
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ]
    assert cli.main(base) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "--tool-profile" in error["message"]
    assert not (d / "profile.json").exists()
    assert yaml_path.read_text("utf-8") == "name: relaypass\n"
    run.assert_not_called()

    snapshot_path = d / "mcp_tools_snapshot.json"
    snapshot_text = json.dumps({
        "version": "2.4.1", "tool_profile": "hub-review", "tool_count": 16, "tools_hash": "0" * 16,
    })
    snapshot_path.write_text(snapshot_text, encoding="utf-8")
    assert cli.main(base) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "--tool-profile" in error["message"]
    assert not (d / "profile.json").exists()
    assert yaml_path.read_text("utf-8") == "name: relaypass\n"
    assert snapshot_path.read_text("utf-8") == snapshot_text
    run.assert_not_called()


def test_init_missing_profile_with_corrupt_trace_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    d = state / "tunnel"
    d.mkdir(parents=True)
    (d / "mcp_tools_snapshot.json").write_text("{not-json", encoding="utf-8")
    run = Mock(side_effect=_fake_client_init)
    monkeypatch.setattr(subprocess, "run", run)
    assert cli.main([
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert "--tool-profile" in error["message"]
    assert not (d / "profile.json").exists()
    assert (d / "mcp_tools_snapshot.json").read_text("utf-8") == "{not-json"
    run.assert_not_called()


def test_init_profile_switch_reports_refresh_and_doctor_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("TEST_TUNNEL_KEY", "dummy-key")
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=_init_and_help_side_effect))
    base = [
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--root", str(root), "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ]
    assert cli.main(base) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["tool_profile"] == "full"
    assert "refresh_recommended" not in first
    assert cli.main([*base, "--tool-profile", "hub-review"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["tool_profile"] == "hub-review"
    assert second["profile_changed"] is True
    assert second["previous_tool_profile"] == "full"
    assert second["refresh_recommended"] is True
    assert "refresh" in second["refresh_hint"].lower()
    assert "new conversation" in second["refresh_hint"]
    d = state / "tunnel"
    baseline = json.loads((d / "mcp_tools_snapshot.json").read_text("utf-8"))
    assert baseline["tool_profile"] == "full"
    monkeypatch.setattr(tunnel, "_task", Mock(return_value="Running"))
    monkeypatch.setattr(tunnel, "_pid", Mock(return_value=123))
    monkeypatch.setattr(tunnel, "_ready", Mock(return_value=True))
    assert cli.main([
        "tunnel", "doctor", "--state-dir", str(state), "--tunnel-bin", sys.executable,
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    mcp_check = next(row for row in report["checks"] if row["name"] == "mcp_tools")
    assert mcp_check["status"] == "warn"
    assert mcp_check["changed"] is True
    assert mcp_check["refresh_recommended"] is True
    assert mcp_check["tool_profile"] == "hub-review"
    assert mcp_check["previous_tool_profile"] == "full"


def test_init_missing_profile_after_profile_switch_never_falls_back_to_diagnostic_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("TEST_TUNNEL_KEY", "dummy-key")
    run = Mock(side_effect=_init_and_help_side_effect)
    monkeypatch.setattr(subprocess, "run", run)
    base = [
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--root", str(root), "--tunnel-bin", sys.executable, "--api-key-env", "TEST_TUNNEL_KEY",
    ]
    assert cli.main(base) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["tool_profile"] == "full"
    assert cli.main([*base, "--tool-profile", "hub-review"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["tool_profile"] == "hub-review"

    d = state / "tunnel"
    snapshot = json.loads((d / "mcp_tools_snapshot.json").read_text("utf-8"))
    assert snapshot["tool_profile"] == "full"
    profile_path = d / "profile.json"
    profile_path.unlink()
    calls_before = len(run.call_args_list)

    assert cli.main(base) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "tunnel_error"
    assert "--tool-profile" in error["message"]
    assert len(run.call_args_list) == calls_before
    assert not profile_path.exists()
    assert json.loads((d / "mcp_tools_snapshot.json").read_text("utf-8"))["tool_profile"] == "full"


@pytest.mark.parametrize("action", ["add-root", "remove-root"])
def test_apply_restart(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
                       action: str) -> None:
    d = tmp_path / "tunnel"
    root = tmp_path / "repo"
    root.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    restart = Mock(return_value={"ready": True})
    monkeypatch.setattr(tunnel, "_restart", restart)
    args = ["tunnel", "add-root", str(other), "--state-dir", str(tmp_path)]
    assert cli.main([*args, "--apply-restart"]) == 0
    assert json.loads(capsys.readouterr().out)["restarted"] is False
    (d / "profile.json").write_text("{}", encoding="utf-8")
    args[2] = str(root)
    assert cli.main([*args, "--restart"]) == 0
    assert "restart" in json.loads(capsys.readouterr().out)
    restart.assert_not_called()
    args[1] = action
    assert cli.main([*args, "--apply-restart"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["restarted"] and result["ready"] and not result["restart_required"]
    restart.assert_called_once_with(d.resolve(), wait=20.0)
    assert (root.resolve() in load_allowed_roots_file(d / "projects.txt")) == (action == "add-root")


def _quoted_systemd(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{escaped}"'


def test_launchd_plist_rendering_default_and_special_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = secrets.token_hex(16)
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", secret)
    state = Path(str(tmp_path) + " state & <dir>")
    python = str(tmp_path / "python bin" / "python&<3")
    log_dir = tmp_path / "logs & <out>"
    content = tunnel_service.render_launchd_plist(
        state_dir=state, python_executable=python, label="com.relaypass.tunnel.abc & <xyz>",
        log_dir=log_dir,
    )
    parsed = plistlib.loads(content.encode("utf-8"))
    assert parsed["Label"] == "com.relaypass.tunnel.abc & <xyz>"
    assert parsed["ProgramArguments"] == [
        python, "-m", "relaypass", "tunnel", "supervise", "--state-dir", str(state),
    ]
    assert parsed["RunAtLoad"] is True
    assert parsed["KeepAlive"] == {"SuccessfulExit": False}
    assert parsed["ThrottleInterval"] == 5
    assert parsed["StandardOutPath"] == f"{log_dir}/launchd.out.log"
    assert parsed["StandardErrorPath"] == f"{log_dir}/launchd.err.log"
    assert secret not in content
    assert "&amp;" in content and "&lt;" in content


def test_launchd_plist_env_file_uses_shell_quoting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = secrets.token_hex(16)
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", secret)
    state = tmp_path / "state dir"
    python = str(tmp_path / "py thon")
    env_file = tmp_path / "env dir" / "tunnel.env"
    content = tunnel_service.render_launchd_plist(
        state_dir=state, python_executable=python, label="com.relaypass.tunnel.test",
        log_dir=tmp_path / "logs", env_file=env_file,
    )
    parsed = plistlib.loads(content.encode("utf-8"))
    assert parsed["ProgramArguments"][:2] == ["/bin/sh", "-c"]
    script = parsed["ProgramArguments"][2]
    assert "set -a" in script and "set +a" in script
    assert f". {shlex.quote(str(env_file))}" in script
    assert f"exec {shlex.quote(python)} -m relaypass tunnel supervise --state-dir {shlex.quote(str(state))}" in script
    assert secret not in content


def test_systemd_unit_rendering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secret = secrets.token_hex(16)
    monkeypatch.setenv("CONTROL_PLANE_API_KEY", secret)
    state = tmp_path / "state dir"
    python = str(tmp_path / "python dir" / "python3")
    unit = "relaypass-tunnel-0123456789abcdef.service"
    content = tunnel_service.render_systemd_unit(
        state_dir=state, python_executable=python, unit_name=unit,
    )
    for section in ("[Unit]", "[Service]", "[Install]"):
        assert section in content
    for line in (
        "Description=Relaypass private tunnel supervisor",
        "After=network-online.target",
        "Type=simple",
        "EnvironmentFile=-%h/.config/relaypass/tunnel.env",
        "Restart=on-failure",
        "RestartSec=5",
        "KillMode=control-group",
        "WantedBy=default.target",
    ):
        assert line in content
    expected_exec = (
        f"ExecStart={_quoted_systemd(python)} -m relaypass tunnel supervise --state-dir {_quoted_systemd(str(state))}"
    )
    assert expected_exec in content
    assert secret not in content
    env_file = tmp_path / "env dir" / "tunnel.env"
    explicit = tunnel_service.render_systemd_unit(
        state_dir=state, python_executable=python, unit_name=unit, env_file=env_file,
    )
    expected_env_line = f"EnvironmentFile=-{str(env_file.resolve()).replace('%', '%%')}"
    assert expected_env_line in explicit
    assert 'EnvironmentFile="' not in explicit


def test_service_template_custom_env_file_absolute_and_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    relative = Path("conf") / "tunnel.env"
    monkeypatch.chdir(tmp_path)
    systemd = tunnel_service.build_service_template(
        state_dir=state, platform="systemd", env_file=relative,
    )
    launchd = tunnel_service.build_service_template(
        state_dir=state, platform="launchd", env_file=relative,
    )
    resolved = (tmp_path / relative).resolve()
    assert systemd["env_file"] == str(resolved)
    assert launchd["env_file"] == str(resolved)
    line = next(row for row in systemd["content"].splitlines() if row.startswith("EnvironmentFile="))
    assert line == f"EnvironmentFile=-{resolved}"
    assert line.startswith("EnvironmentFile=-")
    assert not line.startswith('EnvironmentFile="')
    assert '"' not in line
    script = plistlib.loads(launchd["content"].encode("utf-8"))["ProgramArguments"][2]
    assert f". {shlex.quote(str(resolved))}" in script

    spaced = tmp_path / "my dir" / "tunnel.env"
    systemd_spaced = tunnel_service.build_service_template(
        state_dir=state, platform="systemd", env_file=spaced,
    )
    spaced_line = next(row for row in systemd_spaced["content"].splitlines() if row.startswith("EnvironmentFile="))
    spaced_resolved = str(spaced.resolve())
    assert spaced_line == f"EnvironmentFile=-{spaced_resolved}"
    assert spaced_line[len("EnvironmentFile=-"):] == spaced_resolved
    assert spaced_line.startswith("EnvironmentFile=-")
    assert not spaced_line.startswith('EnvironmentFile="')
    assert '"' not in spaced_line
    launchd_spaced = tunnel_service.build_service_template(
        state_dir=state, platform="launchd", env_file=spaced,
    )
    spaced_script = plistlib.loads(launchd_spaced["content"].encode("utf-8"))["ProgramArguments"][2]
    assert f". {shlex.quote(str(spaced.resolve()))}" in spaced_script

    percent = tmp_path / "dir_%h" / "tunnel.env"
    systemd_percent = tunnel_service.build_service_template(
        state_dir=state, platform="systemd", env_file=percent,
    )
    percent_line = next(
        row for row in systemd_percent["content"].splitlines() if row.startswith("EnvironmentFile=")
    )
    assert percent_line == f"EnvironmentFile=-{str(percent.resolve()).replace('%', '%%')}"
    assert "dir_%%h" in percent_line
    assert "dir_%h" not in percent_line
    assert '"' not in percent_line
    launchd_percent = tunnel_service.build_service_template(
        state_dir=state, platform="launchd", env_file=percent,
    )
    percent_script = plistlib.loads(launchd_percent["content"].encode("utf-8"))["ProgramArguments"][2]
    assert str(percent.resolve()) in percent_script
    default_unit = tunnel_service.render_systemd_unit(
        state_dir=state, python_executable="python3", unit_name="relaypass-tunnel-test.service",
    )
    assert "EnvironmentFile=-%h/.config/relaypass/tunnel.env" in default_unit
    assert "%%h" not in default_unit


@pytest.mark.parametrize("bad", ["line\nbreak", "carriage\rreturn", "nul\x00byte"])
@pytest.mark.parametrize("field", ["state_dir", "python_executable", "env_file", "label", "log_dir", "api_key_env"])
def test_launchd_rejects_control_characters(tmp_path: Path, field: str, bad: str) -> None:
    kwargs: dict[str, object] = dict(
        state_dir=tmp_path / "state", python_executable="python3",
        label="com.relaypass.tunnel.test", log_dir=tmp_path / "logs",
        env_file=tmp_path / "tunnel.env", api_key_env="CONTROL_PLANE_API_KEY",
    )
    kwargs[field] = bad if field in ("python_executable", "label", "api_key_env") else Path("safe") / bad
    with pytest.raises(RelayError) as caught:
        tunnel_service.render_launchd_plist(**kwargs)
    assert caught.value.code == "tunnel_error"


@pytest.mark.parametrize("bad", ["line\nbreak", "carriage\rreturn", "nul\x00byte"])
@pytest.mark.parametrize("field", ["state_dir", "python_executable", "env_file", "unit_name", "api_key_env"])
def test_systemd_rejects_control_characters(tmp_path: Path, field: str, bad: str) -> None:
    kwargs: dict[str, object] = dict(
        state_dir=tmp_path / "state", python_executable="python3",
        unit_name="relaypass-tunnel-0123456789abcdef.service",
        env_file=tmp_path / "tunnel.env", api_key_env="CONTROL_PLANE_API_KEY",
    )
    kwargs[field] = bad if field in ("python_executable", "unit_name", "api_key_env") else Path("safe") / bad
    with pytest.raises(RelayError) as caught:
        tunnel_service.render_systemd_unit(**kwargs)
    assert caught.value.code == "tunnel_error"


@pytest.mark.parametrize("name", ["", "1KEY", "BAD-NAME", "KEY;rm", "KEY X", "KEY\nX"])
def test_api_key_env_name_validation(tmp_path: Path, name: str) -> None:
    with pytest.raises(RelayError) as caught:
        tunnel_service.render_systemd_unit(
            state_dir=tmp_path, python_executable="python3", unit_name="unit.service", api_key_env=name,
        )
    assert caught.value.code == "tunnel_error"


def test_platform_resolution_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert tunnel_service.resolve_platform("launchd") == "launchd"
    assert tunnel_service.resolve_platform("systemd") == "systemd"
    for plat, expected in (("darwin", "launchd"), ("linux", "systemd"), ("linux2", "systemd")):
        monkeypatch.setattr(sys, "platform", plat)
        assert tunnel_service.resolve_platform("auto") == expected
    for plat in ("win32", "freebsd14"):
        monkeypatch.setattr(sys, "platform", plat)
        with pytest.raises(RelayError) as caught:
            tunnel_service.resolve_platform("auto")
        assert caught.value.code == "tunnel_error"
    with pytest.raises(RelayError):
        tunnel_service.resolve_platform("windows")


@pytest.mark.parametrize("platform", ["launchd", "systemd"])
def test_build_service_template_metadata(tmp_path: Path, platform: str) -> None:
    state = tmp_path / "state dir"
    env_file = tmp_path / "tunnel.env"
    first = tunnel_service.build_service_template(state_dir=state, platform=platform, env_file=env_file)
    again = tunnel_service.build_service_template(state_dir=state, platform=platform, env_file=env_file)
    other = tunnel_service.build_service_template(state_dir=tmp_path / "other", platform=platform, env_file=env_file)
    assert first["platform"] == platform
    assert first["service_id"] == again["service_id"]
    assert first["service_id"] != other["service_id"]
    assert first["env_file"] == str(env_file)
    assert "written_to" not in first
    assert "chmod 600" in first["security_note"] and "keychain" in first["security_note"]
    if platform == "launchd":
        assert first["service_id"].startswith("com.relaypass.tunnel.")
        assert len(first["service_id"].rsplit(".", 1)[1]) == 16
        assert first["filename"] == f"{first['service_id']}.plist"
        assert "LaunchAgents" in Path(first["recommended_path"]).parts
        assert any("launchctl bootstrap gui/$(id -u)" in command for command in first["install_commands"])
        assert any("launchctl bootout gui/$(id -u)/" in command for command in first["uninstall_commands"])
        plistlib.loads(first["content"].encode("utf-8"))
    else:
        assert first["service_id"].startswith("relaypass-tunnel-") and first["service_id"].endswith(".service")
        assert len(first["service_id"].removeprefix("relaypass-tunnel-").removesuffix(".service")) == 16
        assert first["filename"] == first["service_id"]
        assert "systemd" in Path(first["recommended_path"]).parts
        assert any(
            command == f"systemctl --user daemon-reload && systemctl --user enable --now {first['service_id']}"
            for command in first["install_commands"]
        )
        assert any(f"systemctl --user disable --now {first['service_id']}" in command
                   for command in first["uninstall_commands"])


def test_service_template_cli_output_and_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    out = tmp_path / "out dir" / "timer.service"
    rc = cli.main([
        "tunnel", "service-template", "--platform", "systemd", "--state-dir", str(state), "--output", str(out),
    ])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["platform"] == "systemd"
    assert Path(data["written_to"]) == out
    assert out.read_text(encoding="utf-8") == data["content"]
    assert {path.name for path in out.parent.iterdir()} == {"timer.service"}
    assert not state.exists()
    rc = cli.main(["tunnel", "service-template", "--platform", "launchd", "--state-dir", str(state), "--raw"])
    assert rc == 0
    raw = capsys.readouterr().out.replace("\r\n", "\n")
    assert raw.startswith("<?xml")
    plistlib.loads(raw.encode("utf-8"))


def test_service_template_output_replaces_existing_atomically(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "existing" / "unit.service"
    out.parent.mkdir()
    out.write_text("stale", encoding="utf-8")
    assert cli.main([
        "tunnel", "service-template", "--platform", "systemd", "--state-dir", str(tmp_path / "state"),
        "--output", str(out),
    ]) == 0
    data = json.loads(capsys.readouterr().out)
    assert out.read_text(encoding="utf-8") == data["content"]
    assert {path.name for path in out.parent.iterdir()} == {"unit.service"}


def test_link_checks_tolerate_posix_stat_without_windows_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class PosixStat:
        st_mode = 0o100644

    monkeypatch.setattr(Path, "lstat", lambda self: PosixStat())
    monkeypatch.setattr(Path, "is_junction", None, raising=False)
    target = tmp_path / "nested" / "unit.service"
    assert tunnel_service._is_link(target) is False
    assert tunnel_service._safe_output_path(target) == target.absolute()


@pytest.mark.parametrize("linked_parent", [True, False])
def test_service_template_output_rejects_symlinks(tmp_path: Path, linked_parent: bool) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_file = real_dir / "unit.service"
    real_file.write_text("original", encoding="utf-8")
    link = tmp_path / "link"
    try:
        link.symlink_to(real_dir if linked_parent else real_file, target_is_directory=linked_parent)
    except OSError:
        pytest.skip("symlink creation unavailable")
    out = link / "unit.service" if linked_parent else link
    with pytest.raises(RelayError) as caught:
        tunnel_service.build_service_template(
            state_dir=tmp_path / "state", platform="systemd", output=out,
        )
    assert caught.value.code == "tunnel_error"
    assert real_file.read_text(encoding="utf-8") == "original"


def test_service_template_cli_json_and_profile_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"
    (state / "tunnel").mkdir(parents=True)
    (state / "tunnel" / "profile.json").write_text(json.dumps({"key": "MY_CUSTOM_KEY"}), encoding="utf-8")
    assert cli.main(["tunnel", "service-template", "--platform", "systemd", "--state-dir", str(state)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {
        "platform", "service_id", "filename", "recommended_path", "env_file", "content",
        "install_commands", "uninstall_commands", "security_note",
    }
    assert data["platform"] == "systemd"
    assert "MY_CUSTOM_KEY" in data["security_note"]
    assert data["content"].startswith("[Unit]")
    assert {path.relative_to(state).as_posix() for path in state.rglob("*")} == {"tunnel", "tunnel/profile.json"}


def test_service_template_cli_launchd_default_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["tunnel", "service-template", "--platform", "launchd", "--state-dir", str(tmp_path / "state")]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["platform"] == "launchd"
    assert "CONTROL_PLANE_API_KEY" in data["security_note"]
    plistlib.loads(data["content"].encode("utf-8"))


@pytest.mark.parametrize(("platform", "expected"), [("darwin", "launchd"), ("linux", "systemd"), ("win32", None)])
def test_init_hints_service_template_on_unix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, expected: str | None
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    state = tmp_path / "state"
    d = state / "tunnel"
    d.mkdir(parents=True)
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=_fake_client_init))
    monkeypatch.setattr(tunnel.shutil, "which", lambda _name: sys.executable)
    monkeypatch.setattr(sys, "platform", platform)
    args = build_parser().parse_args([
        "tunnel", "init", "--state-dir", str(state), "--tunnel-id", "tunnel_" + "0" * 32,
        "--root", str(root), "--tunnel-bin", sys.executable,
    ])
    result = tunnel._init(d.resolve(), args)
    if expected is None:
        assert "service_template_command" not in result
    else:
        hint = result["service_template_command"]
        assert f"--platform {expected}" in hint
        assert "tunnel service-template" in hint
        assert str(d.resolve().parent) in hint
