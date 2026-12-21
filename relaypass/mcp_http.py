"""Zero-dependency Streamable HTTP MCP transport (protocol revision 2025-03-26).

Built only on the standard library: `http.server.ThreadingHTTPServer` plus the existing
JSON-RPC `RelaypassMcpServer`. Security defaults are fail-closed: bearer auth is required
unless explicitly disabled on a loopback interface, and browser `Origin` headers are only
trusted when they are loopback or explicitly allowlisted.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import socket
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import urlsplit

from .core import RelayError
from .mcp_policy import build_mcp_policy, load_allowed_roots_file
from .mcp_profiles import DEFAULT_TOOL_PROFILE, TOOL_PROFILE_NAMES
from .mcp_server import INTERNAL_ERROR, PARSE_ERROR, RelaypassMcpServer, serve_stdio
from .store import JobStore

DEFAULT_PATH = "/mcp"
DEFAULT_MAX_BODY_BYTES = 2_000_000
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOOPBACK_ORIGIN_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def is_loopback_host(host: str) -> bool:
    return isinstance(host, str) and host.strip().lower() in _LOOPBACK_HOSTS


def _normalize_path(path: str) -> str:
    normalized = (path or DEFAULT_PATH).strip()
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    if normalized != "/" and normalized.endswith("/"):
        normalized = normalized.rstrip("/") or "/"
    return normalized


def _origin_allowed(origin: str, allowed_origins: tuple[str, ...]) -> bool:
    if origin in allowed_origins:
        return True
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    return (parts.hostname or "").lower() in _LOOPBACK_ORIGIN_HOSTS


def _has_progress_token(request: Any) -> bool:
    if not isinstance(request, dict):
        return False
    params = request.get("params")
    if not isinstance(params, dict):
        return False
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return False
    token = meta.get("progressToken")
    return isinstance(token, (str, int)) and not isinstance(token, bool) and token != ""


def _rpc_error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


@dataclass
class McpHttpConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    path: str = DEFAULT_PATH
    bearer_token: str | None = None
    allow_no_auth: bool = False
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    allowed_origins: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.path = _normalize_path(self.path)
        self.allowed_origins = tuple(o.strip() for o in self.allowed_origins if isinstance(o, str) and o.strip())
        if not isinstance(self.max_body_bytes, int) or self.max_body_bytes <= 0:
            raise RelayError("invalid_args", "max_body_bytes must be a positive integer")


class _McpThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    app: McpHttpServer


class _McpIPv6HTTPServer(_McpThreadingHTTPServer):
    address_family = socket.AF_INET6


class _McpHttpHandler(BaseHTTPRequestHandler):
    server_version = "relaypass-mcp-http"
    protocol_version = "HTTP/1.1"

    @property
    def _app(self) -> McpHttpServer:
        return cast("McpHttpServer", getattr(self.server, "app"))

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def _path_only(self) -> str:
        return self.path.split("?", 1)[0]

    def _send_json(self, status: int, payload: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_status(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        if status != 204:
            self.send_header("Content-Length", "0")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        return _origin_allowed(origin, self._app.config.allowed_origins)

    def _authorized(self) -> bool:
        token = self._app.bearer_token
        if token is None:
            return True
        header = self.headers.get("Authorization") or ""
        parts = header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(parts[1].strip().encode("utf-8"), token.encode("utf-8"))

    def _content_type_ok(self) -> bool:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        return content_type == "application/json"

    def _declared_length(self) -> int | None:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return None
        try:
            return int(raw_length)
        except (TypeError, ValueError):
            return None

    def _read_body(self) -> bytes | None:
        length = self._declared_length()
        if length is None or length < 0 or length > self._app.config.max_body_bytes:
            return None
        try:
            return self.rfile.read(length)
        except OSError:
            return None

    def _drain_body(self) -> None:
        # Consume an already-buffered request body before a fail-closed reply so the
        # client never sees a TCP reset from unread bytes on keep-alive connections.
        length = self._declared_length()
        if length is None or length <= 0 or length > self._app.config.max_body_bytes:
            return
        try:
            self.rfile.read(length)
        except OSError:
            pass

    def do_GET(self) -> None:
        path = self._path_only()
        if path == "/health":
            self._send_json(200, {"status": "ok", "transport": "streamable-http"})
            return
        if path == self._app.path:
            if not self._origin_ok():
                self._send_json(403, {"error": "forbidden_origin"})
                return
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
                return
            self._send_status(405, {"Allow": "POST, DELETE"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_DELETE(self) -> None:
        app = self._app
        if self._path_only() != app.path:
            self._send_json(404, {"error": "not_found"})
            return
        if not self._origin_ok():
            self._send_json(403, {"error": "forbidden_origin"})
            return
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
            return
        session_id = self.headers.get("Mcp-Session-Id")
        if session_id is None or not app.drop_session(session_id):
            self._send_json(404, {"error": "session_not_found"})
            return
        self._send_status(204)

    def do_POST(self) -> None:
        app = self._app
        if self._path_only() != app.path:
            self._send_json(404, {"error": "not_found"})
            return
        if not self._origin_ok():
            self._drain_body()
            self._send_json(403, {"error": "forbidden_origin"})
            return
        if not self._authorized():
            self._drain_body()
            self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
            return
        if not self._content_type_ok():
            self._drain_body()
            self._send_json(415, {"error": "unsupported_media_type"})
            return
        body = self._read_body()
        if body is None:
            self._send_json(413, {"error": "payload_too_large"})
            return
        try:
            request = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json(400, _rpc_error(None, PARSE_ERROR, "Parse error", {"detail": str(exc)}))
            return
        self._route_message(request)

    def _route_message(self, request: Any) -> None:
        app = self._app
        method = request.get("method") if isinstance(request, dict) else None
        is_initialize = method == "initialize" and isinstance(request, dict) and "id" in request
        if not is_initialize:
            header = self.headers.get("Mcp-Session-Id")
            if header is not None and not app.has_session(header):
                self._send_json(404, {"error": "session_not_found"})
                return
        if isinstance(request, dict) and "id" not in request:
            try:
                app.handle_message(request)
            except Exception:
                pass
            self._send_status(202)
            return
        if self._prefers_sse(request):
            self._stream_sse(request, None)
            return
        try:
            response = app.handle_message(request)
        except Exception as exc:
            response = _rpc_error(None, INTERNAL_ERROR, "Internal error", {"detail": str(exc)})
        session_id: str | None = None
        if is_initialize and isinstance(response, dict) and "error" not in response:
            session_id = app.create_session()
        headers = {"Mcp-Session-Id": session_id} if session_id is not None else None
        self._send_json(200, response if response is not None else {}, headers)

    def _prefers_sse(self, request: Any) -> bool:
        if not isinstance(request, dict) or request.get("method") != "tools/call":
            return False
        accept = self.headers.get("Accept") or ""
        return "text/event-stream" in accept and _has_progress_token(request)

    def _stream_sse(self, request: dict[str, Any], session_id: str | None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        if session_id is not None:
            self.send_header("Mcp-Session-Id", session_id)
        self.end_headers()

        def write_event(payload: dict[str, Any]) -> None:
            data = json.dumps(payload, ensure_ascii=False)
            self.wfile.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
            self.wfile.flush()

        try:
            response = self._app.handle_message(request, notify=write_event)
        except Exception as exc:
            response = _rpc_error(request.get("id"), INTERNAL_ERROR, "Internal error", {"detail": str(exc)})
        if response is not None:
            write_event(response)
        self.close_connection = True


class McpHttpServer:
    """Wraps a bound `ThreadingHTTPServer`; owns the session registry and bearer token."""

    def __init__(
        self,
        mcp_server: RelaypassMcpServer,
        config: McpHttpConfig,
        httpd: _McpThreadingHTTPServer,
        bearer_token: str | None,
        token_generated: bool,
    ):
        self._mcp = mcp_server
        self.config = config
        self._httpd = httpd
        self._token = bearer_token
        self.token_generated = token_generated
        self._sessions: set[str] = set()
        self._sessions_lock = threading.Lock()
        self._serving = False

    @property
    def host(self) -> str:
        return str(self._httpd.server_address[0])

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def path(self) -> str:
        return self.config.path

    @property
    def bearer_token(self) -> str | None:
        return None if self.config.allow_no_auth else self._token

    @property
    def url(self) -> str:
        return f"http://{self._format_host()}:{self.port}{self.path}"

    @property
    def health_url(self) -> str:
        return f"http://{self._format_host()}:{self.port}/health"

    def _format_host(self) -> str:
        current = self.host
        if ":" in current and not current.startswith("["):
            return f"[{current}]"
        return current

    def handle_message(
        self, message: dict[str, Any], *, notify: Any = None
    ) -> dict[str, Any] | None:
        return self._mcp.handle_message(message, notify=notify)

    def create_session(self) -> str:
        session_id = secrets.token_urlsafe(24)
        with self._sessions_lock:
            self._sessions.add(session_id)
        return session_id

    def has_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            return session_id in self._sessions

    def drop_session(self, session_id: str) -> bool:
        with self._sessions_lock:
            if session_id not in self._sessions:
                return False
            self._sessions.discard(session_id)
            return True

    def serve_forever(self) -> None:
        self._serving = True
        try:
            self._httpd.serve_forever()
        finally:
            self._serving = False

    def shutdown(self) -> None:
        self._httpd.shutdown()

    def close(self) -> None:
        try:
            self._httpd.server_close()
        except OSError:
            pass

    def stop(self) -> None:
        if self._serving:
            self.shutdown()
        self.close()

    def __enter__(self) -> McpHttpServer:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()


def create_mcp_http_server(
    mcp_server: RelaypassMcpServer, config: McpHttpConfig | None = None
) -> McpHttpServer:
    """Bind the HTTP transport and return a server; auto-generates a bearer token when needed."""
    cfg = config if config is not None else McpHttpConfig()
    if cfg.allow_no_auth and not is_loopback_host(cfg.host):
        raise RelayError(
            "unsafe_config",
            f"allow_no_auth=True is only permitted on loopback hosts (got {cfg.host!r})",
        )
    token = cfg.bearer_token
    token_generated = False
    if token is None and not cfg.allow_no_auth:
        token = secrets.token_urlsafe(32)
        token_generated = True
    server_cls = _McpIPv6HTTPServer if ":" in cfg.host else _McpThreadingHTTPServer
    httpd = server_cls((cfg.host, cfg.port), _McpHttpHandler)
    server = McpHttpServer(mcp_server, cfg, httpd, token, token_generated)
    httpd.app = server
    return server


def serve_http(
    mcp_server: RelaypassMcpServer,
    config: McpHttpConfig | None = None,
    *,
    announce_stream: TextIO | None = None,
) -> int:
    """Announce startup metadata on `announce_stream` (never stdout) and serve until Ctrl-C."""
    stream = announce_stream if announce_stream is not None else sys.stderr
    server = create_mcp_http_server(mcp_server, config)
    metadata: dict[str, Any] = {
        "url": server.url,
        "health_url": server.health_url,
        "auth_mode": "none" if server.config.allow_no_auth else "bearer",
        "token_generated": server.token_generated,
    }
    if server.token_generated and server.bearer_token is not None:
        metadata["bearer_token"] = server.bearer_token
    print(json.dumps(metadata, ensure_ascii=False), file=stream, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


def add_mcp_subparser(sub: Any, add_common_store_args: Callable[[argparse.ArgumentParser], None]) -> None:
    """Register the `relaypass mcp` subcommand (stdio + Streamable HTTP + caller policy locks)."""
    p = sub.add_parser("mcp", help="Serve the built-in MCP server over stdio or Streamable HTTP")
    add_common_store_args(p)
    p.add_argument("--transport", choices=("stdio", "http"), default="stdio", help="MCP transport (default: stdio)")
    p.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=8765, help="HTTP bind port (default: 8765; 0 for ephemeral)")
    p.add_argument("--path", default="/mcp", help="HTTP MCP endpoint path (default: /mcp)")
    p.add_argument("--token", default=None, help="Explicit HTTP Bearer token (prefer --token-env)")
    p.add_argument("--token-env", default=None, help="Environment variable holding the HTTP Bearer token")
    p.add_argument("--allow-no-auth", action="store_true", default=False, help="Disable Bearer auth (loopback only)")
    p.add_argument(
        "--allowed-root", "--allowed-roots", dest="allowed_roots", action="append", default=[], type=Path,
        help="Repeatable authorized workspace root (fail-closed path lock)",
    )
    p.add_argument(
        "--allowed-backend", "--allowed-backends", dest="allowed_backends", action="append", default=[],
        help="Repeatable allowed backend CLI name",
    )
    p.add_argument("--allowed-roots-file", type=Path, help="UTF-8 file with one authorized directory per line")
    p.add_argument("--require-worktree", action="store_true", default=False, help="Require worktree isolation for edits")
    p.add_argument(
        "--require-approval", action="store_true", default=False,
        help="Pause high-risk remote mutations (apply/revert/non-worktree writes) in WAITING_APPROVAL",
    )
    p.add_argument("--read-only", action="store_true", default=False, help="Block all mutating MCP tools")
    p.add_argument(
        "--tool-profile",
        choices=TOOL_PROFILE_NAMES,
        default=DEFAULT_TOOL_PROFILE,
        help="Tool surface profile exposed via tools/list and enforced on tools/call (default: full)",
    )
    p.add_argument("--disable-verify-cmds", action="store_true", default=False, help="Reject caller verify_cmds")
    p.add_argument(
        "--verify-cmd-allow", dest="verify_cmd_allowlist", action="append", default=[],
        help="Repeatable verify_cmd prefix allowlist entry",
    )
    p.add_argument(
        "--allowed-origin", dest="allowed_origins", action="append", default=[],
        help="Repeatable additional allowed browser Origin for HTTP MCP",
    )


def _resolve_http_token(args: argparse.Namespace) -> str | None:
    if args.token and args.token_env:
        raise RelayError("conflicting_args", "Pass either --token or --token-env, not both")
    if args.token_env:
        value = os.environ.get(args.token_env, "").strip()
        if not value:
            raise RelayError("invalid_args", f"Environment variable {args.token_env!r} is unset or empty")
        return value
    return str(args.token).strip() if args.token else None


def run_mcp_command(
    args: argparse.Namespace,
    store: JobStore,
    *,
    stdio_fn: Callable[[RelaypassMcpServer], int] | None = None,
) -> int:
    """Execute `relaypass mcp` over stdio or Streamable HTTP with optional caller policy locks."""
    roots = list(args.allowed_roots or [])
    if getattr(args, "allowed_roots_file", None) is not None:
        roots.extend(load_allowed_roots_file(args.allowed_roots_file))
    tool_profile = getattr(args, "tool_profile", DEFAULT_TOOL_PROFILE) or DEFAULT_TOOL_PROFILE
    has_policy = any((
        roots,
        args.allowed_backends,
        args.require_worktree,
        args.read_only,
        args.disable_verify_cmds,
        args.verify_cmd_allowlist,
        getattr(args, "require_approval", False),
        tool_profile != DEFAULT_TOOL_PROFILE,
    ))
    policy = (
        build_mcp_policy(
            allowed_roots=roots,
            allowed_backends=args.allowed_backends,
            require_worktree=bool(args.require_worktree),
            read_only=bool(args.read_only),
            disable_verify_cmds=bool(args.disable_verify_cmds),
            verify_cmd_allowlist=args.verify_cmd_allowlist,
            require_approval=bool(getattr(args, "require_approval", False)),
            tool_profile=tool_profile,
        )
        if has_policy
        else None
    )
    server = RelaypassMcpServer(store, policy=policy)
    if args.transport == "stdio":
        return (stdio_fn or serve_stdio)(server)
    if args.port < 0 or args.port > 65535:
        raise RelayError("invalid_args", f"--port must be between 0 and 65535 (got {args.port})")
    config = McpHttpConfig(
        host=args.host,
        port=args.port,
        path=args.path,
        bearer_token=_resolve_http_token(args),
        allow_no_auth=bool(args.allow_no_auth),
        allowed_origins=tuple(args.allowed_origins),
    )
    return serve_http(server, config)
