import test from "node:test";
import assert from "node:assert/strict";
import { dispatch } from "./carry-once.mjs";

const due = Date.parse("2026-12-18T22:10:00Z");
const env = { CARRY_CODE_SHA: "a".repeat(40), GITHUB_DISPATCH_TOKEN: "fixture" };
const prior = "2e23bd9a86ebdce69d5ba05f5aa4bb7ba7239c1d";

function fixture({ duplicate = false, badSha = false } = {}) {
  const posts = [];
  const send = async (url, options) => {
    if (options.method === "POST") {
      posts.push(JSON.parse(options.body));
      return Response.json({ workflow_run_id: 123 });
    }
    if (url.includes("/runs?")) {
      assert.equal(new URL(url).searchParams.get("created"), ">=2026-12-18T22:10:00.000Z");
      return Response.json(duplicate ? { total_count: 1, workflow_runs: [{
        id: 123, display_title: "V2 validation / publish-live-v2 / cloud-scheduler-carry-2026-12-19",
      }] } : { total_count: 0, workflow_runs: [] });
    }
    if (url.includes("/branches/")) return Response.json({ commit: {
      sha: url.endsWith("49658198683-data") ? prior : badSha ? "b".repeat(40) : env.CARRY_CODE_SHA,
    } });
    return Response.json({ path: ".github/workflows/update.yml", state: "active" });
  };
  return { send, posts };
}

test("outside the KST slot does not query or dispatch", async () => {
  const fail = () => assert.fail("Unexpected GitHub request");
  assert.deepEqual(await dispatch(env, due - 1, due, fail), { state: "outside-trial" });
  assert.deepEqual(await dispatch(env, due + 60_000, due + 60_000, fail), { state: "outside-trial" });
  assert.deepEqual(await dispatch(env, due, due - 1, fail), { state: "outside-trial" });
  assert.deepEqual(await dispatch(env, due, due + 600_000, fail), { state: "outside-trial" });
});

test("pinned verification branch dispatches one isolated run", async () => {
  const { send, posts } = fixture();
  assert.deepEqual(await dispatch(env, due, due, send), { state: "accepted", run: 123 });
  assert.equal(posts.length, 1);
  assert.equal(posts[0].ref, "codex/law-v22-batch-recovery");
  assert.equal(posts[0].inputs.audit_id, "cloud-scheduler-carry-2026-12-19");
  assert.equal(posts[0].inputs.scheduler_sha, env.CARRY_CODE_SHA);
  assert.equal(posts[0].inputs.publication_previous, prior);
});

test("50-second Cron delay still dispatches exactly once", async () => {
  const { send, posts } = fixture();
  assert.deepEqual(await dispatch(env, due + 50_000, due + 120_000, send),
    { state: "accepted", run: 123 });
  assert.equal(posts.length, 1);
});

test("repeat event and changed code cause no additional dispatch", async () => {
  const already = fixture({ duplicate: true });
  const drifted = fixture({ badSha: true });
  assert.equal((await dispatch(env, due, due, already.send)).state, "already-dispatched");
  assert.equal((await dispatch(env, due, due, drifted.send)).state, "unverified-target");
  assert.equal(already.posts.length + drifted.posts.length, 0);
});
