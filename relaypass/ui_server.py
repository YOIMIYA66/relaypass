"""Loopback-only, offline HTTP workbench for the existing job and hub stores."""

from __future__ import annotations

import argparse
import hmac
import json
import re
import secrets
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any, cast
from urllib.parse import parse_qsl

from .core import RelayError
from .hub_store import HubStore
from .notify import TicketNotifier
from .store import JobStore
from .ui_api import (
    action_annotations,
    action_apply_job,
    action_approve,
    action_reject,
    action_resolve_decision,
    action_revert_job,
    build_job_xray,
    build_ui_state,
    compute_state_revision,
)
from .ui_hub_api import hub_view, prune_threads_action, thread_action
from .ui_telemetry import build_job_lineage, build_ui_telemetry

_LOOPBACK = {"127.0.0.1": "127.0.0.1", "localhost": "127.0.0.1", "::1": "::1"}
_TOKEN_CHARS = re.compile(r"[A-Za-z0-9._~-]{24,128}")
_MAX_BODY = 64_000
_SOCKET_TIMEOUT = 5.0
_SSE_HEARTBEAT = 10.0
_SSE_INTERVAL = 0.75
_SSE_LIFETIME = 120.0
_MAX_SSE_CLIENTS = 8
_HUB_ID = r"[A-Za-z0-9_.-]{1,120}"
_JOB_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_DETAIL_ROUTE = re.compile(rf"/api/(threads|artifacts)/({_HUB_ID})")
_HUB_ROUTES = {"/api/threads": "threads", "/api/inbox": "inbox", "/api/tunnel": "tunnel"}
_XRAY_ROUTE = re.compile(rf"/api/jobs/({_JOB_ID})/xray")
_LINEAGE_ROUTE = re.compile(rf"/api/jobs/({_JOB_ID})/lineage")
_ACTION_ROUTE = re.compile(
    rf"/api/(approvals|decisions|jobs|threads)/({_HUB_ID})/"
    r"(approve|reject|resolve|apply|revert|archive|state|close-archive|annotations(?:/delete|/submit-rework)?)"
)
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/assets/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/assets/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
_ACTION_FIELDS = {
    ("threads", "archive"): frozenset({"archived"}),
    ("threads", "state"): frozenset({"state"}),
    ("threads", "close-archive"): frozenset(),
    ("approvals", "approve"): frozenset({"note"}),
    ("approvals", "reject"): frozenset({"reason"}),
    ("decisions", "resolve"): frozenset({"decision", "rationale", "must_preserve"}),
    ("jobs", "annotations"): frozenset({"path", "side", "line", "severity", "behavior_tag", "comment", "line_excerpt"}),
    ("jobs", "annotations/delete"): frozenset({"annotation_id"}),
    ("jobs", "annotations/submit-rework"): frozenset({"annotation_ids", "summary", "thread_id"}),
    ("jobs", "apply"): frozenset({"confirm"}),
    ("jobs", "revert"): frozenset({"confirm"}),
}


class _RequestError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _telemetry_filters(query: str) -> tuple[int | None, str | None]:
    windows: dict[str, int | None] = {"7": 7, "30": 30, "90": 90, "all": None}
    if len(query) > 512:
        raise _RequestError(400, "invalid_args", "Telemetry query is too long.")
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=2)
    except ValueError as exc:
        raise _RequestError(400, "invalid_args", "Invalid telemetry query.") from exc
    params = dict(pairs)
    if len(params) != len(pairs) or params.keys() - {"days", "backend"}:
        raise _RequestError(400, "invalid_args", "Unknown or repeated telemetry filter.")
    days = params.get("days", "30")
    if days not in windows:
        raise _RequestError(400, "invalid_args", "days must be 7, 30, 90 or all.")
    return windows[days], params.get("backend")


def _string(data: dict[str, Any], key: str, *, required: bool = False) -> str:
    value = data.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise _RequestError(400, "invalid_args", f"{key} must be a{' non-empty' if required else ''} string.")
    return value


def _run_action(
    store: JobStore, hub: HubStore, group: str, record_id: str, verb: str, body: dict[str, Any]
) -> Any:
    fields = _ACTION_FIELDS.get((group, verb))
    if fields is None:
        raise _RequestError(404, "not_found", "Unknown workbench action.")
    if body.keys() - fields:
        raise _RequestError(400, "invalid_args", "Unexpected action fields.")
    if group == "threads":
        return thread_action(hub, record_id, verb, body)
    if group == "approvals":
        if verb == "approve":
            return action_approve(hub, record_id, note=_string(body, "note"))
        return action_reject(hub, record_id, reason=_string(body, "reason"))
    if group == "decisions":
        pins = body.get("must_preserve")
        if pins is not None and (not isinstance(pins, list) or any(not isinstance(pin, str) for pin in pins)):
            raise _RequestError(400, "invalid_args", "must_preserve must be an array of strings.")
        return action_resolve_decision(
            hub, record_id, decision=_string(body, "decision", required=True),
            rationale=_string(body, "rationale"), must_preserve=pins,
        )
    if verb.startswith("annotations"):
        return action_annotations(store, hub, record_id, verb, body)
    if body.get("confirm") is not True:
        raise _RequestError(400, "confirmation_required", "Confirm the selected job action explicitly.")
    if verb == "apply":
        return action_apply_job(store, record_id)
    return action_revert_job(store, record_id)


class _WorkbenchServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self, bind_host: str, display_host: str, port: int, store: JobStore, hub: HubStore, token: str
    ) -> None:
        self.store = store
        self.hub = hub
        self.token = token
        self.stopping = threading.Event()
        self.sse_slots = threading.BoundedSemaphore(_MAX_SSE_CLIENTS)
        self.mutation = threading.Lock()
        super().__init__((bind_host, port), _WorkbenchHandler)
        actual_port = int(self.server_address[1])
        host = f"[{display_host}]" if ":" in display_host else display_host
        self.authority = host if actual_port == 80 else f"{host}:{actual_port}"
        self.url = f"http://{self.authority}"

    def get_request(self) -> tuple[socket.socket, Any]:
        request, address = super().get_request()
        request.settimeout(_SOCKET_TIMEOUT)
        return request, address

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stopping.set()
        super().server_close()


class _IPv6WorkbenchServer(_WorkbenchServer):
    address_family = socket.AF_INET6


class _WorkbenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "relaypass-ui"
    sys_version = ""

    @property
    def app(self) -> _WorkbenchServer:
        return cast(_WorkbenchServer, self.server)

    def log_message(self, format: str, *args: Any) -> None:
        # Request targets may hold local IDs; never emit them or credentials.
        pass

    def _headers(self, status: int, mime_type: str, length: int | None, *, close: bool = True) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime_type)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        self.send_header("X-Frame-Options", "DENY")
        if close:
            self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = close

    def _reply(self, status: int, payload: bytes, mime_type: str) -> None:
        self._headers(status, mime_type, len(payload))
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(payload)

    def _json(self, status: int, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self._reply(status, payload, "application/json; charset=utf-8")

    def _drain_small_body(self) -> None:
        # Windows Winsock sends TCP RST on close if small unread POST bytes remain buffered.
        if getattr(self, "_body_consumed", False) or getattr(self, "headers", None) is None:
            return
        if "Transfer-Encoding" in self.headers:
            return
        values = self.headers.get_all("Content-Length", [])
        if len(values) != 1 or re.fullmatch(r"[0-9]{1,10}", values[0]) is None:
            return
        size = int(values[0])
        if 0 < size <= _MAX_BODY * 2:
            try:
                self.rfile.read(size)
            except OSError:
                pass
            self._body_consumed = True

    def _error(self, status: int, code: str, message: str) -> None:
        self._drain_small_body()
        self._json(status, {"error": {"code": code, "message": message}})

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # The base parser uses this path before a route has been selected.
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "HTTP error"
        self._error(code, "http_error", phrase)

    def handle_expect_100(self) -> bool:
        self._error(417, "expectation_failed", "This local API does not use Expect: 100-continue.")
        return False

    def _check_origin(self, *, mutation: bool) -> None:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() != self.app.authority:
            raise _RequestError(403, "invalid_host", "Use the exact local workbench URL.")
        origins = self.headers.get_all("Origin", [])
        if origins and [origin.lower() for origin in origins] != [self.app.url]:
            raise _RequestError(403, "invalid_origin", "Only the workbench origin is allowed.")
        if mutation and not origins and (
            self.headers.get("Sec-Fetch-Site") is not None or self.headers.get("Sec-Fetch-Mode") is not None
        ):
            raise _RequestError(403, "invalid_origin", "Browser action requests must include the workbench origin.")

    def _check_fetch_site(self) -> None:
        sites = self.headers.get_all("Sec-Fetch-Site", [])
        if sites and (len(sites) != 1 or sites[0].lower() not in {"same-origin", "none"}):
            raise _RequestError(403, "invalid_origin", "Only the workbench origin is allowed.")

    def _check_token(self) -> None:
        tokens = self.headers.get_all("X-Relaypass-Token", [])
        auth = self.headers.get_all("Authorization", [])
        presented = ""
        if len(tokens) == 1 and not auth:
            presented = tokens[0]
        elif len(auth) == 1 and not tokens:
            scheme, sep, value = auth[0].partition(" ")
            if sep and scheme.lower() == "bearer":
                presented = value
        if not _TOKEN_CHARS.fullmatch(presented) or not hmac.compare_digest(presented, self.app.token):
            raise _RequestError(403, "invalid_token", "Missing or invalid local workbench token.")

    def _read_json(self) -> dict[str, Any]:
        if "Transfer-Encoding" in self.headers:
            raise _RequestError(400, "invalid_body", "Transfer-Encoding is not accepted.")
        values = self.headers.get_all("Content-Length", [])
        if len(values) != 1 or re.fullmatch(r"[0-9]{1,10}", values[0]) is None:
            raise _RequestError(411, "length_required", "One valid Content-Length is required.")
        size = int(values[0])
        if size > _MAX_BODY:
            raise _RequestError(413, "body_too_large", "Local workbench action body exceeds 64 KB.")
        if self.headers.get_content_type() != "application/json" or len(self.headers.get_all("Content-Type", [])) != 1:
            raise _RequestError(415, "invalid_content_type", "Send an application/json object.")
        raw = self.rfile.read(size)
        self._body_consumed = True
        if len(raw) != size:
            raise _RequestError(400, "invalid_body", "Incomplete JSON body.")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise _RequestError(400, "invalid_json", "Invalid UTF-8 JSON body.") from exc
        if not isinstance(data, dict):
            raise _RequestError(400, "invalid_json", "Expected a JSON object.")
        return data

    def _serve_asset(self, asset: tuple[str, str]) -> None:
        name, mime_type = asset
        try:
            data = files("relaypass").joinpath("ui_assets").joinpath(name).read_bytes()
        except FileNotFoundError as exc:
            raise _RequestError(404, "asset_not_found", "Workbench assets are missing from the installation.") from exc
        self._reply(200, data, mime_type)

    def _serve_get(self) -> None:
        self._check_origin(mutation=False)
        path, _, query = self.path.partition("?")
        if path in _ASSETS:
            self._serve_asset(_ASSETS[path])
        elif path == "/api/health":
            self._json(200, {"status": "ok"})
        elif path == "/api/bootstrap":
            self._check_fetch_site()
            self._json(200, {"token": self.app.token})
        elif path == "/api/snapshot":
            self._json(200, build_ui_state(self.app.store, self.app.hub))
        elif path == "/api/events":
            self._events()
        elif (detail := _DETAIL_ROUTE.fullmatch(path)) is not None or path in _HUB_ROUTES:
            self._check_fetch_site()
            self._check_token()
            view, ident = (detail[1][:-1], detail[2]) if detail else (_HUB_ROUTES[path], "")
            self._json(200, hub_view(self.app.store, self.app.hub, view, query, ident))
        elif (job := _XRAY_ROUTE.fullmatch(path)) is not None:
            self._json(200, build_job_xray(self.app.store, self.app.hub, job[1]))
        elif (lineage := _LINEAGE_ROUTE.fullmatch(path)) is not None:
            if query:
                raise _RequestError(400, "invalid_args", "Lineage does not accept filters.")
            self._json(200, build_job_lineage(self.app.store, self.app.hub, lineage[1]))
        elif path == "/api/telemetry":
            days, backend = _telemetry_filters(query)
            self._json(200, build_ui_telemetry(self.app.store, days=days, backend=backend))
        else:
            raise _RequestError(404, "not_found", "Unknown workbench route.")

    def _serve_post(self) -> None:
        self._check_origin(mutation=True)
        self._check_fetch_site()
        self._check_token()
        if self.path == "/api/threads/prune":
            body = self._read_json()
            if not self.app.mutation.acquire(blocking=False):
                raise _RequestError(409, "action_busy", "Another local workbench action is running.")
            try:
                data = prune_threads_action(self.app.store, self.app.hub, body)
            finally:
                self.app.mutation.release()
            self._json(200, data)
            return
        action = _ACTION_ROUTE.fullmatch(self.path)
        if action is None or (action[1], action[3]) not in _ACTION_FIELDS:
            raise _RequestError(404, "not_found", "Unknown workbench action.")
        if action[3].startswith("annotations"):
            if not self.headers.get("Origin"):
                raise _RequestError(403, "invalid_origin", "Workbench origin required.")
            if not self.headers.get("Authorization"):
                raise _RequestError(403, "invalid_token", "Bearer authentication required.")
        body = self._read_json()
        if not self.app.mutation.acquire(blocking=False):
            raise _RequestError(409, "action_busy", "Another local workbench action is running.")
        try:
            data = _run_action(self.app.store, self.app.hub, action[1], action[2], action[3], body)
        finally:
            self.app.mutation.release()
        self._json(200, data)

    def _serve(self, request: Callable[[], None]) -> None:
        self._body_consumed = False
        try:
            request()
        except _RequestError as exc:
            self._error(exc.status, exc.code, str(exc))
        except RelayError as exc:
            error = exc.to_dict()
            status = 404 if exc.code.endswith("_not_found") else 400 if exc.code.startswith("invalid_") else 409
            message = str(error.get("message", exc.code))[:4000]
            if self.path.startswith(("/api/threads", "/api/inbox", "/api/artifacts", "/api/tunnel")):
                message = "The requested Hub or tunnel operation could not be completed."
            if "/annotations" in self.path:
                message = "The annotation action could not be completed."
            self._error(status, exc.code, message)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except TimeoutError:
            self._error(408, "request_timeout", "The request did not finish in time.")
        except Exception:
            self._error(500, "internal_error", "The local workbench could not complete this request.")

    def do_GET(self) -> None:
        self._serve(self._serve_get)

    def do_HEAD(self) -> None:
        # HEAD is limited to static resources and health, and performs no action.
        path = self.path.partition("?")[0]
        if path in _ASSETS or path == "/api/health":
            self.do_GET()
        else:
            self._serve(self._unsupported)

    def do_POST(self) -> None:
        self._serve(self._serve_post)

    def do_OPTIONS(self) -> None:
        self._serve(self._unsupported)

    def _unsupported(self) -> None:
        self._check_origin(mutation=False)
        raise _RequestError(405, "method_not_allowed", "This method is not supported.")

    def _events(self) -> None:
        if not self.app.sse_slots.acquire(blocking=False):
            raise _RequestError(503, "stream_limit", "Too many workbench event streams.")
        try:
            initial = compute_state_revision(self.app.store, self.app.hub)
            try:
                self._headers(200, "text/event-stream; charset=utf-8", None)
                self._write_state(initial)
                self._event_loop(initial)
            except OSError:
                self.close_connection = True
        finally:
            self.app.sse_slots.release()

    def _write_state(self, revision: str) -> None:
        payload = json.dumps({"revision": revision}, ensure_ascii=True, separators=(",", ":"))
        self.wfile.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
        self.wfile.flush()

    def _event_loop(self, revision: str) -> None:
        now = time.monotonic()
        deadline = now + _SSE_LIFETIME
        heartbeat = now + _SSE_HEARTBEAT
        while not self.app.stopping.wait(_SSE_INTERVAL):
            now = time.monotonic()
            if now >= deadline:
                return
            try:
                newest = compute_state_revision(self.app.store, self.app.hub)
            except Exception:
                # The response has started. Close rather than emit a second HTTP response.
                return
            if newest != revision:
                self._write_state(newest)
                revision = newest
                heartbeat = now + _SSE_HEARTBEAT
            elif heartbeat <= now:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                heartbeat = now + _SSE_HEARTBEAT


def create_ui_server(
    store: JobStore,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    token: str | None = None,
) -> _WorkbenchServer:
    """Bind a local workbench without initiating serving or opening a browser."""
    if host not in _LOOPBACK:
        raise RelayError("unsafe_config", "The workbench binds only 127.0.0.1, ::1 or localhost.")
    if type(port) is not int or not 0 <= port <= 65535:
        raise RelayError("invalid_args", "--port must be between 0 and 65535.")
    if token is None:
        token = secrets.token_urlsafe(24)
    if not isinstance(token, str) or _TOKEN_CHARS.fullmatch(token) is None:
        raise RelayError("invalid_args", "--token must be 24–128 URL-safe ASCII characters.")
    maker = _IPv6WorkbenchServer if host == "::1" else _WorkbenchServer
    try:
        return maker(_LOOPBACK[host], host, port, store, HubStore(store.root), token)
    except OSError as exc:
        raise RelayError("ui_bind_failed", f"Could not bind the local workbench: {exc}") from exc


def add_ui_subparser(sub: Any, add_common_store_args: Callable[[argparse.ArgumentParser], None]) -> None:
    parser = sub.add_parser("ui", help="Serve the local relaypass workbench")
    add_common_store_args(parser)
    parser.add_argument("--host", default="127.0.0.1", help="Local bind host: 127.0.0.1, ::1, or localhost")
    parser.add_argument("--port", type=int, default=0, help="Local bind port (default 0: choose a free port)")
    parser.add_argument("--open", action=argparse.BooleanOptionalAction, default=False, help="Open the local URL")
    parser.add_argument("--token", default=None, help="Explicit session token (default: generate a random token)")
    parser.add_argument("--notify", action="store_true", help="Send desktop alerts for new decisions and approvals")


def _watch_tickets(server: _WorkbenchServer, notifier: TicketNotifier) -> None:
    while not server.stopping.wait(2.0):
        notifier.poll()


def _open_browser(url: str) -> None:
    try:
        opened = webbrowser.open(url)
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        print("Could not open a browser. Open the printed local workbench URL.", file=sys.stderr)


def run_ui_command(args: argparse.Namespace, store: JobStore) -> int:
    with create_ui_server(store, host=args.host, port=args.port, token=args.token) as server:
        if args.notify:
            notifier = TicketNotifier(server.hub)
            threading.Thread(target=_watch_tickets, args=(server, notifier), daemon=True).start()
        print(json.dumps({"url": server.url}), flush=True)
        if args.open:
            threading.Thread(target=_open_browser, args=(server.url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
