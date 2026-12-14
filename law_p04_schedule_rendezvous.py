"""Gate the overnight P0-4 trial on real GitHub schedule receipts."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from subprocess import check_output
from time import monotonic, sleep

from law_publication import git, remote_commit
from law_recovery_ledger import BatchLedger
from law_recovery_p04_trial import ORIGIN, REPOSITORY, WORKFLOW, run_trial
from law_release_package import COMMIT, require


START = datetime.fromisoformat("2026-12-13T14:00:00+00:00")
ADMIT_FROM = START + timedelta(minutes=20)
ADMIT_UNTIL = START + timedelta(hours=23, minutes=48)
TRIAL = "202612131400"
TRIAL_WORKFLOW = 451936638
PRODUCTION_WORKFLOW = 255148911
NATIVE_CRON = "7-52/15 * 13,14 12 *"
EXTERNAL_TITLE = "Law P0-4 202612131400 / external "
STATE_REF = f"refs/heads/codex/law-recovery-p04-{TRIAL}-state"
RACE_STEP = "Coordinate on isolated ledger"


def now():
    return datetime.now(timezone.utc)


def api(path):
    return json.loads(check_output(["gh", "api", f"repos/{REPOSITORY}/{path}"], timeout=14))


def instant(stamp):
    return datetime.fromisoformat(stamp)


def list_runs(workflow, event):
    payload = api(f"actions/workflows/{workflow}/runs?branch=main&event={event}&per_page=100"
                  "&created=%3E%3D2026-12-13T14%3A00%3A00Z")
    rows = payload["workflow_runs"]
    require(payload["total_count"] == len(rows) < 100, "Incomplete run history")
    return rows


def is_production_control(run):
    return (run["workflow_id"] == PRODUCTION_WORKFLOW and run["event"] == "schedule"
            and run["head_branch"] == "main" and run["path"] == ".github/workflows/update.yml"
            and run["run_attempt"] == 1 and START <= instant(run["created_at"]) < ADMIT_UNTIL)


def native_receipt(run, required_head):
    require(run["workflow_id"] == TRIAL_WORKFLOW and run["event"] == "schedule"
            and run["head_branch"] == "main" and run["path"] == WORKFLOW
            and run["head_sha"] == required_head and run["run_attempt"] == 1
            and START <= instant(run["created_at"]) < ADMIT_UNTIL, "Invalid native schedule receipt")
    return run


def native_jobs(identifier, control):
    jobs = api(f"actions/runs/{identifier}/attempts/1/jobs")["jobs"]
    return any(job["name"] == f"native-{control}" and job["status"] == "in_progress"
               and any(step["name"] == RACE_STEP and step["status"] == "in_progress"
                       for step in job["steps"]) for job in jobs)


def emit(name, result):
    line = f"{name} " + json.dumps(result, sort_keys=True)
    print(line, flush=True)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print(f"\n{line}", file=out)


def observe(identifier, workflow_head):
    emit("P04_NATIVE_RECEIPT", {"run": identifier, "sha": workflow_head, "cron": NATIVE_CRON,
                                "observed_at": now().isoformat()})
    if not ADMIT_FROM <= now() < ADMIT_UNTIL:
        return
    native_receipt(api(f"actions/runs/{identifier}"), workflow_head)
    controls = list_runs(PRODUCTION_WORKFLOW, "schedule")
    control = next((run for run in controls if is_production_control(run)), None)
    if any(run["head_sha"] == workflow_head and run["display_title"].startswith(EXTERNAL_TITLE)
           for run in list_runs(TRIAL_WORKFLOW, "workflow_dispatch")):
        return
    if control:
        emit("P04_PRODUCTION_RECEIPT", {key: control.get(key) for key in
                                       ("id", "event", "created_at", "run_started_at", "status", "conclusion")})
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        print(f"control={control['id'] if control else 0}", file=out)


def coordinate(mode, args, identifier, workflow_head):
    require(ADMIT_FROM <= now() < ADMIT_UNTIL, "Outside overnight collision admission")
    require(args.control.isascii() and args.control.isdigit(), "Missing production receipt")
    if args.control != "0":
        require(is_production_control(api(f"actions/runs/{args.control}")), "Wrong production schedule receipt")
    repo = Path.cwd()
    require(git(repo, "remote", "get-url", "--push", "origin").decode().strip().removesuffix(".git") == ORIGIN,
            "Unexpected trial remote")
    require(COMMIT.fullmatch(args.code) and git(repo, "rev-parse", "HEAD").decode().strip() == args.code,
            "Unapproved collection code")
    if mode == "native":
        native_receipt(api(f"actions/runs/{identifier}"), workflow_head)
        until = monotonic() + 360
        while monotonic() < until:
            head = remote_commit(repo, STATE_REF)
            if head:
                batch = BatchLedger(repo, args.code, now, target=STATE_REF).read(head)["batch"]
                if batch and batch["source"] == "external" and batch["status"] == "collecting":
                    break
                if batch and batch["status"] in {"complete", "publishing"}:
                    emit("P04_WINDOW_MISSED", {"run": identifier, "trial": TRIAL, "status": batch["status"]})
                    return
            sleep(4)
        else:
            emit("P04_WINDOW_MISSED", {"run": identifier, "trial": TRIAL, "status": "no-external-claim"})
            return
        source, hold = "schedule", 0
    else:
        require(args.native.isascii() and args.native.isdigit() and args.native != identifier,
                "Native schedule ID is missing")
        native_receipt(api(f"actions/runs/{args.native}"), workflow_head)
        require(native_jobs(args.native, args.control), "Native job is not waiting on the trial ledger")
        source, hold = "external", 105

    result = run_trial(repo, args.code, TRIAL, source, f"{identifier}:1",
                       clock=now, pause=sleep, hold_seconds=hold)
    emit("P04_RESULT", result | {"control_run": args.control,
                                 "native_run": identifier if mode == "native" else args.native,
                                 "observed_at": now().isoformat()})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("observe", "native", "external"))
    parser.add_argument("--control", default="")
    parser.add_argument("--native", default="")
    parser.add_argument("--code", default="")
    args = parser.parse_args()
    env = os.environ
    event = "workflow_dispatch" if args.mode == "external" else "schedule"
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{WORKFLOW}@refs/heads/main"
            and env.get("GITHUB_RUN_ATTEMPT") == "1" and env.get("GITHUB_EVENT_NAME") == event,
            "Unexpected workflow provenance")
    if event == "schedule":
        require(env.get("P04_NATIVE_CRON") == NATIVE_CRON, "Unexpected GitHub schedule")
    identifier, workflow_head = env["GITHUB_RUN_ID"], env["GITHUB_SHA"]
    require(identifier.isascii() and identifier.isdigit() and COMMIT.fullmatch(workflow_head),
            "Missing GitHub execution identity")
    if args.mode == "observe":
        observe(identifier, workflow_head)
    else:
        coordinate(args.mode, args, identifier, workflow_head)


if __name__ == "__main__":
    main()
