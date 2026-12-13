import assert from "node:assert/strict";
import test from "node:test";
import { probe } from "./law_recovery_p04_worker.mjs";

const start = Date.parse("2026-12-13T06:00:00Z");
const minute = 60000;
const env = { TRIAL_START: new Date(start).toISOString(),
  TRIAL_ID: "202612130600", TRIAL_MAIN_SHA: "a".repeat(40), GITHUB_DISPATCH_TOKEN: "fixture" };

function fixture({ active = true, runs = [], count = runs.length, lose = false } = {}) {
  const calls = [];
  return { calls, request: async (url, options) => {
    assert.equal(new URL(url).hostname, "api.github.com");
    assert.equal(options.headers.Authorization, "Bearer fixture");
    calls.push({ path: new URL(url).pathname, body: options.body, method: options.method ?? "GET" });
    if (url.endsWith("/law-recovery-p04-trial.yml")) {
      return Response.json({ path: ".github/workflows/law-recovery-p04-trial.yml",
        state: active ? "active" : "disabled_manually" });
    }
    if (url.includes("/runs?")) return Response.json({ workflow_runs: runs, total_count: count });
    assert.match(url, /\/actions\/workflows\/law-recovery-p04-trial\.yml\/dispatches$/);
    if (lose) throw new Error("lost response");
    return Response.json({ workflow_run_id: 923 });
  } };
}

test("one authorized Cloudflare slot dispatches only the fixed mock workflow", async () => {
  const gh = fixture();
  const response = await probe(env, start + 22 * minute, start + 22 * minute + 1500, gh.request);
  assert.equal(response.state, "accepted");
  assert.equal(response.run, 923);
  assert.equal(gh.calls.filter(call => call.method === "POST").length, 1);
  assert.deepEqual(JSON.parse(gh.calls.at(-1).body), { ref: "main", return_run_details: true, inputs: { trial: env.TRIAL_ID } });
});

test("no attempt outside its one scheduled minute or after trial expiry", async () => {
  const gh = fixture();
  for (const [nominal, actual] of [[12, 12], [32, 32], [22, 55]]) {
    assert.equal((await probe(env, start + nominal * minute, start + actual * minute, gh.request)).state, "outside-trial-window");
  }
  assert.equal(gh.calls.length, 0);
});

test("an observed schedule, SHA drift, disabled workflow, or incomplete history blocks dispatch", async () => {
  const run = { head_sha: env.TRIAL_MAIN_SHA, display_title: "Law P0-4 " + env.TRIAL_ID + " / schedule" };
  for (const [input, expected] of [[{ runs: [run] }, "already-triggered"],
    [{ runs: [{ ...run, head_sha: "b".repeat(40) }] }, "unverified-run"],
    [{ active: false }, "unexpected-workflow"], [{ count: 101 }, "unverified-history"]]) {
    const gh = fixture(input);
    assert.equal((await probe(env, start + 22 * minute, start + 22 * minute, gh.request)).state, expected);
    assert.equal(gh.calls.some(call => call.method === "POST"), false);
  }
});

test("an ambiguous POST is never retried in the handler", async () => {
  const gh = fixture({ lose: true });
  assert.equal((await probe(env, start + 22 * minute, start + 22 * minute, gh.request)).state, "dispatch-unconfirmed");
  assert.equal(gh.calls.filter(call => call.method === "POST").length, 1);
});

test("a replayed trigger beyond 30 minutes is marked late within the trial window", async () => {
  const gh = fixture();
  const response = await probe(env, start + 22 * minute, start + 31 * minute, gh.request);
  assert.equal(response.state, "accepted");
  assert.equal(response.targetExceeded, true);
});
