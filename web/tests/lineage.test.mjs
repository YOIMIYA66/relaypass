import assert from "node:assert/strict";
import test from "node:test";
import { groupLineageWaves } from "../src/lineage.ts";

function stage(kind, extra = {}) {
  return {
    round: 1,
    kind,
    timestamp: "",
    backend: "demo-alpha",
    model: "m1",
    duration_ms: null,
    status: "PASS",
    resumed_session: false,
    warm_rereview: false,
    gate_passed: null,
    gate_violations: [],
    verify_passed: null,
    verification: "",
    blocking: [],
    advisory: [],
    summary: "",
    ...extra,
  };
}

test("groupLineageWaves handles an empty timeline", () => {
  assert.deepEqual(groupLineageWaves([]), []);
});

test("groupLineageWaves keeps a linear timeline as single waves", () => {
  const waves = groupLineageWaves([
    stage("worker"),
    stage("reviewer"),
    stage("fix"),
    stage("rereview"),
  ]);
  assert.deepEqual(waves.map((w) => w.kind), ["single", "single", "single", "single"]);
  assert.deepEqual(
    waves.map((w) => w.stage.kind),
    ["worker", "reviewer", "fix", "rereview"],
  );
  assert.deepEqual(waves.map((w) => w.startIndex), [0, 1, 2, 3]);
});

test("groupLineageWaves groups parallel reviewers by shared review_group", () => {
  const waves = groupLineageWaves([
    stage("worker"),
    stage("reviewer", { review_group: 1 }),
    stage("reviewer", { review_group: 1 }),
    stage("fix"),
    stage("rereview", { review_group: 2 }),
    stage("rereview", { review_group: 2 }),
  ]);
  assert.deepEqual(waves.map((w) => w.kind), ["single", "parallel", "single", "parallel"]);
  assert.equal(waves[0].stage.kind, "worker");
  assert.equal(waves[1].stages.length, 2);
  assert.equal(waves[1].reviewGroup, 1);
  assert.equal(waves[1].startIndex, 1);
  assert.equal(waves[2].stage.kind, "fix");
  assert.equal(waves[3].stages.length, 2);
  assert.equal(waves[3].reviewGroup, 2);
  assert.equal(waves[3].startIndex, 4);
  assert.equal(new Set(waves.map((w) => w.id)).size, waves.length);
});

test("groupLineageWaves falls back to consecutive reviewers when review_group is omitted", () => {
  const waves = groupLineageWaves([
    stage("worker"),
    stage("reviewer"),
    stage("reviewer"),
    stage("fix"),
    stage("rereview"),
  ]);
  assert.deepEqual(waves.map((w) => w.kind), ["single", "parallel", "single", "single"]);
  assert.equal(waves[1].stages.length, 2);
  assert.equal(waves[1].reviewGroup, null);
  assert.equal(waves[1].startIndex, 1);
  assert.equal(waves[3].stage.kind, "rereview");

  const mixed = groupLineageWaves([stage("reviewer"), stage("rereview")]);
  assert.deepEqual(mixed.map((w) => w.kind), ["single", "single"]);
});
