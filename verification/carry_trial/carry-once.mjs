const due = Date.parse("2026-12-19T15:10:00+09:00");
const prefix = "https://api.github.com/repos/kcgbck/bckprojectindex";
const workflow = "/actions/workflows/255148911";
const branch = "codex/law-v22-batch-recovery";
const audit = "cloud-scheduler-carry-2026-12-19";
const prior = "2e23bd9a86ebdce69d5ba05f5aa4bb7ba7239c1d";

export async function dispatch(env, scheduled, now, send = fetch) {
  if (!(scheduled >= due && scheduled < due + 60_000) || now < due || now >= due + 10 * 60_000) {
    return { state: "outside-trial" };
  }
  const code = env.CARRY_CODE_SHA;
  if (!/^[0-9a-f]{40}$/.test(code || "") || !env.GITHUB_DISPATCH_TOKEN) return { state: "unconfigured" };
  const headers = {
    Authorization: "Bearer " + env.GITHUB_DISPATCH_TOKEN,
    Accept: "application/vnd.github+json",
    "Content-Type": "application/json",
    "X-GitHub-Api-Version": "2026-03-10",
    "User-Agent": "isolated-law-attachment-carry",
  };
  const get = async path => {
    const response = await send(prefix + path, { headers, redirect: "error", signal: AbortSignal.timeout(15_000) });
    if (!response.ok) throw Error("Unverified GitHub response");
    return response.json();
  };
  try {
    const [meta, head, data] = await Promise.all([
      get(workflow),
      get("/branches/" + encodeURIComponent(branch)),
      get("/branches/" + encodeURIComponent("codex/law-scheduler-live-49658198683-data")),
    ]);
    if (meta.path !== ".github/workflows/update.yml" || meta.state !== "active" ||
        head.commit?.sha !== code || data.commit?.sha !== prior) return { state: "unverified-target" };
    const query = new URLSearchParams({ branch, event: "workflow_dispatch",
      created: ">=" + new Date(due).toISOString(), per_page: "100" });
    const recent = await get(workflow + "/runs?" + query);
    if (!Array.isArray(recent.workflow_runs) || recent.total_count !== recent.workflow_runs.length ||
        recent.total_count >= 100) return { state: "unverified-history" };
    const previous = recent.workflow_runs.find(row => row.display_title === "V2 validation / publish-live-v2 / " + audit);
    if (previous) return { state: "already-dispatched", run: previous.id };
    const response = await send(prefix + workflow + "/dispatches", {
      method: "POST", headers, redirect: "error", signal: AbortSignal.timeout(20_000),
      body: JSON.stringify({ ref: branch, inputs: { phase: "publish-live-v2", audit_id: audit,
        scheduler_sha: code, publication_previous: prior,
        publication_previous_manifest: "25fa484b899f084d2c057b38f195a7462c5a92e4239aac44d4b8d77f8fd84750",
        publication_base: "a13c72269987309474b556c9b3870568519c5a9f" } }),
    });
    if (response.status === 204) return { state: "accepted-without-run-id" };
    if (response.status !== 200) return { state: "dispatch-unconfirmed", status: response.status };
    const { workflow_run_id: run } = await response.json();
    return Number.isSafeInteger(run) && run > 0 ? { state: "accepted", run } : { state: "dispatch-unconfirmed" };
  } catch {
    return { state: "unconfirmed" };
  }
}

export default {
  async scheduled(event, env) {
    event.noRetry?.();
    console.log(JSON.stringify(await dispatch(env, event.scheduledTime, Date.now())));
  },
};
