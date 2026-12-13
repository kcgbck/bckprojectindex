const repo = "https://api.github.com/repos/kcgbck/bckprojectindex";
const production = 255148911;
const trialWorkflow = 451936638;
const path = ".github/workflows/law-recovery-p04-trial.yml";
const externalName = "Law P0-4 202612131400 / external ";
const operationalStart = Date.parse("2026-12-13T14:00:00Z");
const admitFrom = operationalStart + 20 * 60_000;
const admitUntil = Date.parse("2026-12-14T13:48:00Z");
const observationEnd = Date.parse("2026-12-14T15:00:00Z");
const observationStart = Date.parse("2026-12-13T09:00:00Z");

export async function probe(env, scheduledTime, now, fetcher = globalThis.fetch) {
  const state = {scheduledTime, checkedAt: now};
  if (now < observationStart || now >= observationEnd) return {...state, result: "outside-observation"};
  if (!env.GITHUB_DISPATCH_TOKEN || !/^[a-f\d]{40}$/.test(env.TRIAL_MAIN_SHA || "")) {
    return {...state, result: "unconfigured"};
  }
  const headers = {Authorization: "Bearer " + env.GITHUB_DISPATCH_TOKEN,
    Accept: "application/vnd.github+json", "Content-Type": "application/json",
    "X-GitHub-Api-Version": "2026-03-10", "User-Agent": "law-p04-overnight-trial"};
  const get = async suffix => {
    const response = await fetcher(repo + suffix, {headers, redirect: "manual"});
    if (response.status !== 200) throw new Error("read status " + response.status);
    const expiry = Date.parse(response.headers.get("GitHub-Authentication-Token-Expiration"));
    if (Number.isFinite(expiry)) state.tokenExpiresAt = new Date(expiry).toISOString();
    return response.json();
  };
  const workflowRuns = async (workflow, event, since = operationalStart) => {
    const query = new URLSearchParams({ branch: "main",
      created: ">=" + new Date(since).toISOString(), event, per_page: "100" });
    const result = await get(`/actions/workflows/${workflow}/runs?` + query);
    const rows = result.workflow_runs;
    if (!Array.isArray(rows) || result.total_count !== rows.length || rows.length >= 100) {
      throw new Error("incomplete history");
    }
    return rows;
  };
  const known = run => Number.isSafeInteger(run.id) && run.id > 0 && run.run_attempt === 1
    && run.head_branch === "main" && Number.isFinite(Date.parse(run.created_at));

  let native, control;
  try {
    const controls = (await workflowRuns(production, "schedule")).filter(run => known(run) && run.event === "schedule"
      && run.workflow_id === production && run.path === ".github/workflows/update.yml"
      && Date.parse(run.created_at) >= operationalStart);
    state.operationRuns = controls.map(({id, created_at, run_started_at, status, conclusion}) =>
      ({id, created_at, run_started_at, status, conclusion}));
    if (now < admitFrom || now >= admitUntil) return {...state, result: "observation-only"};
    if (!controls.some(run => Date.parse(run.created_at) < admitUntil)) {
      return {...state, result: "await-production-schedule"};
    }

    const current = await get("/actions/workflows/" + trialWorkflow);
    if (current.path !== path || current.state !== "active") return {...state, result: "trial-not-active"};
    const thisCampaign = run => known(run) && run.path === path
      && run.workflow_id === trialWorkflow && run.head_sha === env.TRIAL_MAIN_SHA;
    const dispatches = await workflowRuns(trialWorkflow, "workflow_dispatch");
    if (dispatches.some(run => thisCampaign(run) && run.event === "workflow_dispatch"
        && run.display_title.startsWith(externalName))) {
      return {...state, result: "external-already-accepted"};
    }
    const schedules = await workflowRuns(trialWorkflow, "schedule", Math.max(operationalStart, now - 10 * 60_000));
    const candidates = schedules.filter(run => thisCampaign(run) && run.event === "schedule" && run.status === "in_progress"
       && Date.parse(run.created_at) >= operationalStart && now - Date.parse(run.created_at) < 10 * 60_000);
    for (const candidate of candidates) {
      const jobs = await get(`/actions/runs/${candidate.id}/attempts/1/jobs`);
      const job = jobs.jobs.find(item => /^native-\d+$/.test(item.name) && item.status === "in_progress");
      const sourceControl = controls.find(run => job?.name === "native-" + run.id
        && Date.parse(run.created_at) < admitUntil);
      const waiting = job?.steps.find(step => step.name === "Coordinate on isolated ledger" && step.status === "in_progress");
      const ready = Date.parse(waiting?.started_at);
      const dispatchSlot = Math.ceil((Math.floor(ready / 60_000) + 2) / 2) * 2;
      // Exactly one eligible two-minute slot per native run, including after a lost HTTP response.
      if (sourceControl && Math.floor(scheduledTime / 60_000) === dispatchSlot) {
        native = candidate;
        control = sourceControl;
        break;
      }
    }
  } catch (error) {
    return {...state, result: "observation-unavailable", reason: error.message};
  }

  if (!native) return {...state, result: "await-native-schedule"};
  try {
    const response = await fetcher(repo + "/actions/workflows/" + trialWorkflow + "/dispatches",
      {headers, redirect: "manual", method: "POST",
       body: JSON.stringify({ref: "main", inputs: {native_run: String(native.id), production_run: String(control.id)}})});
    if (response.status !== 200) return {...state, result: "dispatch-unconfirmed", status: response.status};
    const receipt = await response.json();
    if (!Number.isSafeInteger(receipt.workflow_run_id) || receipt.workflow_run_id <= 0) {
      return {...state, result: "dispatch-unconfirmed"};
    }
    return {...state, result: "accepted", native: native.id, control: control.id, external: receipt.workflow_run_id};
  } catch {
    return {...state, result: "dispatch-unconfirmed"};
  }
}

export async function fallback(env, scheduledTime, now, fetcher = globalThis.fetch) {
  const starts = Date.parse(env.FALLBACK_TICK);
  const sha = env.FALLBACK_SHA;
  const branch = "codex/law-v22-batch-recovery";
  if (!Number.isFinite(starts) || Math.floor(scheduledTime / 60_000) !== starts / 60_000
      || now < starts || now >= starts + 5 * 60_000 || !/^[a-f\d]{40}$/.test(sha || "")
      || !env.GITHUB_DISPATCH_TOKEN) return null;
  const headers = {Authorization: "Bearer " + env.GITHUB_DISPATCH_TOKEN,
    Accept: "application/vnd.github+json", "Content-Type": "application/json",
    "X-GitHub-Api-Version": "2026-03-10", "User-Agent": "law-p04-overnight-fallback"};
  const workflow = repo + "/actions/workflows/" + trialWorkflow;
  try {
    const query = new URLSearchParams({ branch, head_sha: sha, event: "workflow_dispatch", per_page: "10" });
    const seen = await fetcher(workflow + "/runs?" + query, {headers, redirect: "manual"});
    if (seen.status !== 200) return {result: "fallback-history-unavailable", status: seen.status};
    if ((await seen.json()).total_count !== 0) return {result: "fallback-already-accepted"};
    const response = await fetcher(workflow + "/dispatches", {headers, redirect: "manual", method: "POST",
      body: JSON.stringify({ref: branch, inputs: {native_run: "fallback", production_run: sha}})});
    if (response.status !== 200) return {result: "fallback-unconfirmed", status: response.status};
    const receipt = await response.json();
    if (Number.isSafeInteger(receipt.workflow_run_id) && receipt.workflow_run_id > 0) {
      return {result: "fallback-accepted", run: receipt.workflow_run_id, sha};
    }
  } catch {
    // A lost response is reported. The Worker will never dispatch on a later slot.
  }
  return {result: "fallback-unconfirmed"};
}

export default {
  async scheduled(trigger, env) {
    const at = Date.now();
    const observation = await probe(env, trigger.scheduledTime, at);
    if (observation.result === "await-production-schedule") {
      const alternative = await fallback(env, trigger.scheduledTime, at);
      if (alternative) observation.fallback = alternative;
    }
    console.log(JSON.stringify(observation));
  },
};
