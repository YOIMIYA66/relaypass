"""Render user-level service templates for the relaypass tunnel supervisor."""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from .core import RelayError
from .mcp_policy import _case_key

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DEFAULT_ENV_VAR = "CONTROL_PLANE_API_KEY"
_SYSTEMD_DEFAULT_ENV_FILE = "%h/.config/relaypass/tunnel.env"


def _fail(reason: str) -> RelayError:
    return RelayError("tunnel_error", reason)


def _text(value: str | os.PathLike[str], label: str) -> str:
    text = str(value)
    if not text or _CONTROL.search(text):
        raise _fail(f"invalid {label}: control characters are not allowed")
    return text


def _validate_env_name(api_key_env: str) -> str:
    name = _text(api_key_env, "API key environment variable")
    if not _ENV_NAME.fullmatch(name):
        raise _fail("expected an environment variable name")
    return name


def _xml(value: str) -> str:
    return _xml_escape(value, {'"': "&quot;", "'": "&apos;"})


def _systemd_quote(value: str) -> str:
    escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
               .replace("%", "%%").replace("$", "$$"))
    return f'"{escaped}"'


def _default_env_file() -> Path:
    return Path.home() / ".config" / "relaypass" / "tunnel.env"


def _resolve_env_file(env_file: Path | None) -> Path | None:
    if env_file is None:
        return None
    return Path(_text(env_file, "env file")).expanduser().resolve()


def _systemd_env_file(env_file: Path | None) -> str:
    resolved = _resolve_env_file(env_file)
    if resolved is None:
        return f"-{_SYSTEMD_DEFAULT_ENV_FILE}"
    escaped = str(resolved).replace("%", "%%")
    if any(ch.isspace() or ch in '"\'\\' for ch in escaped):
        quoted = escaped.replace("\\", "\\\\").replace('"', '\\"')
        return f'"-{quoted}"'
    return f"-{escaped}"


def resolve_platform(platform: str) -> str:
    if platform in ("launchd", "systemd"):
        return platform
    if platform != "auto":
        raise _fail("unsupported service platform")
    if sys.platform == "darwin":
        return "launchd"
    if sys.platform.startswith("linux"):
        return "systemd"
    raise _fail("automatic service templates are unsupported on this platform; pass --platform launchd or systemd")


def _service_hash(state_dir: Path) -> str:
    tunnel_dir = Path(state_dir).expanduser().resolve() / "tunnel"
    return hashlib.sha256(_case_key(tunnel_dir).encode("utf-8")).hexdigest()[:16]


def _is_link(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    if path.is_symlink() or (is_junction is not None and is_junction()):
        return True
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & 0x400)


def _safe_output_path(output: Path) -> Path:
    text = _text(output, "output path")
    target = Path(text).expanduser().absolute()
    for part in (target, *target.parents):
        if _is_link(part):
            raise _fail("refusing to write a service template through a symlink")
    return target


def _atomic_write(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=target.parent,
                                         prefix=".relaypass-template-", delete=False) as out:
            tmp = Path(out.name)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(target)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def render_launchd_plist(
    *,
    state_dir: Path,
    python_executable: str,
    label: str,
    log_dir: Path,
    api_key_env: str = _DEFAULT_ENV_VAR,
    env_file: Path | None = None,
) -> str:
    state_text = _text(state_dir, "state directory")
    python_text = _text(python_executable, "Python executable")
    label_text = _text(label, "launchd label")
    log_text = _text(log_dir, "log directory")
    _validate_env_name(api_key_env)
    env_path = _resolve_env_file(env_file)
    if env_path is None:
        arguments = [python_text, "-m", "relaypass", "tunnel", "supervise", "--state-dir", state_text]
    else:
        env_text = str(env_path)
        script = (
            f"set -a; . {shlex.quote(env_text)}; set +a; "
            f"exec {shlex.quote(python_text)} -m relaypass tunnel supervise --state-dir {shlex.quote(state_text)}"
        )
        arguments = ["/bin/sh", "-c", script]
    args_xml = "\n".join(f"        <string>{_xml(argument)}</string>" for argument in arguments)
    log_base = log_text.rstrip("/")
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "    <key>Label</key>\n"
        f"    <string>{_xml(label_text)}</string>\n"
        "    <key>ProgramArguments</key>\n"
        "    <array>\n"
        f"{args_xml}\n"
        "    </array>\n"
        "    <key>RunAtLoad</key>\n"
        "    <true/>\n"
        "    <key>KeepAlive</key>\n"
        "    <dict>\n"
        "        <key>SuccessfulExit</key>\n"
        "        <false/>\n"
        "    </dict>\n"
        "    <key>ThrottleInterval</key>\n"
        "    <integer>5</integer>\n"
        "    <key>StandardOutPath</key>\n"
        f"    <string>{_xml(log_base + '/launchd.out.log')}</string>\n"
        "    <key>StandardErrorPath</key>\n"
        f"    <string>{_xml(log_base + '/launchd.err.log')}</string>\n"
        "</dict>\n"
        "</plist>\n"
    )
    try:
        parsed = plistlib.loads(content.encode("utf-8"))
    except Exception:
        raise _fail("generated launchd template is not valid XML") from None
    if not isinstance(parsed, dict) or parsed.get("Label") != label_text:
        raise _fail("generated launchd template is invalid")
    return content


def render_systemd_unit(
    *,
    state_dir: Path,
    python_executable: str,
    unit_name: str,
    api_key_env: str = _DEFAULT_ENV_VAR,
    env_file: Path | None = None,
) -> str:
    state_text = _text(state_dir, "state directory")
    python_text = _text(python_executable, "Python executable")
    _text(unit_name, "systemd unit name")
    _validate_env_name(api_key_env)
    env_line = _systemd_env_file(env_file)
    exec_start = (
        f"{_systemd_quote(python_text)} -m relaypass tunnel supervise --state-dir {_systemd_quote(state_text)}"
    )
    return (
        "[Unit]\n"
        "Description=Relaypass private tunnel supervisor\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        f"EnvironmentFile={env_line}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n"
        "KillMode=control-group\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def build_service_template(
    *,
    state_dir: Path,
    platform: str = "auto",
    python_executable: str | None = None,
    env_file: Path | None = None,
    api_key_env: str | None = None,
    output: Path | None = None,
) -> dict[str, Any]:
    resolved = resolve_platform(platform)
    state_text = _text(state_dir, "state directory")
    state_path = Path(state_text).expanduser().resolve()
    python_text = _text(sys.executable if python_executable is None else python_executable, "Python executable")
    key_env = _validate_env_name(_DEFAULT_ENV_VAR if api_key_env is None else api_key_env)
    env_path = _resolve_env_file(env_file)
    target = _safe_output_path(output) if output is not None else None
    digest = _service_hash(state_path)
    suggested_env = str(env_path) if env_path is not None else str(_default_env_file())
    if resolved == "launchd":
        service_id = f"com.relaypass.tunnel.{digest}"
        filename = f"{service_id}.plist"
        recommended = Path.home() / "Library" / "LaunchAgents" / filename
        content = render_launchd_plist(
            state_dir=state_path, python_executable=python_text, label=service_id,
            log_dir=state_path / "logs", api_key_env=key_env, env_file=env_path,
        )
        install_path = target if target is not None else recommended
        install_commands = [
            f"mkdir -p {shlex.quote(str(install_path.parent))}",
            f"launchctl bootstrap gui/$(id -u) {shlex.quote(str(install_path))}",
            f"launchctl kickstart -k gui/$(id -u)/{service_id}",
        ]
        uninstall_commands = [
            f"launchctl bootout gui/$(id -u)/{service_id}",
            f"rm -f {shlex.quote(str(install_path))}",
        ]
        security_note = (
            f"Never embed API key values in the plist or command arguments. Store {key_env}=<secret> "
            f"in {suggested_env} with chmod 600 (and a 0700 directory), or keep it in the OS keychain "
            f"and inject it into the supervisor environment. Pass --env-file so the agent loads the "
            f"file at start without placing secrets in the plist. Never commit the env file."
        )
    else:
        service_id = f"relaypass-tunnel-{digest}.service"
        filename = service_id
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        recommended = unit_dir / filename
        content = render_systemd_unit(
            state_dir=state_path, python_executable=python_text, unit_name=service_id,
            api_key_env=key_env, env_file=env_path,
        )
        install_path = target if target is not None else recommended
        install_commands = [f"mkdir -p {shlex.quote(str(unit_dir))}"]
        if install_path != recommended:
            install_commands.append(
                f"install -m 600 {shlex.quote(str(install_path))} {shlex.quote(str(recommended))}"
            )
        install_commands.append(
            f"systemctl --user daemon-reload && systemctl --user enable --now {service_id}"
        )
        uninstall_commands = [
            f"systemctl --user disable --now {service_id}",
            f"rm -f {shlex.quote(str(recommended))}",
            "systemctl --user daemon-reload",
        ]
        security_note = (
            f"The unit reads EnvironmentFile=-{suggested_env}; never embed API key values in the unit "
            f"file or command arguments. Store {key_env}=<secret> in that file with chmod 600 "
            f"(and a 0700 directory) or keep it in the OS keychain / secret manager and inject it. "
            f"Never commit the env file."
        )
    result: dict[str, Any] = {
        "platform": resolved,
        "service_id": service_id,
        "filename": filename,
        "recommended_path": str(recommended),
        "env_file": suggested_env,
        "content": content,
        "install_commands": install_commands,
        "uninstall_commands": uninstall_commands,
        "security_note": security_note,
    }
    if target is not None:
        _atomic_write(target, content)
        result["written_to"] = str(target)
    return result
