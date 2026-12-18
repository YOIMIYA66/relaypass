"""Workbench telemetry and lineage tests using only disposable local state."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, Iterator

from relaypass.core import RelayError
from relaypass.hub_store import HubStore
from relaypass.stats import collect_stats
from relaypass.store import JobStore
from relaypass.ui_server import create_ui_server
from relaypass.ui_telemetry import build_job_lineage, build_ui_telemetry


@contextmanager
def _serve(store: JobStore) -> Iterator[tuple[str, int, str]]:
    with create_ui_server(store) as server:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            yield "127.0.0.1", int(server.server_address[1]), server.url
        finally:
            server.shutdown()
            server_thread.join(timeout=5)
            if server_thread.is_alive():
                raise AssertionError("Workbench server did not shut down")


def _get(
    address: tuple[str, int, str], path: str, headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    host, port, _url = address
    client = HTTPConnection(host, port, timeout=5)
    try:
        client.request("GET", path, headers=headers or {})
        response = client.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        client.close()


class WorkbenchTelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.store = JobStore(Path(state.name))
        self.hub = HubStore(self.store.root)

    def _job(
        self, job_id: str, *, rounds: list[dict[str, Any]],
        days_ago: int = 0, backend: str = "demo-alpha", **fields: Any,
    ) -> None:
        stamp = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        self.store.create_job({
            "job_id": job_id, "backend": backend, "state": "completed",
            "created_at": stamp, "updated_at": stamp, "rounds": rounds, **fields,
        })

    def _round_chain(self) -> list[dict[str, Any]]:
        # An inert look-alike assembled at runtime to test display redaction.
        sample = "AK" + "IA" + "0" * 16
        return [
            {"kind": "worker", "round_index": 1, "timestamp": "2000-01-01T00:00:00+00:00",
             "gate": {"passed": False, "violations": [f"Fixture text contains {sample}"]}},
            {"kind": "reply", "round_index": 2, "timestamp": "2000-01-01T00:01:00+00:00",
             "gate": {"passed": True}, "duration_ms": 42},
            {"kind": "reviewer", "round_index": 3, "timestamp": "2000-01-01T00:02:00+00:00",
             "verdict": "PASS"},
        ]

    def test_lineage_joins_rounds_and_hub_without_double_counting_reviews(self) -> None:
        self._job(
            "lineage", rounds=self._round_chain(),
            last_review={"round_index": 3, "resumed": True},
            last_verify={"passed": True, "commands_count": 2},
            external_reviews=[{"verdict": "CHANGES_REQUESTED", "summary": "mirror only"}],
        )
        tid = self.hub.create_thread(
            title="Review fixture", job_id="lineage", must_preserve=["No new dependency"],
        )["thread_id"]
        did = self.hub.request_decision(tid, question="Keep scope?", requested_by="fixture")["decision_id"]
        self.hub.submit_decision(did, decision="Keep scope", decided_by="operator", must_preserve=["Keep scope"])
        self.hub.record_external_review(
            job_id="lineage", thread_id=tid, reviewer="fixture", verdict="CHANGES_REQUESTED",
            summary="One useful follow-up", findings=["[P1] Fix result", "[P3] Polish label", "[P1] Fix result"],
            blocking_findings=["[P1] Fix result"], must_preserve=["Keep scope", "Preserve tests"],
        )
        result = build_job_lineage(self.store, self.hub, "lineage")
        timeline = result["timeline"]
        self.assertEqual([row["kind"] for row in timeline[:3]], ["worker", "fix", "rereview"])
        self.assertEqual(timeline[0]["status"], "GATE_FAILED")
        self.assertIn("[REDACTED:aws_access_key]", timeline[0]["gate_violations"][0])
        self.assertNotIn("AK" + "IA" + "0" * 16, json.dumps(result))
        self.assertEqual(timeline[1]["duration_ms"], 42)
        self.assertTrue(timeline[2]["warm_rereview"])
        self.assertEqual([row["verification"] for row in timeline if row["kind"] == "verify"], ["2 command(s)"])
        review = [row for row in timeline if row["kind"] == "external_review"]
        self.assertEqual(len(review), 1)
        self.assertEqual(review[0]["blocking"], ["[P1] Fix result"])
        self.assertEqual(review[0]["advisory"], ["[P3] Polish label"])
        self.assertEqual(result["must_preserve"], ["No new dependency", "Keep scope", "Preserve tests"])
        self.assertEqual(result["summary"], {
            "total_rounds": 3, "rework_rounds": 1, "first_pass": False,
            "final_state": "completed", "external_reviews_count": 1,
        })
        self.assertFalse(result["truncated"])

    def test_lineage_has_honest_empty_and_bounded_states(self) -> None:
        self._job("empty", rounds=[])
        empty = build_job_lineage(self.store, self.hub, "empty")
        self.assertEqual(empty["timeline"], [])
        self.assertIsNone(empty["summary"]["first_pass"])
        self._job("long", rounds=[{"kind": "worker", "gate": {"passed": True}}] * 121)
        bounded = build_job_lineage(self.store, self.hub, "long")
        self.assertTrue(bounded["truncated"])
        self.assertLessEqual(len(bounded["timeline"]), 120)
        self.assertEqual(bounded["summary"]["total_rounds"], 121)

    def test_lineage_distinguishes_gate_evidence_from_verdict(self) -> None:
        self._job("statuses", rounds=[
            {"kind": "worker", "gate": {"passed": True}},
            {"kind": "reviewer", "verdict": "FAIL", "gate_passed": True},
            {"gate_passed": True, "verify_passed": False},
            {"verify_passed": True},
            {},
        ])
        stages = build_job_lineage(self.store, self.hub, "statuses")["timeline"]
        self.assertEqual([row["status"] for row in stages], [
            "GATE_PASSED", "FAIL", "VERIFY_FAILED", "VERIFY_PASSED", "UNKNOWN",
        ])

    def test_parallel_reviewers_share_review_group(self) -> None:
        self._job("parallel-review", rounds=[
            {"kind": "worker", "round_index": 1, "timestamp": "2000-01-01T00:00:00+00:00",
             "gate": {"passed": True}},
            {"kind": "reviewer", "round_index": 2, "timestamp": "2000-01-01T00:01:00+00:00",
             "verdict": "PASS"},
            {"kind": "reviewer", "round_index": 3, "timestamp": "2000-01-01T00:02:00+00:00",
             "verdict": "PASS"},
        ])
        stages = build_job_lineage(self.store, self.hub, "parallel-review")["timeline"]
        self.assertEqual([row["kind"] for row in stages], ["worker", "reviewer", "reviewer"])
        self.assertIsNone(stages[0]["review_group"])
        self.assertIsNotNone(stages[1]["review_group"])
        self.assertEqual(stages[1]["review_group"], stages[2]["review_group"])

    def test_fix_starts_new_review_group(self) -> None:
        self._job("fix-group", rounds=[
            {"kind": "worker", "round_index": 1, "timestamp": "2000-01-01T00:00:00+00:00",
             "gate": {"passed": True}},
            {"kind": "reviewer", "round_index": 2, "timestamp": "2000-01-01T00:01:00+00:00",
             "verdict": "PASS"},
            {"kind": "fix", "round_index": 3, "timestamp": "2000-01-01T00:02:00+00:00",
             "gate": {"passed": True}},
            {"kind": "reviewer", "round_index": 4, "timestamp": "2000-01-01T00:03:00+00:00",
             "verdict": "PASS"},
        ])
        stages = build_job_lineage(self.store, self.hub, "fix-group")["timeline"]
        self.assertEqual([row["kind"] for row in stages], ["worker", "reviewer", "fix", "rereview"])
        self.assertIsNone(stages[2]["review_group"])
        self.assertEqual(stages[3]["review_group"], stages[1]["review_group"] + 1)

    def test_empty_telemetry_does_not_convert_unrecorded_metrics_to_zero(self) -> None:
        result = build_ui_telemetry(self.store)
        self.assertEqual(result["window_days"], 30)
        self.assertEqual(result["summary"]["total_jobs"], 0)
        for field in ("first_pass_rate", "gate_pass_rate", "median_duration_ms", "total_credits", "total_cost_usd"):
            self.assertIsNone(result["summary"][field])
        self.assertEqual(result["gate_rejections"], [])
        self.assertEqual(result["backends"], [])

    def test_telemetry_matches_stats_for_days_and_backend(self) -> None:
        self._job("fresh", days_ago=1, rounds=[
            {"kind": "worker", "backend": "demo-alpha", "duration_ms": 75, "cost_usd": 0,
             "gate": {"passed": True}},
        ])
        self._job("middle", days_ago=18, backend="demo-beta", rounds=[
            {"kind": "worker", "backend": "demo-beta", "credits": 2.5,
             "gate": {"passed": False, "violations": ["Fixture: scope", "Fixture: scope", "Fixture: content"]}},
            {"kind": "reply", "backend": "demo-beta", "duration_ms": 25, "gate": {"passed": True}},
        ])
        self._job("older", days_ago=55, rounds=[])
        self._job("oldest", days_ago=120, rounds=[])
        for window, count in [(7, 1), (30, 2), (90, 3), (None, 4)]:
            with self.subTest(window=window):
                view = build_ui_telemetry(self.store, days=window)
                stats = collect_stats(self.store, days=window)
                self.assertEqual(view["summary"]["total_jobs"], count)
                for key in ("total_rounds", "gate_pass_rate", "rework_rate", "median_duration_ms", "total_credits"):
                    self.assertEqual(view["summary"][key], stats["summary"][key])
                self.assertEqual(view["summary"]["states"], stats["summary"]["jobs_by_state"])
                self.assertEqual(view["summary"]["first_pass_rate"], 1.0 if window == 7 else 0.5)
                self.assertEqual(view["summary"]["first_pass_rate"], stats["summary"]["first_pass_rate"])
        filtered = build_ui_telemetry(self.store, backend="demo-beta")
        direct = collect_stats(self.store, days=30, backend="demo-beta")
        self.assertEqual(filtered["summary"]["total_jobs"], 1)
        self.assertEqual(filtered["backends"][0]["backend"], "demo-beta")
        self.assertEqual(filtered["backends"][0]["gate_pass_rate"], direct["by_backend"][0]["gate_pass_rate"])
        self.assertEqual(filtered["summary"]["total_credits"], 2.5)
        self.assertIsNone(filtered["summary"]["total_cost_usd"])
        counts = [(row["category"], row["count"]) for row in filtered["gate_rejections"]]
        expected = [(row["violation"], row["count"]) for row in direct["top_gate_violations"]]
        self.assertEqual(counts, expected)
        self.assertEqual([row["percentage"] for row in filtered["gate_rejections"]], [66.67, 33.33])

    def test_direct_filter_errors_are_structured(self) -> None:
        for kwargs in ({"days": 0}, {"days": 3651}, {"days": True}, {"backend": "demo team"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(RelayError) as raised:
                build_ui_telemetry(self.store, **kwargs)
            self.assertEqual(raised.exception.code, "invalid_args")

    def test_http_read_only_views_and_query_validation(self) -> None:
        self._job("http-job", rounds=[])
        with _serve(self.store) as address:
            status, _headers, body = _get(address, "/api/jobs/http-job/lineage")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["job_id"], "http-job")
            self.assertEqual(_get(address, "/api/jobs/missing/lineage")[0], 404)
            for query, window in [("", 30), ("?days=7", 7), ("?days=90", 90), ("?days=all&backend=demo-alpha", None)]:
                with self.subTest(query=query):
                    status, _headers, body = _get(address, "/api/telemetry" + query)
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(body)["window_days"], window)
            invalid = [
                "/api/telemetry?days=31", "/api/telemetry?days=7&days=30",
                "/api/telemetry?backend=demo%20team", "/api/telemetry?window=7",
                "/api/jobs/http-job/lineage?days=7",
            ]
            for path in invalid:
                with self.subTest(path=path):
                    status, _headers, body = _get(address, path)
                    self.assertEqual(status, 400)
                    self.assertEqual(json.loads(body)["error"]["code"], "invalid_args")

    def test_http_new_assets_and_routes_preserve_local_headers(self) -> None:
        self._job("http-job", rounds=[])
        paths = ("/assets/app.js", "/assets/styles.css", "/api/jobs/http-job/lineage", "/api/telemetry")
        with _serve(self.store) as address:
            for path in paths:
                with self.subTest(path=path):
                    status, headers, body = _get(address, path, {"Origin": address[2]})
                    self.assertEqual(status, 200)
                    self.assertTrue(body)
                    self.assertEqual(headers["Cache-Control"], "no-store")
                    self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                    self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                    csp = headers["Content-Security-Policy"]
                    self.assertIn("script-src 'self'", csp)
                    self.assertNotIn("unsafe-inline", csp)
                    if path.endswith(".js"):
                        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))
                    for wrong, code in [
                        ({"Host": "example.test"}, "invalid_host"),
                        ({"Origin": "https://example.test"}, "invalid_origin"),
                    ]:
                        status, _headers, body = _get(address, path, wrong)
                        self.assertEqual(status, 403)
                        self.assertEqual(json.loads(body)["error"]["code"], code)
