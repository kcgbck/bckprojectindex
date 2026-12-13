import assert from "node:assert/strict";
import test from "node:test";
import { observe, slotAt } from "./law_recovery_worker.mjs";

const sha = "a".repeat(40);
const env = { RECOVERY_SHA: sha, GITHUB_READ_TOKEN: "fixture-read" };
const ref = "codex/law-v22-batch-recovery";
const primary = Date.parse("2026-12-12T23:00:00+09:00");
const minute = (offset) => primary + offset * 60_000;
const run = {
  display_title: "Law recovery mock / 2026-12-12", id: 9, run_attempt: 1,
  head_branch: ref, head_sha: sha, event: "workflow_dispatch",
  path: ".github/workflows/update.yml", status: "completed", conclusion: "success",
};
const job = { run_id: 9, head_sha: sha, name: "schedule-recovery-mock", conclusion: "success",
  steps: [{ name: "Verify isolated recovery and snapshot", conclusion: "success" }],
};

function fixture(runs, jobs = [], count = runs.length) {
  const calls = [];
  const fetcher = async (url, options) => {
    const request = new URL(url);
    assert.equal(options.method ?? "GET", "GET");
    assert.equal(request.hostname, "api.github.com");
    assert.equal(options.headers.Authorization, "Bearer fixture-read");
    calls.push(url);
    return Response.json(request.pathname.endsWith("/jobs")
      ? { total_count: jobs.length, jobs } : { total_count: count, workflow_runs: runs });
  };
  return { fetcher, calls };
}

test("confirmed proof job is observed read only", async () => {
  const { fetcher, calls } = fixture([run], [job]);
  const result = await observe(env, minute(22), minute(22), fetcher);
  assert.equal(result.state, "complete");
  assert.equal(result.run, 9);
  assert.equal(calls.length, 2);
  assert.equal(new URL(calls[0]).searchParams.get("branch"), ref);
});

test("skipped proof and unapproved SHA cannot count as complete or missing", async () => {
  const skipped = fixture([run], [{ ...job, conclusion: "skipped", steps: [] }]);
  assert.equal((await observe(env, minute(22), minute(22), skipped.fetcher)).state, "reconcile-existing");
  const unrelated = fixture([{ ...run, head_sha: "b".repeat(40) }]);
  assert.equal((await observe(env, minute(22), minute(22), unrelated.fetcher)).state, "unverified-run");
});

test("an active execution keeps its place", async () => {
  const { fetcher, calls } = fixture([{ ...run, status: "in_progress" }]);
  assert.equal((await observe(env, minute(22), minute(22), fetcher)).state, "running");
  assert.equal(calls.length, 1);
});

test("missing scheduled run is flagged at 22 minutes without a write", async () => {
  const { fetcher, calls } = fixture([]);
  for (const [time, wouldRequest, targetExceeded] of [[12, false, false], [22, true, false], [42, true, true]]) {
    const result = await observe(env, minute(time), minute(time), fetcher);
    assert.deepEqual([result.state, result.wouldRequest, result.targetExceeded], ["missing", wouldRequest, targetExceeded]);
  }
  assert.equal(calls.length, 3);
});

test("API errors and partial search are never classified as missing", async () => {
  for (const status of [403, 429, 503]) {
    const result = await observe(env, minute(22), minute(22), async () => new Response("", { status }));
    assert.deepEqual([result.state, result.requests], ["read-error", 1]);
  }
  const { fetcher } = fixture([run], [], 101);
  assert.equal((await observe(env, minute(22), minute(22), fetcher)).state, "unverified-history");
});

test("midnight preserves the slot; stale or unconfigured checks make no request", async () => {
  assert.equal(slotAt(minute(70)).day, "2026-12-12");
  assert.equal(slotAt(minute(1442)).day, "2026-12-13");
  const { fetcher, calls } = fixture([]);
  assert.equal((await observe(env, minute(22), minute(1442), fetcher)).state, "stale-slot");
  assert.equal((await observe({}, minute(22), minute(22), fetcher)).state, "unconfigured");
  assert.equal(calls.length, 0);
});
