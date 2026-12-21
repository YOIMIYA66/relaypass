"""Private stdio bridge. Only a trusted external client handles the wire protocol."""
from __future__ import annotations

import argparse
import base64
import ctypes
import getpass
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any

from . import __version__
from .core import RelayError
from .mcp_policy import _case_key, _root_entries, build_mcp_policy, load_allowed_roots_file
from .mcp_profiles import (
    DEFAULT_TOOL_PROFILE,
    TOOL_PROFILE_NAMES,
    normalize_tool_profile,
    tool_catalog_snapshot,
)
from .mcp_tools import list_tool_definitions
from .process import file_lock, get_process_born, pid_alive, terminate_tree
from .store import default_state_dir
from .tunnel_doctor import diagnose
from .tunnel_service import build_service_template

_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_NULL = subprocess.DEVNULL


def add_tunnel_subparser(sub: Any) -> None:
    actions = sub.add_parser("tunnel", help="Manage a private stdio bridge").add_subparsers(
        dest="action", required=True)
    for name in ("roots", "add-root", "remove-root", "init", "supervise", "status", "restart", "doctor",
                 "service-template"):
        p = actions.add_parser(name, allow_abbrev=False)
        p.add_argument("--state-dir", type=Path)
        if name == "service-template":
            p.add_argument("--platform", choices=("auto", "launchd", "systemd"), default="auto")
            p.add_argument("--env-file", type=Path)
            p.add_argument("--output", type=Path)
            p.add_argument("--raw", action="store_true", help="Print the raw template text instead of JSON")
        if name in ("add-root", "remove-root"):
            p.add_argument("path", type=Path)
            p.add_argument("--restart", action="store_true", help="Show the restart command after editing")
            p.add_argument("--apply-restart", action="store_true", help="Restart the configured tunnel after editing")
        if name == "doctor":
            p.add_argument("--tunnel-bin", help="Override the client for help probes only")
        if name == "init":
            p.add_argument("--tunnel-id", required=True)
            p.add_argument("--tunnel-bin", default="tunnel-client")
            p.add_argument("--profile", dest="tunnel_profile", default="relaypass")
            p.add_argument("--tool-profile", choices=TOOL_PROFILE_NAMES, default=None,
                           help="Optional MCP tool profile for the remote client (default: full)")
            p.add_argument("--root", type=Path, action="append")
            p.add_argument("--api-key-env", default="CONTROL_PLANE_API_KEY", help="Variable name only")
            p.add_argument("--store-dpapi", action="store_true")
            p.add_argument("--install-task", action="store_true")
        if name == "restart":
            p.add_argument("--wait-seconds", type=float, default=20)


def _fail(reason: str) -> RelayError:
    return RelayError("tunnel_error", reason)


def _write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(text.encode("utf-8"))
            out.close()
            tmp.replace(path)
        finally:
            out.close()
            tmp.unlink(missing_ok=True)


def _save_roots(path: Path, roots: list[Path]) -> None:
    if any(str(p).strip() != str(p) or len(str(p).splitlines()) != 1 for p in roots):
        raise _fail("project path cannot be represented on one line")
    _write(path, "".join(f"{p}\n" for p in roots))


def _projects(path: Path, args: argparse.Namespace) -> dict[str, Any]:
    entries = _root_entries(path) if os.path.lexists(path) else []
    roots: dict[str, Path] = {}
    for entry in entries:
        p = entry.expanduser().resolve()
        roots.setdefault(_case_key(p), p)
    result: dict[str, Any] = {}
    if args.action != "roots":
        target = args.path.expanduser().resolve()
        if args.action == "add-root":
            build_mcp_policy([target])
            roots.setdefault(_case_key(target), target)
        else:
            roots.pop(_case_key(target), None)
        _save_roots(path, list(roots.values()))
        result["restart_required"] = True
        if args.restart:
            result["restart"] = _command(_launch(path.parent, "restart"))
        if args.apply_restart:
            if (path.parent / "profile.json").is_file():
                ready = _restart(path.parent, wait=20.0)["ready"]
                result.update(restarted=True, ready=ready, restart_required=not ready)
            else:
                result.update(restarted=False, reason="tunnel not initialized")
    result["roots"] = [{"path": str(p), "exists": p.is_dir()} for p in roots.values()]
    return result


def _parse_proxy(raw: str) -> str | None:
    parts = dict(item.strip().partition("=")[::2] for item in raw.lower().split(";") if "=" in item)
    value = (parts.get("https") or parts.get("http") or raw).strip()
    match = re.fullmatch(r"(?:(https?://))?([A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\]):([0-9]{1,5})", value)
    if not match or not 0 < int(match[3]) <= 65535:
        return None
    return f"{match[1] or 'http://'}{match[2]}:{match[3]}"


def detect_windows_proxy() -> str | None:
    if sys.platform == "win32":
        import winreg

        try:
            key = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as handle:
                if winreg.QueryValueEx(handle, "ProxyEnable")[0] == 1:
                    return _parse_proxy(str(winreg.QueryValueEx(handle, "ProxyServer")[0]))
        except OSError:
            pass
    return None


def _dpapi(value: bytes, *, decrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise _fail("DPAPI requires Windows")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(value)
    source, dest = Blob(len(value), ctypes.addressof(buf)), Blob()
    lib = ctypes.WinDLL("crypt32")
    transform = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    try:
        if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(dest)):
            raise _fail("DPAPI failed for the current user")
        return ctypes.string_at(dest.data, dest.length)
    finally:
        ctypes.memset(ctypes.addressof(buf), 0, len(buf))
        if dest.data:
            ctypes.memset(dest.data, 0, dest.length)
            ctypes.WinDLL("kernel32").LocalFree(ctypes.c_void_p(dest.data))


def _credential() -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        secret = getpass.getpass("Control plane key (current Windows user): ")
    if not secret.strip():
        raise _fail("empty key")
    return base64.b64encode(_dpapi(secret.encode(), decrypt=False)).decode("ascii")


def _command(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def _launch(d: Path, action: str = "supervise") -> list[str]:
    return [sys.executable, "-m", "relaypass", "tunnel", action, "--state-dir", str(d.parent)]


def _task(d: Path, op: str) -> str:
    if sys.platform != "win32":
        return "unsupported"
    name = "Relaypass-" + hashlib.sha256(_case_key(d).encode()).hexdigest()[:16]
    launcher = _launch(d)
    script = {
        "status": "(Get-ScheduledTask -TaskName $env:RP_TASK).State.ToString()",
        "start": "Start-ScheduledTask -TaskName $env:RP_TASK",
        "stop": "Stop-ScheduledTask -TaskName $env:RP_TASK",
        "install": """
        $user=[Security.Principal.WindowsIdentity]::GetCurrent().Name
        $a=New-ScheduledTaskAction -Execute $env:RP_EXE -Argument $env:RP_ARGS
        $t=New-ScheduledTaskTrigger -AtLogOn -User $user
        $s=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName $env:RP_TASK -Action $a -Trigger $t -Settings $s -User $user -Force | Out-Null
        """,
    }[op]
    exe = Path(sys.executable).with_name("pythonw.exe")
    if op == "install" and not exe.is_file():
        raise _fail("pythonw.exe missing")
    env = dict(os.environ, RP_TASK=name, RP_EXE=str(exe), RP_ARGS=_command(launcher[1:]))
    proc = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                           "$ErrorActionPreference='Stop'; " + script], env=env, creationflags=_HIDDEN,
                          stdout=subprocess.PIPE, stderr=_NULL, timeout=30, check=False)
    if proc.returncode:
        if op == "status":
            return "unavailable"
        raise _fail(f"scheduled task {op} failed")
    return proc.stdout.decode("ascii", "replace").strip()


def _born(pid: int) -> str:
    stamp = get_process_born(pid)
    if stamp is not None:
        return str(stamp)
    if os.name == "posix":
        return subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True,
                              timeout=3, text=True).stdout.strip()
    return ""


def _pid(path: Path) -> int | None:
    if not path.exists():
        return None
    record = json.loads(path.read_text("utf-8"))
    pid = record.get("pid") if isinstance(record, dict) else record
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        raise _fail("unsafe PID file")
    if not pid_alive(pid):
        return None
    if not isinstance(record, dict) or not record.get("born") or record["born"] != _born(pid):
        raise _fail("unknown process identity; check the stale PID manually")
    return pid


def stop_pid_file(pid_file: Path) -> None:
    """Only stop a child with a matching recorded creation time."""
    pid = _pid(pid_file)
    if pid:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], creationflags=_HIDDEN,
                           stdout=_NULL, stderr=_NULL, timeout=8, check=False)
        else:
            getattr(os, "killpg")(pid, signal.SIGTERM)
        for _ in range(50):
            if not _pid(pid_file):
                break
            time.sleep(0.1)
        else:
            raise _fail("old tunnel still alive")
    pid_file.unlink(missing_ok=True)


def _ready(d: Path, timeout: float = 1.0) -> bool:
    try:
        url = (d / "health-url.txt").read_text("utf-8").strip()
        match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})(?:/readyz|/)?", url)
        if not match or not 0 < int(match[2]) <= 65535:
            return False
        conn = http.client.HTTPConnection(match[1].strip("[]"), int(match[2]), timeout=timeout)
        try:
            conn.request("GET", "/readyz")
            return conn.getresponse().status == 200
        finally:
            conn.close()
    except (OSError, UnicodeError, http.client.HTTPException):
        return False


def _status(d: Path) -> dict[str, Any]:
    try:
        roots = [str(p) for p in load_allowed_roots_file(d / "projects.txt")]
    except RelayError:
        roots = []
    try:
        alive: bool | None = bool(_pid(d / "tunnel.pid"))
    except (OSError, ValueError, OverflowError, RelayError, subprocess.SubprocessError):
        alive = None
    try:
        task = _task(d, "status")
    except (OSError, subprocess.SubprocessError):
        task = "unavailable"
    return dict(ready=_ready(d), roots=roots, roots_valid=bool(roots), pid_alive=alive, task=task)


def _stop(d: Path, task: bool) -> None:
    _write(d / "stop", "stop")
    if task:
        _task(d, "stop")
    with file_lock(d / "supervisor.lock", timeout=10, stale_after=math.inf):
        stop_pid_file(d / "tunnel.pid")
        (d / "health-url.txt").unlink(missing_ok=True)


def _mcp_command(d: Path, roots_file: Path, tool_profile: str = DEFAULT_TOOL_PROFILE) -> str:
    """Format --mcp-command with POSIX paths/quoting because tunnel-client parses it with shlex."""
    argv = [
        Path(sys.executable).as_posix(),
        "-m", "relaypass", "mcp",
        "--state-dir", d.parent.as_posix(),
        "--allowed-roots-file", roots_file.as_posix(),
        "--require-worktree", "--disable-verify-cmds",
    ]
    if tool_profile != DEFAULT_TOOL_PROFILE:
        argv.extend(["--tool-profile", tool_profile])
    return shlex.join(argv)


def _read_snapshot(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    tools_hash = raw.get("tools_hash")
    tool_count = raw.get("tool_count")
    profile = raw.get("tool_profile")
    if not isinstance(tools_hash, str) or not 0 < len(tools_hash) <= 64:
        return None
    if type(tool_count) is not int or tool_count < 0:
        return None
    return {
        "version": raw.get("version"),
        "tool_profile": profile if isinstance(profile, str) else None,
        "tool_count": tool_count,
        "tools_hash": tools_hash,
    }


def _resolve_tool_profile(
    d: Path, previous: dict[str, Any], raw: str | None, *, config_exists: bool
) -> str:
    if raw is not None:
        return normalize_tool_profile(raw)
    recorded = previous.get("tool_profile")
    if isinstance(recorded, str):
        return normalize_tool_profile(recorded)
    if config_exists:
        return normalize_tool_profile(None)
    profiles = d / "profiles"
    snapshot_path = d / "mcp_tools_snapshot.json"
    has_traces = snapshot_path.exists() or (profiles.is_dir() and any(profiles.iterdir()))
    if not has_traces:
        return normalize_tool_profile(None)
    snapshot = _read_snapshot(snapshot_path)
    if snapshot is not None and snapshot["tool_profile"] is not None:
        try:
            return normalize_tool_profile(snapshot["tool_profile"])
        except RelayError:
            pass
    raise _fail("existing tunnel state found without profile.json; pass --tool-profile explicitly")


def _stage_init(
    d: Path, binary: str, args: argparse.Namespace, key: str, tool_profile: str, path: Path
) -> str:
    env = os.environ.copy()
    env.pop(key, None)
    with tempfile.TemporaryDirectory(dir=d, prefix=".init-stage-") as staging:
        stage = Path(staging)
        command = [
            binary, "init", "--sample", "sample_mcp_stdio_local", "--profile-dir", str(stage),
            "--profile", args.tunnel_profile, "--tunnel-id", args.tunnel_id,
            "--mcp-command", _mcp_command(d, path, tool_profile),
            "--control-plane-api-key-ref", f"env:{key}", "--health-listen-addr", "127.0.0.1:0", "--force",
        ]
        try:
            proc = subprocess.run(command, cwd=d, env=env, stdin=_NULL, stdout=_NULL, stderr=_NULL,
                                  creationflags=_HIDDEN, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            raise _fail("client init failed; check the client's supported options") from None
        if proc.returncode:
            raise _fail("client init failed; check the client's supported options")
        generated = stage / f"{args.tunnel_profile}.yaml"
        if generated.is_symlink() or not generated.is_file():
            raise _fail("client init did not produce the expected profile YAML")
        try:
            yaml_text = generated.read_text("utf-8")
        except (OSError, UnicodeError):
            raise _fail("client init produced an unreadable profile YAML") from None
        if not yaml_text.strip():
            raise _fail("client init produced an empty profile YAML")
        return yaml_text


def _init(d: Path, args: argparse.Namespace) -> dict[str, Any]:
    if (args.install_task or args.store_dpapi) and sys.platform != "win32":
        raise _fail("task installation and DPAPI require Windows")
    key = args.api_key_env
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        raise _fail("expected an environment variable name")
    if not all(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", s) for s in (args.tunnel_id, args.tunnel_profile)):
        raise _fail("invalid tunnel ID or profile")
    binary = shutil.which(args.tunnel_bin)
    if not binary:
        raise _fail("tunnel client not found")
    binary = str(Path(binary).resolve())
    path = d / "projects.txt"
    roots = list(build_mcp_policy(args.root).allowed_roots) if args.root else None
    config = d / "profile.json"
    config_exists = config.exists()
    previous = json.loads(config.read_text("utf-8")) if config_exists else {}
    if not isinstance(previous, dict):
        raise _fail("invalid tunnel profile")
    previous_tool_profile = normalize_tool_profile(previous.get("tool_profile")) if config_exists else None
    tool_profile = _resolve_tool_profile(
        d, previous, getattr(args, "tool_profile", None), config_exists=config_exists
    )
    task = previous.get("task", False)
    snapshot_path = d / "mcp_tools_snapshot.json"
    previous_snapshot = _read_snapshot(snapshot_path)
    new_snapshot = tool_catalog_snapshot(list_tool_definitions(), version=__version__, profile=tool_profile)
    yaml_text = _stage_init(d, binary, args, key, tool_profile, path)
    protected = _credential() if args.store_dpapi else None
    profile = dict(binary=binary, profile=args.tunnel_profile, key=key, task=task or args.install_task,
                   tool_profile=tool_profile, protected=protected)
    _stop(d, task)
    if roots is not None or not path.exists():
        _save_roots(path, roots or [])
    if args.install_task:
        _task(d, "install")
    profiles = d / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    _write(profiles / f"{args.tunnel_profile}.yaml", yaml_text)
    _write(config, json.dumps(profile))
    if previous_snapshot is None:
        _write(snapshot_path, json.dumps(new_snapshot))
    baseline_profile = previous_tool_profile
    if baseline_profile is None and previous_snapshot is not None:
        baseline_profile = previous_snapshot["tool_profile"] or DEFAULT_TOOL_PROFILE
    previous_snapshot_profile = (
        (previous_snapshot["tool_profile"] or DEFAULT_TOOL_PROFILE) if previous_snapshot is not None else None
    )
    changed = (
        (previous_snapshot is not None and (
            previous_snapshot["tools_hash"] != new_snapshot["tools_hash"]
            or previous_snapshot_profile != new_snapshot["tool_profile"]
        ))
        or (previous_tool_profile is not None and previous_tool_profile != tool_profile)
    )
    (d / "stop").unlink(missing_ok=True)
    launch = _command(_launch(d))
    result: dict[str, Any] = dict(
        foreground=launch, projects=str(path), restart=_command(_launch(d, "restart")), tool_profile=tool_profile
    )
    if changed:
        result.update(
            profile_changed=True,
            previous_tool_profile=baseline_profile,
            refresh_recommended=True,
            refresh_hint=(
                "Exported MCP tools changed. Refresh the connector in your remote MCP client "
                "and start a new conversation."
            ),
        )
    if os.name != "nt":
        result["background"] = f"nohup {launch} </dev/null >/dev/null 2>&1 &"
    if sys.platform == "darwin" or sys.platform.startswith("linux"):
        platform = "launchd" if sys.platform == "darwin" else "systemd"
        result["service_template_command"] = _command([
            "relaypass", "tunnel", "service-template", "--platform", platform,
            "--state-dir", str(d.parent),
        ])
    return result


def _client(profile: dict[str, Any], d: Path | None = None) -> tuple[list[str], dict[str, str]]:
    env = os.environ.copy()
    key = profile["key"]
    if profile["protected"]:
        env[key] = _dpapi(base64.b64decode(profile["protected"]), decrypt=True).decode()
    if not env.get(key, "").strip():
        raise _fail("missing client key in supervisor environment")
    command = [profile["binary"], "run"]
    if d is not None:
        command.extend(["--profile-dir", str(d / "profiles"), "--health.url-file", str(d / "health-url.txt")])
    command.extend(["--profile", profile["profile"], "--mcp.stdio-send-initialized-notification"])
    if not any(v for k, v in env.items() if k.upper() in ("HTTP_PROXY", "HTTPS_PROXY")):
        proxy = detect_windows_proxy()
        if proxy:
            command.extend(["--http-proxy", proxy])
    return command, env


def _supervise(d: Path) -> int:
    pid = d / "tunnel.pid"
    stop = d / "stop"
    with file_lock(d / "supervisor.lock", timeout=1, stale_after=math.inf):
        if stop.exists():
            return 0
        stop_pid_file(pid)
        profile = json.loads((d / "profile.json").read_text("utf-8"))
        command, env = _client(profile, d)
        while not stop.exists():
            load_allowed_roots_file(d / "projects.txt")
            (d / "health-url.txt").unlink(missing_ok=True)
            with subprocess.Popen(command, cwd=d, env=env, stdin=_NULL, stdout=_NULL, stderr=_NULL,
                                  creationflags=_HIDDEN, start_new_session=os.name != "nt") as proc:
                try:
                    _write(pid, json.dumps({"pid": proc.pid, "born": _born(proc.pid)}))
                    while proc.poll() is None and not stop.exists():
                        time.sleep(0.25)
                finally:
                    if proc.poll() is None:
                        terminate_tree(proc)
                    proc.wait(timeout=5)
                    pid.unlink(missing_ok=True)
            for _ in range(12):
                if stop.exists():
                    break
                time.sleep(0.25)
    return 0


def _restart(d: Path, wait: float) -> dict[str, Any]:
    if not math.isfinite(wait) or wait < 0:
        raise _fail("invalid wait time")
    task = json.loads((d / "profile.json").read_text("utf-8"))["task"]
    _stop(d, task)
    load_allowed_roots_file(d / "projects.txt")
    (d / "stop").unlink(missing_ok=True)
    if task:
        _task(d, "start")
    else:
        subprocess.Popen(_launch(d), stdin=_NULL, stdout=_NULL, stderr=_NULL, creationflags=_HIDDEN,
                         start_new_session=os.name != "nt")
    end = time.monotonic() + wait
    while (remaining := end - time.monotonic()) > 0:
        if _ready(d, min(1, remaining)):
            return {"ready": True}
        time.sleep(min(0.25, max(0, end - time.monotonic())))
    return {"ready": False}


def _profile_key_env(d: Path) -> str:
    config = d / "profile.json"
    if not config.is_file():
        return "CONTROL_PLANE_API_KEY"
    try:
        profile = json.loads(config.read_text("utf-8"))
    except (OSError, ValueError):
        raise _fail("invalid tunnel profile") from None
    key = profile.get("key") if isinstance(profile, dict) else None
    return key if isinstance(key, str) and key else "CONTROL_PLANE_API_KEY"


def run_tunnel_command(args: argparse.Namespace) -> int:
    d = (args.state_dir or default_state_dir()).expanduser().resolve() / "tunnel"
    if d.is_symlink() or (d.exists() and d.resolve() != d):
        raise _fail("linked tunnel directory")
    try:
        if args.action == "doctor":
            report = diagnose(d, args.tunnel_bin, _status(d), _dpapi, detect_windows_proxy)
            print(json.dumps(report))
            return int(not report["ok"])
        if args.action == "service-template":
            result = build_service_template(
                state_dir=d.parent, platform=args.platform, python_executable=sys.executable,
                env_file=args.env_file, api_key_env=_profile_key_env(d), output=args.output,
            )
            if args.raw:
                sys.stdout.write(result["content"])
                if not result["content"].endswith("\n"):
                    sys.stdout.write("\n")
            else:
                print(json.dumps(result))
            return 0
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.action == "supervise":
            return _supervise(d)
        if args.action == "status":
            result = _status(d)
        else:
            with file_lock(d / "control.lock"):
                if args.action == "init":
                    result = _init(d, args)
                elif args.action == "restart":
                    result = _restart(d, args.wait_seconds)
                else:
                    result = _projects(d / "projects.txt", args)
    except RelayError:
        raise
    except Exception:
        raise _fail("check tunnel profile, permissions and client installation") from None
    print(json.dumps(result))
    return int(result.get("ready") is False and args.action != "status")
