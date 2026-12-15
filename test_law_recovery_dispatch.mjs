import assert from "node:assert/strict";
import test from "node:test";
import { reconcile } from "./law_recovery_dispatch.mjs";

const start = Date.parse("2026-12-14T14:00:00Z");
const at = minutes => start + minutes * 60_000;
const date = minutes => new Date(at(minutes)).toISOString();
const sha = "a".repeat(40);
const env = { RETRY_TRIAL_START: date(0), RETRY_TRIAL_END: date(120),
  RETRY_TRIAL_SHA: sha, GITHUB_DISPATCH_TOKEN: "fixture" };
const workflowPath = ".github/workflows/law-recovery-p04-trial.yml";
const branch = "codex/law-v22-batch-recovery";
const run = (id, attempt, conclusion = "failure") => ({
  id, display_title: "Law recovery retry mock / retry-2026-12-14-" + attempt,
  run_attempt: 1, head_sha: sha, head_branch: branch, path: workflowPath,
  event: "workflow_dispatch", status: "completed", conclusion,
});
const failure = (id, ended) => job(id, "failure",
  "Report recorded retryable failure", date(ended));

function job(id, conclusion, name, completed_at) {
  return { name: "retry-mock", run_id: id, head_sha: sha, conclusion,
    steps: [{ name, conclusion, completed_at }] };
}

function stub() {
  const scenario = { runs: [], jobs: {}, posts: [], error: null, total: null };
  scenario.fetch = async (url, request) => {
    const { pathname, searchParams } = new URL(url);
    assert.equal(request.headers.Authorization, "Bearer fixture");
    if (scenario.error) return Response.json({}, { status: scenario.error });
    if (request.method === "POST") {
      assert.ok(pathname.endsWith("/451936638/dispatches"));
      scenario.posts.push(JSON.parse(request.body));
      return Response.json({ workflow_run_id: 900 + scenario.posts.length });
    }
    if (pathname.endsWith("/451936638")) {
      return Response.json({ path: workflowPath, state: "active" });
    }
    if (pathname.endsWith("/451936638/runs")) {
      assert.equal(searchParams.get("branch"), branch);
      assert.equal(searchParams.get("event"), "workflow_dispatch");
      return Response.json({ total_count: scenario.total ?? scenario.runs.length,
        workflow_runs: scenario.runs });
    }
    const match = pathname.match(/\/runs\/(\d+)\/attempts\/1\/jobs$/);
    assert.ok(match, pathname);
    const jobs = scenario.jobs[match[1]] || [];
    return Response.json({ total_count: jobs.length, jobs });
  };
  scenario.tick = (minute, liveEnv = env) => reconcile(liveEnv, at(minute), at(minute), scenario.fetch);
  return scenario;
}

test("Cron waits for a recorded failure and retries the same day across KST midnight", async () => {
  const cf = stub();
  assert.deepEqual(await cf.tick(50), {
    state: "accepted", day: "2026-12-14", checkedAt: at(50), attempt: 1, run: 901,
  });
  cf.runs = [{ ...run(901, 1), status: "in_progress" }];
  assert.equal((await cf.tick(53)).state, "running");
  cf.runs = [run(901, 1)];
  cf.jobs[901] = [failure(901, 55)];
  assert.equal((await cf.tick(64)).state, "backoff");
  assert.equal((await cf.tick(66)).attempt, 2);
  cf.runs.unshift(run(902, 2, "success"));
  cf.jobs[902] = [job(902, "success", "Verify publication receipt", date(67))];
  assert.equal((await cf.tick(68)).state, "complete");
  assert.equal((await cf.tick(70)).state, "complete");
  assert.deepEqual(cf.posts, [1, 2].map(attempt => ({ ref: branch, inputs: {
    native_run: "retry-2026-12-14-" + attempt, production_run: sha,
  } })));
});

test("an API failure, incomplete history or an unverified workflow outcome stays closed", async () => {
  const cf = stub();
  cf.error = 403;
  assert.equal((await cf.tick(1)).state, "read-error");
  cf.error = null;
  cf.total = 2;
  assert.equal((await cf.tick(2)).state, "unverified-history");
  cf.total = null;
  cf.runs = [{ ...run(1, 1), head_sha: "b".repeat(40) }];
  assert.equal((await cf.tick(3)).state, "unverified-run");
  cf.runs = [run(1, 1, "success")];
  cf.jobs[1] = [job(1, "success", "Advance the isolated recovery ledger", date(3))];
  assert.equal((await cf.tick(4)).state, "unverified-outcome");
  assert.equal((await cf.tick(121)).state, "outside-trial");
  assert.deepEqual(cf.posts, []);
});

test("skipped duplicates do not count as failures and exhausted retries do not dispatch", async () => {
  const cf = stub();
  cf.runs = [run(1, 1), run(2, 2), run(3, 2, "success")];
  cf.jobs[1] = [failure(1, 2)];
  cf.jobs[2] = [failure(2, 14)];
  cf.jobs[3] = [job(3, "success", "Confirm skipped attempt", date(15))];
  assert.equal((await cf.tick(33)).state, "backoff");
  assert.equal((await cf.tick(34)).attempt, 3);
  cf.runs.push(run(4, 3));
  cf.jobs[4] = [failure(4, 36)];
  assert.equal((await cf.tick(37)).state, "exhausted");
  assert.equal(cf.posts.length, 1);
});

test("live mode allows only two attempts and requires the live failure marker", async () => {
  const cf = stub();
  const liveEnv = { ...env, RETRY_TRIAL_MODE: "live" };
  const liveRun = (id, attempt) => ({
    ...run(id, attempt),
    display_title: "Law recovery retry live / retry-live-2026-12-14-" + attempt,
  });
  assert.equal((await cf.tick(1, liveEnv)).attempt, 1);
  cf.runs = [liveRun(901, 1)];
  cf.jobs[901] = [failure(901, 2)];
  assert.equal((await cf.tick(12, liveEnv)).state, "unverified-outcome");
  cf.jobs[901][0].name = "retry-live";
  assert.equal((await cf.tick(11, liveEnv)).state, "backoff");
  assert.equal((await cf.tick(12, liveEnv)).attempt, 2);
  cf.runs.push(liveRun(902, 2));
  cf.jobs[902] = [{ ...failure(902, 14), name: "retry-live" }];
  assert.equal((await cf.tick(35, liveEnv)).state, "unverified-outcome");
  cf.jobs[902][0].steps[0].name = "Report recorded retry limit";
  assert.equal((await cf.tick(35, liveEnv)).state, "exhausted");
  assert.deepEqual(cf.posts.map(post => post.inputs.native_run),
    ["retry-live-2026-12-14-1", "retry-live-2026-12-14-2"]);
});
