"""Fail and recover a synthetic nightly batch using the normal Git-backed ledger."""
import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re

from law_publication import git, remote_commit
from law_recovery_ledger import BatchLedger, execute_reserved
from law_recovery_p04_trial import ORIGIN, REPOSITORY, WORKFLOW, write_tree_commit
from law_release_package import COMMIT, digest, encoded, require


BRANCH = "codex/law-v22-batch-recovery"
REQUEST = re.compile(r"retry-(\d{4}-\d{2}-\d{2})-([1-3])", re.ASCII)


class InjectedFailure(Exception):
    """The synthetic first attempt stopped before building a publication."""


def fixture(day, version):
    laws = encoded({"kind": "mock-only", "batch_day": day, "version": version,
                    "sources": [{"id": "fixture-1"}]})
    return {"mock-laws.json": laws, "latest.json": encoded({"sha256": digest(laws)})}


def replay(repo, code, day, attempt, run, *, clock):
    trial = day.replace("-", "") + "1401"
    state_ref = f"refs/heads/codex/law-recovery-p04-{trial}-state"
    data_ref = f"refs/heads/codex/law-recovery-p04-{trial}-data"
    ledger = BatchLedger(repo, code, clock, target=state_ref)
    baseline = fixture(day, "previous")
    updated = fixture(day, "current")

    def state():
        return ledger.read(remote_commit(repo, state_ref))["batch"]

    def read(commit):
        require(commit and COMMIT.fullmatch(commit), "Missing isolated publication")
        git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", commit)
        require(git(repo, "ls-tree", "--name-only", commit).splitlines() == [b"latest.json", b"mock-laws.json"],
                "Unexpected mock tree")
        return {name: git(repo, "show", f"{commit}:{name}") for name in updated}

    def push(files, parent):
        commit = write_tree_commit(repo, files, parent)
        git(repo, "push", "--no-follow-tags", "origin", f"{commit}:{data_ref}")
        require(remote_commit(repo, data_ref) == commit, "Mock pointer write cannot be confirmed")
        return commit

    def verify(intent):
        commit = remote_commit(repo, data_ref)
        payload = read(commit)
        ancestry = git(repo, "rev-list", "--parents", "-1", commit).decode().split()
        require(ancestry == [commit, intent["previous"]] and read(ancestry[1]) == baseline,
                "Mock predecessor must remain accessible")
        require(payload == updated and digest(payload["mock-laws.json"]) == intent["checked_batch"]
                and digest(payload["latest.json"]) == intent["candidate_manifest"], "Mock hash mismatch")
        return {"commit": commit, "checked_batch_sha256": intent["checked_batch"],
                "manifest_sha256": intent["candidate_manifest"], "result": "PUBLISHED"}

    result = {"day": day, "trial": trial, "attempt": attempt, "run": run,
              "mock_collections": 0, "mock_publications": 0}
    current = state()
    if current and current["status"] == "complete":
        require(verify(current["intent"]) == current["receipt"], "Saved receipt differs from readback")
        return result | {"state": "complete", "receipt": current["receipt"]}

    reservation = ledger.reserve("external", run, day, expected_attempt=attempt)
    if reservation is None:
        return result | {"state": "skipped"}

    previous = None

    def collect(batch_day):
        nonlocal previous
        require(batch_day == day, "Batch day drift")
        previous = remote_commit(repo, data_ref)
        if previous is None and attempt == 1:
            previous = push(baseline, None)
        require(read(previous) == baseline, "Unexpected previous mock snapshot")
        if attempt == 1:
            raise InjectedFailure()
        return {"previous": previous, "batch_hash": digest(updated["mock-laws.json"]),
                "manifest_hash": digest(updated["latest.json"])}

    def publish(candidate):
        require(remote_commit(repo, data_ref) == candidate["previous"], "Mock predecessor has changed")
        push(updated, candidate["previous"])

    try:
        done = execute_reserved(ledger, reservation, run, code, collect, publish, verify)
    except InjectedFailure:
        require(remote_commit(repo, data_ref) == previous and read(previous) == baseline,
                "Mock pointer changed during injected failure")
        owner = state()
        require(owner and owner["run"] == run and owner["status"] == "collecting", "Batch ownership lost")
        failure = ledger.fail(owner, {"terminal": True, "publication": "absent",
                                      "run": run, "reason": "transient"})
        return result | {"state": failure["status"], "retry_after": failure["retry_after"],
                         "previous": previous}
    require(done and done["status"] == "complete", "Mock publication not acknowledged")
    return result | {"state": "complete", "receipt": done["receipt"],
                     "mock_collections": 1, "mock_publications": 1}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("request")
    parser.add_argument("code")
    args = parser.parse_args()
    match = REQUEST.fullmatch(args.request)
    require(match and date.fromisoformat(match[1]).isoformat() == match[1], "Invalid recovery request")
    env = os.environ
    require(env["GITHUB_REPOSITORY"] == REPOSITORY and env["GITHUB_REF"] == f"refs/heads/{BRANCH}"
            and env["GITHUB_WORKFLOW_REF"] == f"{REPOSITORY}/{WORKFLOW}@refs/heads/{BRANCH}"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_RUN_ATTEMPT"] == "1",
            "Unexpected workflow provenance")
    repo = Path.cwd()
    require(COMMIT.fullmatch(args.code) and git(repo, "rev-parse", "HEAD").decode().strip() == args.code
            and env["GITHUB_SHA"] == args.code, "Unapproved checkout")
    require(git(repo, "remote", "get-url", "--push", "origin").decode().strip().removesuffix(".git") == ORIGIN,
            "Unexpected mock origin")
    result = replay(repo, args.code, match[1], int(match[2]), env["GITHUB_RUN_ID"] + ":1",
                    clock=lambda: datetime.now(timezone.utc))
    evidence = json.dumps(result, sort_keys=True)
    print("LAW_RECOVERY_RETRY " + evidence)
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        print("state=" + result["state"], file=out)
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print("LAW_RECOVERY_RETRY " + evidence, file=out)


if __name__ == "__main__":
    main()
