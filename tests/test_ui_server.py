"""Integration and security tests for the loopback relaypass ui HTTP/SSE server."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from relaypass.cli_parsers import build_parser
from relaypass.core import RelayError
from relaypass.hub_store import HubStore
from relaypass.store import JobStore
from relaypass.ui_api import build_job_xray, build_ui_state
from relaypass.ui_server import create_ui_server

SAMPLE_PATCH = """diff --git a/hello.txt b/hello.txt
index e69de29..3b18e51 100644
--- a/hello.txt
+++ b/hello.txt
@@ -0,0 +1 @@
+hello world
"""


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


class UiServerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = JobStore(self.root / "state")
        self.hub = HubStore(self.store.root)
        self.server = create_ui_server(self.store, host="127.0.0.1", port=0)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def _base_headers(self, *, token: str | None = None, bearer: bool = False) -> dict[str, str]:
        hdrs = {
            "Host": self.server.authority,
            "Origin": self.server.url,
            "Content-Type": "application/json",
        }
        if token is not None:
            if bearer:
                hdrs["Authorization"] = f"Bearer {token}"
            else:
                hdrs["X-Relaypass-Token"] = token
        return hdrs

    def _seed_job(self, job_id: str, *, patch_text: str = SAMPLE_PATCH, **extra: Any) -> Path:
        patch_path = self.store.job_dir(job_id) / "changes.patch"
        self.store.create_job({
            "job_id": job_id,
            "state": "awaiting_review",
            "use_worktree": True,
            "source_cwd": str(self.root / "repo"),
            "cwd": str(self.root / "repo"),
            "touched_files": ["hello.txt"],
            "patch_path": str(patch_path),
            "rounds": [{"gate": {"passed": True}}],
            **extra,
        })
        patch_path.write_text(patch_text, encoding="utf-8", newline="\n")
        return patch_path

    def test_config_validation_and_cli_parser(self) -> None:
        with self.assertRaises(RelayError) as non_lb:
            create_ui_server(self.store, host="0.0.0.0")
        self.assertEqual(non_lb.exception.code, "unsafe_config")

        with self.assertRaises(RelayError) as bad_port:
            create_ui_server(self.store, port=70000)
        self.assertEqual(bad_port.exception.code, "invalid_args")

        with self.assertRaises(RelayError) as bad_token:
            create_ui_server(self.store, token="short")
        self.assertEqual(bad_token.exception.code, "invalid_args")

        parser = build_parser()
        args = parser.parse_args(["ui", "--host", "127.0.0.1", "--port", "8765", "--no-open"])
        self.assertEqual(args.command, "ui")
        self.assertEqual(args.host, "127.0.0.1")
        self.assertEqual(args.port, 8765)
        self.assertFalse(args.open)

    def test_static_assets_csp_headers_and_whitelist(self) -> None:
        for route, expected_mime in (
            ("/", "text/html"),
            ("/favicon.svg", "image/svg+xml"),
            ("/assets/styles.css", "text/css"),
            ("/assets/app.js", "text/javascript"),
        ):
            status, headers, body = _http_request("127.0.0.1", self.port, "GET", route)
            self.assertEqual(status, 200, route)
            self.assertIn(expected_mime, headers["content-type"])
            self.assertEqual(headers["cache-control"], "no-store")
            self.assertEqual(headers["x-content-type-options"], "nosniff")
            self.assertEqual(headers["x-frame-options"], "DENY")
            self.assertEqual(headers["referrer-policy"], "no-referrer")
            self.assertIn("script-src 'self'", headers["content-security-policy"])
            self.assertNotIn("unsafe-inline", headers["content-security-policy"])
            self.assertNotIn(self.server.token.encode("ascii"), body)
            if route == "/":
                html = body.decode("utf-8")
                self.assertNotIn("http://", html)
                self.assertNotIn("https://", html)
                self.assertNotIn("<style", html.lower())

        status, _, body = _http_request("127.0.0.1", self.port, "HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")

        for bad_route in ("/assets/../ui_server.py", "/assets/unknown.js", "/api/unknown"):
            status, _, _ = _http_request("127.0.0.1", self.port, "GET", bad_route)
            self.assertEqual(status, 404, bad_route)

        status, _, _ = _http_request("127.0.0.1", self.port, "OPTIONS", "/")
        self.assertEqual(status, 405)

    def test_security_gates_host_origin_token_and_body_limits(self) -> None:
        # Bad Host
        status, _, body = _http_request(
            "127.0.0.1", self.port, "GET", "/api/health", headers={"Host": "evil.example:80"}
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_host")

        # Bad Origin
        status, _, body = _http_request(
            "127.0.0.1",
            self.port,
            "GET",
            "/api/snapshot",
            headers={"Host": self.server.authority, "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_origin")

        # Cross-site Sec-Fetch-Site blocked on bootstrap
        status, _, body = _http_request(
            "127.0.0.1",
            self.port,
            "GET",
            "/api/bootstrap",
            headers={"Host": self.server.authority, "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_origin")

        # Fetch genuine token
        status, _, body = _http_request(
            "127.0.0.1",
            self.port,
            "GET",
            "/api/bootstrap",
            headers={"Host": self.server.authority, "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 200)
        token = json.loads(body)["token"]
        self.assertEqual(token, self.server.token)

        self._seed_job("job-sec")
        with patch("relaypass.ui_api.apply_job_patch") as mock_apply:
            # Missing token
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=self._base_headers(), body=b'{"confirm":true}',
            )
            self.assertEqual(status, 403)

            # Wrong token
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=self._base_headers(token="X" * 32), body=b'{"confirm":true}',
            )
            self.assertEqual(status, 403)

            # Browser Sec-Fetch-Mode without Origin
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers={
                    "Host": self.server.authority,
                    "Sec-Fetch-Mode": "cors",
                    "X-Relaypass-Token": token,
                    "Content-Type": "application/json",
                },
                body=b'{"confirm":true}',
            )
            self.assertEqual(status, 403)

            # Wrong content-type
            hdrs = self._base_headers(token=token)
            hdrs["Content-Type"] = "text/plain"
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=hdrs, body=b'{"confirm":true}',
            )
            self.assertEqual(status, 415)

            # Oversized body (> 64KB)
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=self._base_headers(token=token), body=b'{"confirm":"' + (b"a" * 65_000) + b'"}',
            )
            self.assertEqual(status, 413)

            # Missing confirm
            status, _, body = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=self._base_headers(token=token), body=b"{}",
            )
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["error"]["code"], "confirmation_required")

            # Unexpected field
            status, _, _ = _http_request(
                "127.0.0.1", self.port, "POST", "/api/jobs/job-sec/apply",
                headers=self._base_headers(token=token), body=b'{"confirm":true,"target_cwd":"/tmp"}',
            )
            self.assertEqual(status, 400)

            mock_apply.assert_not_called()

    def test_inbox_and_xray_http_roundtrip_and_real_git_apply(self) -> None:
        thread = self.hub.create_thread(title="Phase 1 UI", goal="Ship workbench")
        tid = thread["thread_id"]
        dec = self.hub.request_decision(tid, question="Choose layout", requested_by="worker", options=["Wide", "Compact"])
        app_ok = self.hub.request_approval(action="apply", summary="Apply patch", thread_id=tid)
        app_no = self.hub.request_approval(action="revert", summary="Revert patch", thread_id=tid)

        # Create a real temporary git repo to exercise genuine git apply end-to-end
        repo = self.root / "real_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
        (repo / "hello.txt").write_text("", encoding="utf-8")
        subprocess.run(["git", "add", "hello.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        self._seed_job("job-real", source_cwd=str(repo), cwd=str(repo))

        token = self.server.token
        status, _, snap_raw = _http_request("127.0.0.1", self.port, "GET", "/api/snapshot")
        self.assertEqual(status, 200)
        snap = json.loads(snap_raw)
        self.assertEqual(len(snap["inbox"]), 3)

        status, _, thr_raw = _http_request(
            "127.0.0.1", self.port, "GET", f"/api/threads/{tid}", headers=self._base_headers(token=token),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(thr_raw)["thread_id"], tid)

        status, _, xray_raw = _http_request("127.0.0.1", self.port, "GET", "/api/jobs/job-real/xray")
        self.assertEqual(status, 200)
        xray = json.loads(xray_raw)
        self.assertEqual(xray["gate_state"], "PASS")
        self.assertEqual(xray["files"][0]["path"], "hello.txt")

        # Approve via X-Relaypass-Token
        status, _, body = _http_request(
            "127.0.0.1", self.port, "POST", f"/api/approvals/{app_ok['approval_id']}/approve",
            headers=self._base_headers(token=token), body=b'{"note":"looks good"}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "approved")

        # Reject via Authorization: Bearer
        status, _, body = _http_request(
            "127.0.0.1", self.port, "POST", f"/api/approvals/{app_no['approval_id']}/reject",
            headers=self._base_headers(token=token, bearer=True), body=b'{"reason":"not yet"}',
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "rejected")

        # Resolve decision
        status, _, body = _http_request(
            "127.0.0.1", self.port, "POST", f"/api/decisions/{dec['decision_id']}/resolve",
            headers=self._base_headers(token=token),
            body=json.dumps({"decision": "Wide", "rationale": "better diff", "must_preserve": ["zero cdn"]}).encode(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "resolved")

        # Real git apply through HTTP endpoint
        status, _, body = _http_request(
            "127.0.0.1", self.port, "POST", "/api/jobs/job-real/apply",
            headers=self._base_headers(token=token), body=b'{"confirm":true}',
        )
        self.assertEqual(status, 200, body.decode("utf-8", errors="replace"))
        self.assertEqual((repo / "hello.txt").read_text(encoding="utf-8"), "hello world\n")

        # Tampered patch_path outside job dir fails closed
        outside = self.root / "outside.patch"
        outside.write_text(SAMPLE_PATCH, encoding="utf-8")
        self._seed_job("job-tampered", patch_path=str(outside))
        status, _, body = _http_request(
            "127.0.0.1", self.port, "POST", "/api/jobs/job-tampered/apply",
            headers=self._base_headers(token=token), body=b'{"confirm":true}',
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["error"]["code"], "patch_not_found")

    def test_sse_pushes_revision_updates_and_closes_on_shutdown(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/events", headers={"Host": self.server.authority})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))

        def read_event() -> dict[str, Any]:
            while True:
                line = resp.readline()
                if not line:
                    raise AssertionError("SSE stream closed before event")
                text = line.decode("utf-8").strip()
                if text.startswith("data: "):
                    return json.loads(text[6:])

        first = read_event()
        self.assertIn("revision", first)

        # Mutate HubStore and confirm a new revision event arrives
        self.hub.create_thread(title="SSE trigger")
        second = read_event()
        self.assertNotEqual(first["revision"], second["revision"])

    def test_secret_redaction_and_verify_failed_gate(self) -> None:
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        patch_with_secret = SAMPLE_PATCH.replace("hello world", f"token={secret}")
        self._seed_job(
            "job-secret",
            patch_text=patch_with_secret,
            state="verify_failed",
            rounds=[{"gate": {"passed": True}}],
            last_verify={"passed": False, "summary": f"leaked {secret}"},
        )
        state = build_ui_state(self.store, self.hub)
        self.assertNotIn(secret, json.dumps(state))
        xray = build_job_xray(self.store, self.hub, "job-secret")
        self.assertEqual(xray["gate_state"], "VERIFY_FAILED")
        self.assertNotIn(secret, json.dumps(xray))

    def test_ipv6_loopback_when_supported(self) -> None:
        if not socket.has_ipv6:
            self.skipTest("IPv6 not supported")
        try:
            srv = create_ui_server(self.store, host="::1", port=0)
        except RelayError:
            self.skipTest("IPv6 loopback unavailable on host")
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        try:
            status, _, body = _http_request("::1", port, "GET", "/api/health", headers={"Host": srv.authority})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"status": "ok"})
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
