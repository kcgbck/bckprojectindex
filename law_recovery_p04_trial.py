"""Run one isolated P0-4 batch, with no collection or publication service adapters."""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
from tempfile import TemporaryDirectory
from time import sleep

from law_publication import git, remote_commit, snapshot_tree
from law_recovery_ledger import BatchLedger, batch_day, execute_reserved
from law_release_package import COMMIT, digest, encoded, require

UTC = timezone.utc
REPOSITORY = "kcgbck/bckprojectindex"
WORKFLOW = ".github/workflows/law-recovery-p04-trial.yml"
ORIGIN = f"https://github.com/{REPOSITORY}"
MOCK = {"kind": "mock-only", "sources": [{"id": "fixture-1", "text": "isolated schedule test"}]}


def authorized_input(args, env, now):
    slot = datetime.strptime(args.trial, "%Y%m%d%H%M").replace(tzinfo=UTC)
    event = env.get("GITHUB_EVENT_NAME")
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_WORKFLOW_REF") == f"{REPOSITORY}/{WORKFLOW}@refs/heads/main"
            and env.get("GITHUB_RUN_ATTEMPT") == "1" and event in {"schedule", "workflow_dispatch"},
            "Unexpected P0-4 workflow provenance")
    if event == "workflow_dispatch":
        require(args.dispatch_trial == args.trial, "Incorrect dispatch trial")
    else:
        require(args.schedule == args.expected_schedule and bool(args.expected_schedule),
                "Unexpected schedule slot")
    require(slot + timedelta(minutes=20) <= now < slot + timedelta(minutes=55), "Outside one-shot P0-4 window")
    return slot, "schedule" if event == "schedule" else "external"


def write_tree_commit(repo, files, parent):
    with TemporaryDirectory(prefix="law-p04-tree-") as folder:
        scratch = Path(folder)
        paths = {}
        for name, data in files.items():
            path = scratch / name
            path.write_bytes(data)
            paths[name] = path
        tree = snapshot_tree(repo, paths, scratch)
        ancestry = ["-p", parent] if parent else []
        return git(repo, "-c", "user.name=law-v2 trial", "-c", "user.email=law-v2[bot]@users.noreply.github.com",
                   "commit-tree", tree, *ancestry, "-m", "P0-4 mock publication").decode().strip()


def run_trial(repo, code, trial, source, run, *, clock, pause, hold_seconds):
    require(len(trial) == 12 and trial.isascii() and trial.isdigit(), "Invalid trial ref")
    state_ref = f"refs/heads/codex/law-recovery-p04-{trial}-state"
    data_ref = f"refs/heads/codex/law-recovery-p04-{trial}-data"
    ledger = BatchLedger(repo, code, clock, target=state_ref)
    observed = lambda: remote_commit(repo, state_ref)
    day = batch_day(clock())
    reservation = ledger.reserve(source, run, day)
    if reservation is None:
        row = ledger.read(observed())["batch"]
        require(row and row["day"] == day and row["status"] in {"reserved", "collecting", "publishing", "complete"},
                "No verifiable competing batch in the test ledger")
        return {"trial": trial, "run": run, "source": source, "decision": "skip-duplicate",
                "owner": row["run"] or row["dispatcher"], "observed_status": row["status"],
                "mock_collections": 0, "mock_publications": 0}

    def collect(_batch_day):
        require(remote_commit(repo, data_ref) is None, "Mock output already exists")
        # Hold the acquired run long enough for a delayed native schedule to overlap.
        pause(hold_seconds)
        body = encoded({"trial": trial, **MOCK})
        manifest = encoded({"trial": trial, "owner": run, "source": source, "sha256": digest(body)})
        return {"previous": observed(), "batch_hash": digest(body), "manifest_hash": digest(manifest),
                "files": {"mock-laws.json": body, "latest.json": manifest}}

    def publish(candidate):
        require(remote_commit(repo, data_ref) is None, "Conflicting isolated mock output")
        commit = write_tree_commit(repo, candidate["files"], None)
        # Creation is atomic. A non-fast-forward update of an existing ref is refused.
        git(repo, "push", "--no-follow-tags", "origin", f"{commit}:{data_ref}")

    def verify(intent):
        commit = remote_commit(repo, data_ref)
        require(commit and COMMIT.fullmatch(commit), "Missing isolated mock output")
        git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", commit)
        pointer = git(repo, "show", f"{commit}:latest.json")
        body = git(repo, "show", f"{commit}:mock-laws.json")
        require(json.loads(body) == {"trial": trial, **MOCK}
                and json.loads(pointer) == {"trial": trial, "owner": run, "source": source, "sha256": digest(body)}
                and digest(body) == intent["checked_batch"] and digest(pointer) == intent["candidate_manifest"],
                "Mock publication evidence mismatch")
        return {"commit": commit, "manifest_sha256": digest(pointer),
                "checked_batch_sha256": digest(body), "result": "PUBLISHED"}

    row = execute_reserved(ledger, reservation, run, code, collect, publish, verify)
    require(row and row["status"] == "complete", "Reserved batch did not finish")
    return {"trial": trial, "run": run, "source": source, "decision": "published",
            "mock_collections": 1, "mock_publications": 1, "receipt": row["receipt"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trial", required=True)
    parser.add_argument("--dispatch-trial", default="")
    parser.add_argument("--schedule", default="")
    parser.add_argument("--expected-schedule", required=True)
    parser.add_argument("--code", required=True)
    args = parser.parse_args()
    require(args.trial.isascii() and len(args.trial) == 12 and args.trial.isdigit(), "Invalid trial")
    now = lambda: datetime.now(UTC)
    _, source = authorized_input(args, os.environ, now())
    repo = Path.cwd()
    origin = git(repo, "remote", "get-url", "--push", "origin").decode().strip().removesuffix(".git")
    require(origin == ORIGIN and git(repo, "rev-parse", "HEAD").decode().strip() == args.code,
            "Unapproved trial checkout")
    run = f"{os.environ['GITHUB_RUN_ID']}:{os.environ['GITHUB_RUN_ATTEMPT']}"
    result = run_trial(repo, args.code, args.trial, source, run, clock=now, pause=sleep, hold_seconds=18 * 60)
    proof = "P04_RESULT " + json.dumps(result, sort_keys=True)
    print(proof, flush=True)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print("\n" + proof, file=out)


if __name__ == "__main__":
    main()
