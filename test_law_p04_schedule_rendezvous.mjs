import assert from "node:assert/strict";
import test from "node:test";
import { fallback, probe } from "./law_p04_schedule_rendezvous.mjs";

const sha = "a".repeat(40);
const env = {TRIAL_MAIN_SHA: sha, GITHUB_DISPATCH_TOKEN: "fixture"};
const at = Date.parse("2026-12-13T14:24:10Z");
const path = ".github/workflows/law-recovery-p04-trial.yml";
const prefix = "Law P0-4 202612131400 / external ";
const run = (id, fields) => ({id, head_branch: "main", run_attempt: 1, head_sha: sha,
  status: "in_progress", created_at: "2026-12-13T14:20:00Z", ...fields});
const production = run(101, {event: "schedule", path: ".github/workflows/update.yml", workflow_id: 255148911});
const native = run(202, {event: "schedule", path, workflow_id: 451936638,
  created_at: "2026-12-13T14:21:00Z"});
const external = run(303, {event: "workflow_dispatch", path, workflow_id: 451936638,
  display_title: prefix + "202"});

function fixture({controls = [production], schedules = [native], dispatches = [], status = 200,
  ready = "2026-12-13T14:21:59Z", name = "native-101", loseReceipt = false} = {}) {
  const writes = [];
  const request = async (url, options) => {
    const address = new URL(url);
    const endpoint = address.pathname;
    assert.equal(address.origin, "https://api.github.com");
    if (options.method === "POST") {
      writes.push({endpoint, body: JSON.parse(options.body)});
      if (loseReceipt) throw new Error("lost receipt");
      return Response.json({workflow_run_id: 303});
    }
    if (status !== 200) return new Response(null, {status});
    if (endpoint.includes("/jobs")) {
      return Response.json({jobs: [{name, status: "in_progress", steps: [
        {name: "Coordinate on isolated ledger", status: "in_progress", started_at: ready}]}]});
    }
    if (endpoint.endsWith("/451936638")) return Response.json({path, state: "active"});
    const rows = endpoint.includes("/255148911/") ? controls
      : address.searchParams.get("event") === "schedule" ? schedules : dispatches;
    return Response.json({workflow_runs: rows, total_count: rows.length},
      {headers: {"GitHub-Authentication-Token-Expiration": "2026-12-14 06:00:00 UTC"}});
  };
  return {writes, request};
}

test("observation observes the operating schedule with no dispatch before admission", async () => {
  const request = fixture();
  const before = at - 20 * 60_000;
  const result = await probe(env, before, before, request.request);
  assert.equal(result.result, "observation-only");
  assert.equal(result.operationRuns[0].id, 101);
  assert.equal(result.tokenExpiresAt, "2026-12-14T06:00:00.000Z");
  assert.deepEqual(request.writes, []);
});

test("actual control and ready native schedule authorize only the isolated dispatch", async () => {
  const request = fixture();
  const result = await probe(env, at, at, request.request);
  assert.equal(result.result, "accepted");
  assert.deepEqual([result.control, result.native, result.external], [101, 202, 303]);
  assert.deepEqual(request.writes, [{
    endpoint: "/repos/kcgbck/bckprojectindex/actions/workflows/451936638/dispatches",
    body: {ref: "main", inputs: {native_run: "202", production_run: "101"}},
  }]);
});

test("missing receipts, wrong ready job, prior dispatch and failed reads never authorize writes", async () => {
  for (const [input, outcome] of [
    [{controls: []}, "await-native-schedule"], [{schedules: []}, "await-native-schedule"],
    [{name: "native-999"}, "await-native-schedule"], [{ready: "2026-12-13T14:22:00Z"}, "accepted"],
    [{dispatches: [external]}, "external-already-accepted"], [{status: 401}, "observation-unavailable"],
  ]) {
    const request = fixture(input);
    assert.equal((await probe(env, at, at, request.request)).result, outcome);
    assert.equal(request.writes.length, outcome === "accepted" ? 1 : 0);
  }
});

test("a real native schedule can reach the isolated ledger without an operating run", async () => {
  const request = fixture({controls: [], name: "native-0"});
  const result = await probe(env, at, at, request.request);
  assert.equal(result.result, "accepted");
  assert.equal(result.control, 0);
  assert.deepEqual(result.operationRuns, []);
  assert.equal(request.writes[0].body.inputs.production_run, "0");
});

test("an expired or unconfirmed trigger cannot run the same native slot again", async () => {
  const request = fixture({loseReceipt: true});
  assert.equal((await probe(env, at, at, request.request)).result, "dispatch-unconfirmed");
  const next = at + 2 * 60_000;
  assert.equal((await probe(env, next, next, request.request)).result, "await-native-schedule");
  const end = Date.parse("2026-12-14T15:00:00Z");
  assert.equal((await probe(env, end, end, request.request)).result, "outside-observation");
  assert.equal(request.writes.length, 1);
});

test("the independent fallback uses just one Cron slot and the fixed verification ref", async () => {
  const tick = Date.parse("2026-12-13T15:28:00Z");
  const config = {...env, FALLBACK_TICK: new Date(tick).toISOString(), FALLBACK_SHA: sha};
  const writes = [];
  const request = async (url, options) => {
    assert.match(url, /\/actions\/workflows\/451936638\//);
    if (options.method === "POST") {
      writes.push(JSON.parse(options.body));
      return Response.json({workflow_run_id: 912});
    }
    assert.equal(new URL(url).searchParams.get("head_sha"), sha);
    return Response.json({total_count: 0});
  };
  assert.equal(await fallback(config, tick - 120_000, tick, request), null);
  assert.equal((await fallback(config, tick + 1000, tick + 1500, request)).result, "fallback-accepted");
  assert.equal(await fallback(config, tick + 120_000, tick + 120_000, request), null);
  assert.deepEqual(writes, [{ref: "codex/law-v22-batch-recovery",
    inputs: {native_run: "fallback", production_run: sha}}]);
  const existing = await fallback(config, tick, tick + 100, async (_url, options) => {
    assert.equal(options.method, undefined);
    return Response.json({total_count: 1});
  });
  assert.equal(existing.result, "fallback-already-accepted");
});
