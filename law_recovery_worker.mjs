const endpoint = "https://api.github.com/repos/kcgbck/bckprojectindex";
const ref = "codex/law-v22-batch-recovery";
const workflow = "actions/workflows/update.yml";
const contract = /^[0-9a-f]{40}$/;
const dayMs = 86_400_000;
const kstOffset = 9 * 3_600_000;
const cutoff = 23 * 3_600_000;

export function slotAt(milliseconds) {
  const local = milliseconds + kstOffset;
  const localMidnight = Math.floor((local - cutoff) / dayMs) * dayMs;
  return {
    day: new Date(localMidnight).toISOString().slice(0, 10),
    time: localMidnight + cutoff - kstOffset,
  };
}

async function read(path, env, pull) {
  const headers = {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2026-03-10",
    "User-Agent": "law-v22-recovery-observer",
  };
  if (env.GITHUB_READ_TOKEN) headers.Authorization = "Bearer " + env.GITHUB_READ_TOKEN;
  const result = await pull(endpoint + "/" + path, { headers, redirect: "error" });
  if (!result.ok) throw new Error("GitHub read returned HTTP " + result.status);
  return result.json();
}

export async function observe(env, scheduledTime, now, pull = fetch) {
  const slot = slotAt(scheduledTime);
  const elapsed = Math.floor((now - slot.time) / 60_000);
  const evidence = { day: slot.day, scheduledTime, elapsed, requests: 0 };
  if (slot.day !== slotAt(now).day || elapsed < 0) return { ...evidence, state: "stale-slot" };
  if (!contract.test(env.RECOVERY_SHA || "")) return { ...evidence, state: "unconfigured" };

  try {
    const query = new URLSearchParams({
      branch: ref, event: "workflow_dispatch", created: ">=" + new Date(slot.time).toISOString(),
      per_page: "100",
    });
    evidence.requests++;
    const page = await read(workflow + "/runs?" + query, env, pull);
    const rows = page.workflow_runs;
    if (!Array.isArray(rows) || rows.length !== page.total_count || rows.length > 100 ||
        rows.some(run => !Number.isSafeInteger(run.id) || !run.display_title) ||
        new Set(rows.map(run => run.id)).size !== rows.length) {
      return { ...evidence, state: "unverified-history" };
    }
    const matches = rows.filter(run => run.display_title === "Law recovery mock / " + slot.day);
    if (matches.some(run => run.head_branch !== ref || run.head_sha !== env.RECOVERY_SHA ||
        run.event !== "workflow_dispatch" || run.path !== ".github/workflows/update.yml")) {
      return { ...evidence, state: "unverified-run" };
    }
    if (matches.some(run => run.status !== "completed")) {
      return { ...evidence, state: "running" };
    }
    for (const run of matches) {
      if (run.conclusion !== "success") continue;
      if (!Number.isSafeInteger(run.run_attempt) || run.run_attempt < 1 || evidence.requests >= 5) {
        return { ...evidence, state: "unverified-run" };
      }
      evidence.requests++;
      const result = await read("actions/runs/" + run.id + "/attempts/" + run.run_attempt + "/jobs?per_page=100", env, pull);
      if (!Array.isArray(result.jobs) || result.jobs.length !== result.total_count) {
        return { ...evidence, state: "unverified-run" };
      }
      const proved = result.jobs.some(job => job.name === "schedule-recovery-mock" &&
        job.run_id === run.id && job.head_sha === env.RECOVERY_SHA && job.conclusion === "success" &&
        job.steps?.some(step => step.name === "Verify isolated recovery and snapshot" && step.conclusion === "success"));
      if (proved) return { ...evidence, state: "complete", run: run.id };
    }
    if (matches.length) return { ...evidence, state: "reconcile-existing" };
    return { ...evidence, state: "missing", wouldRequest: elapsed >= 20, targetExceeded: elapsed > 30 };
  } catch {
    return { ...evidence, state: "read-error" };
  }
}

export default {
  async scheduled(controller, env) {
    const result = await observe(env, controller.scheduledTime, Date.now());
    console.log(JSON.stringify(result));
  },
};
