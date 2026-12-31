"""Zero-dependency JSON-RPC 2.0 MCP stdio server for relaypass."""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from collections.abc import Callable
from typing import Any, BinaryIO

from . import __version__
from .core import RelayError
from .hub_store import HubStore
from .hub_workbench import build_handoff_prompt
from .mcp_async import AsyncJobManager
from .mcp_policy import FlowCache, McpPolicy, approval_required_action, check_resource_policy, check_tool_policy
from .mcp_profiles import filter_tool_definitions
from .mcp_prompts import get_prompt, list_prompt_definitions
from .mcp_resources import list_job_resources, list_resource_templates, read_job_resource
from .mcp_tools import dispatch_tool_call, list_tool_definitions
from .store import JobStore

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
SERVER_INSTRUCTIONS = (
    "Inspect collaboration context with relaypass_thread_get, relaypass_decisions, relaypass_inbox, and bounded "
    "repository tools (relaypass_repo_status, relaypass_repo_diff supporting commit ranges via base_ref=\"revA..revB\" "
    "or base_ref plus head_ref, relaypass_repo_read).\n"
    "When the user authorizes reviewing or resolving a pending decision ticket (unless explicitly asked for read-only "
    "review), complete the full atomic writeback loop via relaypass_submit_decision with message_body, "
    "idempotency_key, and review_target plus scope_paths (or expected_head), and confirm the returned persisted state "
    "(decision_id, message_id, thread_state, writeback_verified, verified_head, head_verification_mode).\n"
    "When concurrent unrelated commits advance repo HEAD while reviewed files are unchanged, pass review_target and "
    "scope_paths (or rely on ticket-pinned review_target/scope_paths) so relaypass_submit_decision verifies ancestor "
    "lineage and zero diff mechanically instead of falling back to non-atomic relaypass_post_message.\n"
    "Fail closed: never approve or pass when evidence is missing, reviewed target/scope drifted or diverged from HEAD, "
    "or blocking P0/P1 findings remain; never close unrelated pending decisions without explicit instruction; a code "
    "review pass never implies execution or merge authorization."
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_CONTENT_LENGTH_PREFIX = b"content-length:"
_PHASE_PROGRESS_TARGETS = {
    "worker_started": 15,
    "gate_checked": 35,
    "verify_started": 45,
    "verify_completed": 55,
    "review_started": 65,
    "review_completed": 85,
    "completed": 95,
    "flow_started": 10,
    "flow_completed": 95,
}


def _error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _text(payload: dict[str, Any]) -> list[dict[str, str]]:
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]


def _progress_token(params: dict[str, Any]) -> str | int | None:
    metadata = params.get("_meta")
    if not isinstance(metadata, dict):
        return None
    token = metadata.get("progressToken")
    if isinstance(token, (str, int)) and not isinstance(token, bool) and token != "":
        return token
    return None


def _notify_progress(
    notify: Callable[[dict[str, Any]], None] | None,
    token: str | int | None,
    progress: int,
    message: str,
) -> None:
    if notify is None or token is None:
        return
    notify({
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progressToken": token, "progress": progress, "total": 100, "message": message},
    })


def _progress_message(name: str, event: dict[str, Any]) -> str:
    parts = [f"{name}: {event.get('event')}"]
    for field, label in (("stage", "stage"), ("round_index", "round"), ("verdict", "verdict"), ("passed", "passed")):
        if field in event:
            parts.append(f"{label}={event[field]}")
    return " ".join(parts)


def _progress_reporter(
    name: str, notify: Callable[[dict[str, Any]], None], token: str | int
) -> Callable[[dict[str, Any]], None]:
    lock = threading.Lock()
    current = 0

    def on_event(event: dict[str, Any]) -> None:
        nonlocal current
        event_type = str(event.get("event") or "")
        with lock:
            target = _PHASE_PROGRESS_TARGETS.get(event_type)
            if event_type == "fix_round_started":
                target = min(92, current + 5)
            elif event_type == "step_started":
                target = min(85, current + 10)
            elif event_type in ("step_completed", "step_skipped_resumed", "step_failed"):
                target = min(90, current + 10)
            if target is None or current >= 95:
                return
            current = min(95, max(current + 1, target))
            _notify_progress(notify, token, current, _progress_message(name, event))

    return on_event


class RelaypassMcpServer:
    """Handles one decoded JSON-RPC 2.0 message at a time; transport framing lives in `serve_stdio`.

    A failed tool call is reported two ways: an unknown tool name is a JSON-RPC `-32602` Invalid params
    error, while any other `RelayError` is a successful JSON-RPC response whose MCP result has `isError: True`.
    """

    def __init__(
        self,
        store: JobStore | None = None,
        *,
        server_name: str = "relaypass",
        server_version: str | None = None,
        notify: Callable[[dict[str, Any]], None] | None = None,
        policy: McpPolicy | None = None,
        async_manager: AsyncJobManager | None = None,
    ):
        self.store = store if store is not None else JobStore()
        self.server_name = server_name
        self.server_version = server_version if server_version is not None else __version__
        self.notify = notify
        self.policy = policy
        self.async_manager = async_manager if async_manager is not None else AsyncJobManager()

    def handle_message(
        self,
        message: dict[str, Any],
        *,
        notify: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(None, INVALID_REQUEST, "Invalid Request")
        method: str = message["method"]
        if "id" not in message:
            return None
        request_id = message["id"]
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'params' must be an object")
        if method == "initialize":
            return _result(request_id, self._initialize(params or {}))
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            tools = list_tool_definitions()
            if self.policy is not None:
                tools = filter_tool_definitions(tools, self.policy.tool_profile)
            return _result(request_id, {"tools": tools})
        if method == "tools/call":
            return self._call_tool(request_id, params or {}, notify if notify is not None else self.notify)
        if method == "resources/list":
            resources = list_job_resources(self.store)
            if self.policy is not None and self.policy.allowed_roots:
                resources = [r for r in resources if self._resource_allowed(r.get("uri", ""))]
            return _result(request_id, {"resources": resources})
        if method == "resources/templates/list":
            return _result(request_id, {"resourceTemplates": list_resource_templates()})
        if method == "resources/read":
            return self._read_resource(request_id, params or {})
        if method == "prompts/list":
            return _result(request_id, {"prompts": list_prompt_definitions()})
        if method == "prompts/get":
            return self._get_prompt(request_id, params or {})
        return _error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"listChanged": False, "subscribe": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": self.server_name, "version": self.server_version},
            "instructions": SERVER_INSTRUCTIONS,
        }

    def _call_tool(
        self,
        request_id: Any,
        params: dict[str, Any],
        notify: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'name' must be a string")
        arguments = params.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'arguments' must be an object")
        token = _progress_token(params)
        _notify_progress(notify, token, 0, f"Starting {name}")
        on_event = _progress_reporter(name, notify, token) if notify is not None and token is not None else None
        # Stray stdout writes from a tool must land on stderr, never on the JSON-RPC transport stream.
        flow_cache: FlowCache = {}
        try:
            if self.policy is not None:
                check_tool_policy(self.policy, self.store, name, arguments, flow_cache=flow_cache)
                gate = approval_required_action(self.policy, name, arguments, flow_cache=flow_cache)
                if gate is not None:
                    payload = self._pause_for_approval(name, arguments, gate[0], gate[1])
                    _notify_progress(notify, token, 100, f"Waiting approval for {name}")
                    return _result(
                        request_id,
                        {"content": _text(payload), "structuredContent": payload, "isError": False},
                    )
            with contextlib.redirect_stdout(sys.stderr):
                payload = dispatch_tool_call(
                    self.store, name, arguments, on_event=on_event, async_manager=self.async_manager,
                    flow_cache=flow_cache,
                    allowed_roots=self.policy.allowed_roots if self.policy is not None else (),
                )
        except RelayError as exc:
            _notify_progress(notify, token, 100, f"Failed {name}")
            if exc.code == "unknown_tool":
                return _error(request_id, INVALID_PARAMS, exc.message, exc.to_dict())
            return _result(
                request_id, {"content": _text({"error": exc.to_dict()}), "isError": True}
            )
        except Exception:
            _notify_progress(notify, token, 100, f"Failed {name}")
            raise
        _notify_progress(notify, token, 100, f"Completed {name}")
        return _result(
            request_id,
            {"content": _text(payload), "structuredContent": payload, "isError": False},
        )

    def _pause_for_approval(
        self, name: str, arguments: dict[str, Any] | None, action: str, summary: str
    ) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        raw_inner = args.get("arguments")
        inner: dict[str, Any] = raw_inner if name == "relaypass_dispatch" and isinstance(raw_inner, dict) else args
        raw_job = inner.get("job_id")
        job_id = raw_job if isinstance(raw_job, str) and raw_job else None
        raw_thread = inner.get("thread_id")
        thread_id = raw_thread if isinstance(raw_thread, str) and raw_thread else None
        hub = HubStore(self.store.root)
        approval = hub.request_approval(
            action=action,
            summary=summary,
            requested_by="remote_mcp",
            thread_id=thread_id,
            job_id=job_id,
            payload={"tool": name, "arguments": args},
        )
        aid = approval["approval_id"]
        return {
            "status": "waiting_approval",
            "approval": approval,
            "handoff_prompt": build_handoff_prompt("approval", aid, thread_id),
            "hint": f"Run locally: relaypass approve {aid}",
        }

    def _get_prompt(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'name' must be a string")
        try:
            return _result(request_id, get_prompt(name, params.get("arguments")))
        except RelayError as exc:
            return _error(request_id, INVALID_PARAMS, exc.message, exc.to_dict())

    def _resource_allowed(self, uri: str) -> bool:
        if self.policy is None:
            return True
        try:
            check_resource_policy(self.policy, self.store, uri)
            return True
        except RelayError:
            return False

    def _read_resource(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'uri' must be a string")
        try:
            if self.policy is not None:
                check_resource_policy(self.policy, self.store, uri)
            return _result(request_id, read_job_resource(self.store, uri))
        except RelayError as exc:
            return _error(request_id, INVALID_PARAMS, exc.message, exc.to_dict())


def _read_line(stream: BinaryIO) -> bytes:
    return stream.readline()


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Return exactly `size` bytes, or b"" when the stream ends before the declared length."""
    data = b""
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return b""
        data += chunk
        remaining -= len(chunk)
    return data


def _read_message(stream: BinaryIO) -> tuple[bytes, bool] | None:
    """Read the next raw message body and whether it arrived with Content-Length framing; None at clean EOF.

    An unreadable Content-Length or a body shorter than it declares yields an empty body, which is never
    valid JSON, so the caller still answers with a parse error in the framing the client used.
    """
    while True:
        line = _read_line(stream)
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.lower().startswith(_CONTENT_LENGTH_PREFIX):
            return stripped, False
        length = -1
        header = stripped
        while header:
            name, _, value = header.partition(b":")
            if name.strip().lower() == b"content-length":
                with contextlib.suppress(ValueError):
                    length = int(value.strip())
            header = _read_line(stream).strip()
        if length < 0:
            return b"", True
        return _read_exact(stream, length), True


def _encode(response: dict[str, Any]) -> bytes:
    return json.dumps(response, ensure_ascii=False).encode("utf-8")


def serve_stdio(server: RelaypassMcpServer, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Serve JSON-RPC over binary stdio until EOF, replying in the framing each message arrived in."""
    source = stdin if stdin is not None else sys.stdin.buffer
    target = stdout if stdout is not None else sys.stdout.buffer
    write_lock = threading.Lock()

    def _send(payload: dict[str, Any], framed: bool) -> None:
        data = _encode(payload)
        with write_lock:
            if framed:
                target.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
            else:
                target.write(data + b"\n")
            target.flush()

    while True:
        request_id: Any = None
        framed = False
        try:
            message = _read_message(source)
            if message is None:
                return 0
            body, framed = message
            request: Any = json.loads(body.decode("utf-8"))
            if isinstance(request, dict):
                request_id = request.get("id")

            def notify(payload: dict[str, Any]) -> None:
                _send(payload, framed)

            response = server.handle_message(request, notify=notify)
        except ValueError as exc:
            response = _error(None, PARSE_ERROR, "Parse error", {"detail": str(exc)})
        except Exception as exc:
            # A tool raising unexpectedly must never take down the transport loop.
            response = _error(request_id, INTERNAL_ERROR, "Internal error", {"detail": str(exc)})
        if response is None:
            continue
        _send(response, framed)


def main() -> int:
    return serve_stdio(RelaypassMcpServer())


if __name__ == "__main__":
    raise SystemExit(main())
