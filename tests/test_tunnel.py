"""Offline tunnel and MCP policy tests. Never contact a control plane or start a client."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import secrets
import subprocess
import sys
import threading
from unittest.mock import Mock

import pytest

from relaypass import cli, tunnel
from relaypass.cli_parsers import build_parser
from relaypass.core import RelayError
from relaypass.mcp_http import run_mcp_command
from relaypass.mcp_policy import load_allowed_roots_file
from relaypass.store import JobStore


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
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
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
    commands = [list(map(str, c.args[0])) for c in run.call_args_list]
    assert secret not in str(commands)
    assert "TEST_TUNNEL_KEY" not in run.call_args.kwargs["env"]
    argv, = [cmd for cmd in commands if cmd[1] == "init"]
    assert argv[argv.index("--sample") + 1] == "sample_mcp_stdio_local"
    assert argv[argv.index("--profile-dir") + 1] == str(state.resolve() / "tunnel" / "profiles")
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
    assert set(checks) == {"profile", "roots", "binary", "client_flags", "credentials", "health", "proxy"}
    assert checks["roots"]["count"] == 1
    assert checks["proxy"]["source"] == "environment"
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
    for name in ("profile", "roots", "binary", "health", "credentials"):
        assert results[name] == "fail"
    assert not (tmp_path / "tunnel").exists()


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
