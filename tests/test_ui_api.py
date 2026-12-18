"""Ordinary fixture coverage of the loopback workbench's data layer."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from relaypass.core import RelayError
from relaypass.hub_store import HubStore
from relaypass.store import JobStore
from relaypass.ui_api import (
    action_apply_job,
    action_approve,
    action_reject,
    action_resolve_decision,
    action_revert_job,
    build_job_xray,
    build_ui_state,
    build_ui_thread,
    compute_state_revision,
)

PATCH = """diff --git a/docs/user guide.md b/docs/user guide.md
index 1234567..abcdef0 100644
--- a/docs/user guide.md
+++ b/docs/user guide.md
@@ -1,2 +1,2 @@
 stable
-first
+second
diff --git a/test/old b/test/new
similarity index 100%
rename from test/old
rename to test/new
"""


class UiApiTests(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.store = JobStore(self.root / "state")
        self.hub = HubStore(self.store.root)

    def _job(self, name: str, **extra: object) -> Path:
        artifact = self.store.job_dir(name) / "changes.patch"
        self.store.create_job({
            "job_id": name,
            "state": "awaiting_review",
            "use_worktree": True,
            "source_cwd": str(self.root / "project"),
            "touched_files": ["docs/user guide.md"],
            "patch_path": str(artifact),
            **extra,
        })
        artifact.write_text(PATCH, encoding="utf-8")
        return artifact

    def test_inbox_actions_and_revision(self) -> None:
        thread_id = self.hub.create_thread(title="Workbench")["thread_id"]
        before = compute_state_revision(self.store, self.hub)
        decision = self.hub.request_decision(thread_id, question="Pick one", requested_by="worker", options=["A", "B"])
        approve = self.hub.request_approval(action="publish", summary="Ship", thread_id=thread_id)
        reject = self.hub.request_approval(action="review", summary="Check", thread_id=thread_id)
        self.assertNotEqual(before, compute_state_revision(self.store, self.hub))
        state = build_ui_state(self.store, self.hub)
        items = state["inbox"]
        self.assertEqual({item["kind"] for item in items}, {"approval", "decision"})
        self.assertEqual(next(item for item in items if item["kind"] == "decision")["options"], ["A", "B"])
        thread = build_ui_thread(self.store, self.hub, thread_id)
        self.assertEqual(thread["pending_approvals"], 2)
        self.assertNotIn("payload", thread["approvals"][0])
        self.assertEqual(action_approve(self.hub, approve["approval_id"], note="checked")["status"], "approved")
        self.assertEqual(action_reject(self.hub, reject["approval_id"], reason="later")["status"], "rejected")
        self.assertEqual(action_resolve_decision(
            self.hub, decision["decision_id"], decision="A", must_preserve=["no dependencies"],
        )["status"], "resolved")
        self.assertEqual(build_ui_state(self.store, self.hub)["inbox"], [])
        with self.assertRaises(RelayError):
            action_approve(self.hub, approve["approval_id"])

    def test_worker_alive_reports_three_state_semantics(self) -> None:
        self._job("job-pid", state="running", runner_pid=os.getpid())
        self._job("job-slot", state="running")
        self._job("job-nopid", state="running")
        self._job("job-done", state="completed", runner_pid=os.getpid())
        self.store.acquire_slot("job-slot", cwd=self.root, role="worker", allow_globs=[])
        state = build_ui_state(self.store, self.hub)
        alive = {job["job_id"]: job["worker_alive"] for job in state["jobs"]}
        self.assertIs(alive["job-pid"], True)
        self.assertIs(alive["job-slot"], True)
        self.assertIsNone(alive["job-nopid"])
        self.assertIsNone(alive["job-done"])

        self._job("job-dead", state="running", runner_pid=os.getpid())
        with patch("relaypass.store.pid_alive", return_value=False):
            dead_state = build_ui_state(self.store, self.hub)
        dead = {job["job_id"]: job["worker_alive"] for job in dead_state["jobs"]}
        self.assertIs(dead["job-dead"], False)

    def test_xray_scope_and_overlap_match_persisted_evidence(self) -> None:
        self._job(
            "job-a", deny_globs=["test/old"], allow_globs=["docs/**"],
            rounds=[{"gate": {"passed": False, "violations": ["Git config file (.git/config) changed during run"]}}],
            last_verify={"passed": True},
            last_review={
                "findings": ["P1: add coverage", "P3: clarify name"], "blocking_findings": ["P1: add coverage"],
            },
        )
        self._job("job-b")
        self._job("job-other", source_cwd=str(self.root / "elsewhere"))
        xray = build_job_xray(self.store, self.hub, "job-a")
        self.assertEqual(xray["gate_state"], "GATE_FAILED")
        self.assertEqual(len(xray["gate_details"]["git_config_drift"]), 1)
        self.assertEqual(xray["overlaps"], {"docs/user guide.md": ["job-a", "job-b"]})
        modify, rename = xray["files"]
        self.assertEqual((modify["path"], modify["scope"], modify["added"], modify["removed"]),
                         ("docs/user guide.md", "allowed", 1, 1))
        self.assertEqual(modify["hunks"][0]["lines"][-1], {"kind": "add", "text": "second"})
        self.assertEqual((rename["path"], rename["old_path"], rename["scope"]), ("test/new", "test/old", "denied"))
        self.assertEqual(xray["reviews"], {"blocking": ["P1: add coverage"], "advisory": ["P3: clarify name"]})

    def test_bounded_diff_keeps_complete_lines(self) -> None:
        path = self._job("job-a", rounds=[{"gate": {"passed": True}}])
        before = compute_state_revision(self.store, self.hub)
        with path.open("a", encoding="utf-8") as handle:
            handle.write("a partial trailing line\n")
        self.assertNotEqual(compute_state_revision(self.store, self.hub), before)
        xray = build_job_xray(self.store, self.hub, "job-a", max_diff_chars=140)
        self.assertTrue(xray["truncated"])
        self.assertEqual(xray["gate_state"], "PASS")
        self.assertEqual(xray["files"][0]["added"], 0)
        self.assertEqual(build_job_xray(self.store, self.hub, "job-a", max_diff_chars=0)["file_count"], 1)

    def test_wrappers_delegate_without_accepting_or_shell_arguments(self) -> None:
        self._job("job-a")
        with patch("relaypass.ui_api.apply_job_patch", return_value={"applied": True}) as apply:
            self.assertEqual(action_apply_job(self.store, "job-a"), {"applied": True})
            apply.assert_called_once_with(self.store, job_id="job-a", target_cwd=None)
        with patch("relaypass.ui_api.revert_job", return_value={"state": "reverted"}) as revert:
            self.assertEqual(action_revert_job(self.store, "job-a"), {"state": "reverted"})
            revert.assert_called_once_with(self.store, job_id="job-a")


if __name__ == "__main__":
    unittest.main()
