const repository = "https://api.github.com/repos/kcgbck/bckprojectindex";
const workflow = "/actions/workflows/law-recovery-p04-trial.yml";
const minute = 60_000;

export async function probe(env, scheduledTime, now, fetcher = (...args) => globalThis.fetch(...args)) {
  const start = Date.parse(env.TRIAL_START);
  const trial = env.TRIAL_ID;
  if (!Number.isFinite(start) || !/^\d{12}$/.test(trial || "") ||
      new Date(start).toISOString().slice(0, 16).replace(/[-T:]/g, "") !== trial ||
      !/^[0-9a-f]{40}$/.test(env.TRIAL_MAIN_SHA || "") || !env.GITHUB_DISPATCH_TOKEN) {
    return { state: "unconfigured" };
  }
  const elapsed = (now - start) / minute;
  const eligibleMinute = Math.floor(start / minute) + 22;
  if (Math.floor(scheduledTime / minute) !== eligibleMinute || elapsed < 20 || elapsed >= 55) {
    return { state: "outside-trial-window" };
  }
  const headers = {
    Authorization: "Bearer " + env.GITHUB_DISPATCH_TOKEN,
    Accept: "application/vnd.github+json",
    "Content-Type": "application/json",
    "X-GitHub-Api-Version": "2026-03-10",
    "User-Agent": "law-recovery-p04-isolated-trial",
  };
  const get = async (path) => {
    const r = await fetcher(repository + path, { headers, redirect: "manual" });
    if (r.status !== 200) throw new Error("read failed");
    return r.json();
  };
  const observed = { trial, scheduledTime, detectedAt: now, elapsed, targetExceeded: elapsed > 30 };
  try {
    const entry = await get(workflow);
    if (entry?.path !== ".github/workflows/law-recovery-p04-trial.yml" || entry.state !== "active") {
      return { ...observed, state: "unexpected-workflow" };
    }
    const q = new URLSearchParams({
      branch: "main", created: ">=" + new Date(start).toISOString(), per_page: "100",
    });
    const runs = await get(workflow + "/runs?" + q);
    if (!Array.isArray(runs.workflow_runs) || runs.workflow_runs.length !== runs.total_count ||
        runs.workflow_runs.length >= 100) return { ...observed, state: "unverified-history" };
    if (runs.workflow_runs.some(run => !run.display_title || run.head_sha !== env.TRIAL_MAIN_SHA)) {
      return { ...observed, state: "unverified-run" };
    }
    if (runs.workflow_runs.some(run => run.display_title.startsWith("Law P0-4 " + trial + " / "))) {
      return { ...observed, state: "already-triggered" };
    }
  } catch {
    return { ...observed, state: "read-error" };
  }
  try {
    const response = await fetcher(repository + workflow + "/dispatches", {
      method: "POST", headers, redirect: "manual",
      body: JSON.stringify({ ref: "main", return_run_details: true, inputs: { trial } }),
    });
    if (response.status !== 200) return { ...observed, state: "dispatch-unconfirmed", status: response.status };
    const receipt = await response.json();
    if (!Number.isSafeInteger(receipt.workflow_run_id) || receipt.workflow_run_id <= 0) {
      return { ...observed, state: "dispatch-unconfirmed" };
    }
    return { ...observed, state: "accepted", run: receipt.workflow_run_id };
  } catch {
    // Only this scheduled minute may dispatch. A lost response does not trigger another POST.
    return { ...observed, state: "dispatch-unconfirmed" };
  }
}

export default {
  async scheduled(controller, env) {
    const result = await probe(env, controller.scheduledTime, Date.now());
    console.log(JSON.stringify({ ...result, finishedAt: Date.now() }));
  },
};
