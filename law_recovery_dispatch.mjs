import { slotAt } from "./law_recovery_worker.mjs";

const repo = "https://api.github.com/repos/kcgbck/bckprojectindex";
const workflow = "/actions/workflows/451936638";
const path = ".github/workflows/law-recovery-p04-trial.yml";
const branch = "codex/law-v22-batch-recovery";
const minute = 60_000;
const delays = [10, 20];
const fixedSHA = /^[0-9a-f]{40}$/;

export async function reconcile(env, scheduledTime, now, pull = fetch) {
  const slot = slotAt(scheduledTime);
  const report = { day: slot.day, checkedAt: now };
  const state = (value, extra = {}) => ({ ...report, state: value, ...extra });
  const start = Date.parse(env.RETRY_TRIAL_START);
  const end = Date.parse(env.RETRY_TRIAL_END);
  const sha = env.RETRY_TRIAL_SHA;
  const live = env.RETRY_TRIAL_MODE === "live";
  const request = live ? "retry-live-" : "retry-";
  const prefix = live ? "Law recovery retry live / " : "Law recovery retry mock / ";
  const limit = live ? 2 : 3;
  if (env.RETRY_TRIAL_MODE && !live) return state("unconfigured");
  if (!fixedSHA.test(sha || "") || !env.GITHUB_DISPATCH_TOKEN ||
      !Number.isFinite(start) || !Number.isFinite(end) || start >= end) return state("unconfigured");
  if (scheduledTime < start || now >= end || now < scheduledTime ||
      slot.day !== slotAt(now).day || slot.day !== slotAt(start).day) return state("outside-trial");

  const headers = {
    Authorization: "Bearer " + env.GITHUB_DISPATCH_TOKEN,
    Accept: "application/vnd.github+json",
    "Content-Type": "application/json",
    "X-GitHub-Api-Version": "2026-03-10",
    "User-Agent": "law-recovery-retry-trial",
  };
  const get = async suffix => {
    const response = await pull(repo + suffix, { headers, redirect: "error" });
    if (!response.ok) throw new Error("HTTP " + response.status);
    return response.json();
  };

  let next = 1;
  const title = prefix + request + slot.day + "-";
  try {
    const metadata = await get(workflow);
    if (metadata.path !== path || metadata.state !== "active") return state("unverified-workflow");
    const query = new URLSearchParams({ branch, event: "workflow_dispatch",
      created: ">=" + new Date(Math.max(start, slot.time)).toISOString(), per_page: "100" });
    const page = await get(workflow + "/runs?" + query);
    if (!Array.isArray(page.workflow_runs) || page.workflow_runs.length !== page.total_count ||
        page.workflow_runs.length >= 100) return state("unverified-history");
    const runs = page.workflow_runs.filter(run => run.display_title?.startsWith(title));
    if (runs.length > 12 || new Set(runs.map(run => run.id)).size !== runs.length ||
        runs.some(run => !Number.isSafeInteger(run.id) || run.id <= 0 || run.run_attempt !== 1 ||
          run.head_sha !== sha || run.head_branch !== branch || run.path !== path ||
          run.event !== "workflow_dispatch" || !/^[1-3]$/.test(run.display_title.slice(title.length)) ||
          Number(run.display_title.slice(title.length)) > limit)) {
      return state("unverified-run");
    }
    if (runs.some(run => run.status !== "completed")) return state("running");

    const attempts = [[], [], []];
    for (const run of runs) {
      const page = await get("/actions/runs/" + run.id + "/attempts/1/jobs?per_page=100");
      if (!Array.isArray(page.jobs) || page.jobs.length !== page.total_count ||
          page.jobs.length >= 100) return state("unverified-run");
      const job = page.jobs.find(job => job.name === (live ? "retry-live" : "retry-mock") &&
        job.run_id === run.id && job.head_sha === sha);
      const succeeded = name => job?.steps?.some(step => step.name === name && step.conclusion === "success");
      if (run.conclusion === "success" && job?.conclusion === "success" &&
          succeeded("Verify publication receipt")) return state("complete", { run: run.id });
      if (run.conclusion === "success" && job?.conclusion === "success" &&
          succeeded("Confirm skipped attempt")) {
        if (live) return state("unverified-outcome", { run: run.id });
        continue;
      }
      const attempt = Number(run.display_title.slice(title.length));
      const marker = live && attempt === limit ? "Report recorded retry limit" : "Report recorded retryable failure";
      const step = job?.steps?.find(item => item.name === marker &&
        item.conclusion === "failure");
      const ended = Date.parse(step?.completed_at);
      if (run.conclusion !== "failure" || job?.conclusion !== "failure" ||
          !Number.isFinite(ended) || ended > now) return state("unverified-outcome", { run: run.id });
      attempts[attempt - 1].push(ended);
    }

    for (; next <= limit; next++) {
      const failures = attempts[next - 1];
      if (!failures.length) break;
      if (failures.length !== 1) return state("ambiguous-attempt");
      if (next < limit && now < failures[0] + delays[next - 1] * minute) return state("backoff", { attempt: next });
    }
    if (next > limit) return state("exhausted");
    if (runs.some(run => Number(run.display_title.slice(title.length)) > next)) {
      return state("unverified-history");
    }
  } catch {
    return state("read-error");
  }

  try {
    const response = await pull(repo + workflow + "/dispatches", {
      method: "POST", headers, redirect: "error",
      body: JSON.stringify({ ref: branch, inputs: {
        native_run: request + slot.day + "-" + next, production_run: sha,
      } }),
    });
    if (response.status !== 200) return state("dispatch-unconfirmed", { status: response.status });
    const receipt = await response.json();
    if (!Number.isSafeInteger(receipt.workflow_run_id) || receipt.workflow_run_id <= 0) {
      return state("dispatch-unconfirmed");
    }
    return state("accepted", { run: receipt.workflow_run_id, attempt: next });
  } catch {
    // The next tick reads GitHub history before making another decision.
    return state("dispatch-unconfirmed");
  }
}

export default {
  async scheduled(event, env) {
    console.log(JSON.stringify(await reconcile(env, event.scheduledTime, Date.now())));
  },
};
