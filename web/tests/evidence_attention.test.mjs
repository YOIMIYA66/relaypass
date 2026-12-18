import assert from "node:assert/strict";
import test from "node:test";
import {
  buildActiveWorkers,
  buildAttentionItems,
  getStuckMinutes,
  STUCK_THRESHOLD_MS,
} from "../src/attention.ts";
import { checkDecisionEvidence, checkFindingEvidence, extractEvidenceRefs } from "../src/evidence.ts";

test("extractEvidenceRefs ignores URLs and PR numbers, keeps jobs/artifacts/seq/paths", () => {
  const refs = extractEvidenceRefs(
    "See https://example.com/foo/bar.py:10 and PR #59; check relaypass/ui_server.py:42, App.tsx#L10-L20, seq:12, job-abc123, art-xyz789.",
  );
  const summary = refs.map((r) => `${r.kind}:${r.normalized}`);
  assert.deepEqual(summary, [
    "job:job-abc123",
    "artifact:art-xyz789",
    "seq:12",
    "path:relaypass/ui_server.py",
    "path:App.tsx",
  ]);
});

test("checkFindingEvidence distinguishes uncited, cited, and unverified", () => {
  assert.equal(checkFindingEvidence("Looks risky without any pointer.").status, "uncited");

  const ctx = {
    knownJobIds: new Set(["job-1111"]),
    knownArtifactIds: new Set(["art-2222"]),
    knownPaths: ["web/src/App.tsx", "relaypass/flow.py"],
    maxSeq: 10,
  };

  assert.equal(checkFindingEvidence("Check App.tsx:12 and seq 5 (job-1111)", ctx).status, "cited");

  const badSeq = checkFindingEvidence("Refer to seq 99", ctx);
  assert.equal(badSeq.status, "unverified");
  assert.deepEqual(badSeq.unverified.map((r) => r.normalized), ["99"]);

  const badPath = checkFindingEvidence("Missing check in relaypass/missing.py:7", ctx);
  assert.equal(badPath.status, "unverified");
  assert.deepEqual(badPath.unverified.map((r) => r.normalized), ["relaypass/missing.py"]);

  const badJob = checkFindingEvidence("From job-9999", ctx);
  assert.equal(badJob.status, "unverified");

  // Without loaded catalogs, do not emit false-positive unverified
  assert.equal(checkFindingEvidence("From job-9999 in foo/bar.py").status, "cited");
});

test("checkDecisionEvidence honors diff_excerpt and validates linked job_id", () => {
  const bare = { job_id: null, question: "Proceed?", context_packet: "", diff_excerpt: "", rationale: null };
  assert.equal(checkDecisionEvidence(bare).status, "uncited");

  const withDiff = { ...bare, diff_excerpt: "diff --git a/x.py b/x.py\n+1" };
  assert.equal(checkDecisionEvidence(withDiff).status, "cited");

  const withMissingJob = { ...bare, job_id: "job-missing" };
  assert.equal(
    checkDecisionEvidence(withMissingJob, { knownJobIds: new Set(["job-known"]) }).status,
    "unverified",
  );
  assert.equal(
    checkDecisionEvidence(withMissingJob, { knownJobIds: new Set(["job-missing"]) }).status,
    "cited",
  );
});

test("getStuckMinutes only flags active states past threshold", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const elevenMinAgo = new Date(now - 11 * 60_000).toISOString();
  const nineMinAgo = new Date(now - 9 * 60_000).toISOString();

  assert.equal(getStuckMinutes("running", elevenMinAgo, now, STUCK_THRESHOLD_MS), 11);
  assert.equal(getStuckMinutes("running", nineMinAgo, now, STUCK_THRESHOLD_MS), null);
  assert.equal(getStuckMinutes("completed", elevenMinAgo, now, STUCK_THRESHOLD_MS), null);
  assert.equal(getStuckMinutes("running", "not-a-date", now, STUCK_THRESHOLD_MS), null);
});

test("getStuckMinutes honors worker_alive tri-state", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const thirtyMinAgo = new Date(now - 30 * 60_000).toISOString();
  const elevenMinAgo = new Date(now - 11 * 60_000).toISOString();
  const nineMinAgo = new Date(now - 9 * 60_000).toISOString();
  const twoMinAgo = new Date(now - 2 * 60_000).toISOString();

  assert.equal(getStuckMinutes("running", thirtyMinAgo, now, STUCK_THRESHOLD_MS, true), null);
  assert.equal(getStuckMinutes("running", twoMinAgo, now, STUCK_THRESHOLD_MS, false), 2);
  assert.equal(getStuckMinutes("running", "not-a-date", now, STUCK_THRESHOLD_MS, false), 0);
  assert.equal(getStuckMinutes("running", elevenMinAgo, now, STUCK_THRESHOLD_MS, null), 11);
  assert.equal(getStuckMinutes("running", nineMinAgo, now, STUCK_THRESHOLD_MS, null), null);
  assert.equal(getStuckMinutes("running", elevenMinAgo, now, STUCK_THRESHOLD_MS), 11);
  assert.equal(getStuckMinutes("completed", elevenMinAgo, now, STUCK_THRESHOLD_MS, false), null);
  assert.equal(getStuckMinutes("cancelling", twoMinAgo, now, STUCK_THRESHOLD_MS, false), 2);
});

test("buildAttentionItems flags dead workers and ignores live long-running workers", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const { items } = buildAttentionItems({
    nowMs: now,
    tickets: [],
    threads: [],
    jobs: [
      {
        job_id: "job-live",
        state: "running",
        updated_at: new Date(now - 30 * 60_000).toISOString(),
        worker_alive: true,
      },
      {
        job_id: "job-dead",
        state: "running",
        updated_at: new Date(now - 60_000).toISOString(),
        worker_alive: false,
      },
    ],
  });
  assert.equal(items.length, 1);
  assert.equal(items[0].id, "stuck:job-dead");
  assert.equal(items[0].workerDead, true);
  assert.equal(items[0].stuckMinutes, 1);
});

test("buildActiveWorkers labels by goal and excludes dead or inactive jobs", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const workers = buildActiveWorkers({
    nowMs: now,
    jobs: [
      {
        job_id: "job-thread",
        state: "running",
        task: "fallback task",
        backend: "codex",
        model: "m1",
        created_at: new Date(now - 5 * 60_000).toISOString(),
        worker_alive: true,
      },
      {
        job_id: "job-task",
        state: "queued",
        task: "Write release notes",
        backend: "claude",
        updated_at: new Date(now - 20 * 60_000).toISOString(),
        worker_alive: null,
      },
      {
        job_id: "job-fallback",
        state: "planning",
        backend: "agent",
        updated_at: new Date(now - 60_000).toISOString(),
      },
      {
        job_id: "job-dead",
        state: "running",
        task: "Should be ignored",
        updated_at: new Date(now - 60_000).toISOString(),
        worker_alive: false,
      },
      {
        job_id: "job-done",
        state: "completed",
        task: "Done",
        updated_at: new Date(now - 120_000).toISOString(),
        worker_alive: true,
      },
    ],
    threads: [{ thread_id: "thr-1", title: "Ship the compact tabs", job_id: "job-thread" }],
  });

  assert.deepEqual(workers.map((w) => w.jobId), ["job-task", "job-thread", "job-fallback"]);
  assert.equal(workers[0].label, "Write release notes");
  assert.equal(workers[1].label, "Ship the compact tabs");
  assert.equal(workers[2].label, "job-fallback");
  assert.equal(workers[1].target.view, "xray");
  assert.equal(workers[1].target.jobId, "job-thread");
  assert.equal(workers[1].backend, "codex");
  assert.equal(workers[1].elapsedMinutes, 5);
  assert.equal(workers[0].workerAlive, null);
  assert.equal(workers[1].workerAlive, true);
  assert.equal(workers[2].workerAlive, null);
  assert.equal(workers.some((w) => w.label === "codex" || w.label === "claude"), false);
});

test("buildAttentionItems enforces decision > approval > failure > review > stuck priority and deduplicates", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const { items, total } = buildAttentionItems({
    nowMs: now,
    tickets: [
      {
        kind: "approval",
        id: "apr-1",
        status: "pending",
        thread_id: "thr-1",
        job_id: null,
        title: "Approve merge",
        requested_by: "agent",
        created_at: new Date(now - 60_000).toISOString(),
      },
      {
        kind: "decision",
        id: "dec-1",
        status: "pending",
        thread_id: null,
        job_id: null,
        title: "Pick architecture",
        requested_by: "agent",
        created_at: new Date(now - 120_000).toISOString(),
      },
      {
        kind: "decision",
        id: "dec-resolved",
        status: "resolved",
        thread_id: null,
        job_id: null,
        title: "Already done",
        requested_by: "agent",
        created_at: new Date(now - 10_000).toISOString(),
      },
    ],
    jobs: [
      { job_id: "job-stuck-new", state: "running", updated_at: new Date(now - 12 * 60_000).toISOString() },
      { job_id: "job-stuck-old", state: "running", updated_at: new Date(now - 45 * 60_000).toISOString() },
      { job_id: "job-fail", state: "gate_failed", updated_at: new Date(now - 5 * 60_000).toISOString() },
      { job_id: "job-ok", state: "running", updated_at: new Date(now - 2 * 60_000).toISOString() },
    ],
    threads: [
      {
        thread_id: "thr-1",
        title: "Should dedupe against apr-1",
        goal: "",
        state: "waiting_approval",
        cwd: null,
        repo_name: "",
        job_id: null,
        created_at: "",
        updated_at: new Date(now - 30_000).toISOString(),
        archived: false,
        archived_at: null,
        messages_count: 1,
        artifacts_count: 0,
        pending_decisions: 0,
        pending_approvals: 1,
      },
      {
        thread_id: "thr-rev",
        title: "Needs revision thread",
        goal: "",
        state: "needs_revision",
        cwd: null,
        repo_name: "",
        job_id: null,
        created_at: "",
        updated_at: new Date(now - 30_000).toISOString(),
        archived: false,
        archived_at: null,
        messages_count: 1,
        artifacts_count: 0,
        pending_decisions: 0,
        pending_approvals: 0,
      },
      {
        thread_id: "thr-archived",
        title: "Archived review",
        goal: "",
        state: "needs_revision",
        cwd: null,
        repo_name: "",
        job_id: null,
        created_at: "",
        updated_at: new Date(now - 30_000).toISOString(),
        archived: true,
        archived_at: new Date(now - 10_000).toISOString(),
        messages_count: 1,
        artifacts_count: 0,
        pending_decisions: 0,
        pending_approvals: 0,
      },
    ],
  });

  assert.equal(total, 6);
  assert.deepEqual(
    items.map((i) => i.id),
    [
      "decision:dec-1",
      "approval:apr-1",
      "failure:job-fail",
      "review-thread:thr-rev",
      "stuck:job-stuck-old",
      "stuck:job-stuck-new",
    ],
  );
  assert.equal(items[4].stuckMinutes, 45);
});
