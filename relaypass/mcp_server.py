"""Zero-dependency JSON-RPC 2.0 MCP stdio server for relaypass."""

from __future__ import annotations

import contextlib
import json
import sys
from typing import Any, BinaryIO

from . import __version__
from .core import RelayError
from .mcp_resources import list_job_resources, read_job_resource
from .mcp_tools import dispatch_tool_call, list_tool_definitions
from .store import JobStore

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_CONTENT_LENGTH_PREFIX = b"content-length:"


def _error(request_id: Any, code: int, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _text(payload: dict[str, Any]) -> list[dict[str, str]]:
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]


class RelaypassMcpServer:
    """Handles one decoded JSON-RPC 2.0 message at a time; transport framing lives in `serve_stdio`.

    A failed tool call is reported two ways: an unknown tool name is a JSON-RPC `-32602` Invalid params
    error, while any other `RelayError` is a successful JSON-RPC response whose MCP result has `isError: True`.
    """

    def __init__(self, store: JobStore | None = None, *, server_name: str = "relaypass", server_version: str | None = None):
        self.store = store if store is not None else JobStore()
        self.server_name = server_name
        self.server_version = server_version if server_version is not None else __version__

    def handle_message(self, message: dict[str, Any]) -> dict[str, Any] | None:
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
            return _result(request_id, {"tools": list_tool_definitions()})
        if method == "tools/call":
            return self._call_tool(request_id, params or {})
        if method == "resources/list":
            return _result(request_id, {"resources": list_job_resources(self.store)})
        if method == "resources/read":
            return self._read_resource(request_id, params or {})
        return _error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"listChanged": False, "subscribe": False},
            },
            "serverInfo": {"name": self.server_name, "version": self.server_version},
        }

    def _call_tool(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'name' must be a string")
        arguments = params.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'arguments' must be an object")
        # Stray stdout writes from a tool must land on stderr, never on the JSON-RPC transport stream.
        with contextlib.redirect_stdout(sys.stderr):
            try:
                payload = dispatch_tool_call(self.store, name, arguments)
            except RelayError as exc:
                if exc.code == "unknown_tool":
                    return _error(request_id, INVALID_PARAMS, exc.message, exc.to_dict())
                return _result(
                    request_id, {"content": _text({"error": exc.to_dict()}), "isError": True}
                )
        return _result(
            request_id,
            {"content": _text(payload), "structuredContent": payload, "isError": False},
        )

    def _read_resource(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str):
            return _error(request_id, INVALID_PARAMS, "Invalid params: 'uri' must be a string")
        try:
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
            response = server.handle_message(request)
        except ValueError as exc:
            response = _error(None, PARSE_ERROR, "Parse error", {"detail": str(exc)})
        except Exception as exc:
            # A tool raising unexpectedly must never take down the transport loop.
            response = _error(request_id, INTERNAL_ERROR, "Internal error", {"detail": str(exc)})
        if response is None:
            continue
        data = _encode(response)
        if framed:
            target.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        else:
            target.write(data + b"\n")
        target.flush()


def main() -> int:
    return serve_stdio(RelaypassMcpServer())


if __name__ == "__main__":
    raise SystemExit(main())
