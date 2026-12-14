"""Run an approved pair of real collections on isolated recovery refs."""
import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import re

from law_attachment_daily import KST, SLOT_LIMIT
from law_attachment_state import LIVE_RETRY_LEDGER_REF, durable_daily
from law_live_publication import prepare_live
from law_publication import LIVE_RETRY_DATA_REF, git, previous_pointer, publish, remote_commit, verify_public
from law_publication_checks import verify_no_secret
from law_recovery_ledger import BatchLedger, batch_day, execute_reserved
from law_recovery_p04_trial import ORIGIN, REPOSITORY, WORKFLOW
from law_recovery_retry_mock import BRANCH
from law_release_package import COMMIT, digest, encoded, file_record, read_json, require
from law_t25_live import collect, unpack


SEED = "9430ed122230bbc5c1f1a3af53617771ef2ff2f7"
SEED_MANIFEST = "8a89ab3706d519b6ce33b7e1784e83125a6825aa8fdf9a1330f939a48175552e"
BUDGET_DAY = "2026-12-15"
REQUEST = re.compile(r"retry-live-(\d{4}-\d{2}-\d{2})-([12])", re.ASCII)


class StopBeforePublish(Exception):
    """The campaign's first validated candidate stopped at the publication boundary."""


def request_rows(daily):
    return daily.db.execute("SELECT slot,seq,category,started FROM requests WHERE day=? ORDER BY slot",
                            (daily.day,)).fetchall()


def completed_checks(daily):
    return daily.db.execute("SELECT seq,identity,verified,digest FROM work WHERE state='DONE' ORDER BY seq").fetchall()


def run(revision, day, attempt, owner, workspace, hwp, releases, secret, *, clock):
    repo = Path.cwd()
    state_ref = "refs/heads/codex/law-recovery-p04-" + day.replace("-", "") + "1492-state"
    ledger = BatchLedger(repo, revision, clock, target=state_ref)
    reservation = ledger.reserve("external", owner, day, expected_attempt=attempt)
    result = {"day": day, "attempt": attempt, "run": owner}
    if reservation is None:
        return result | {"state": "skipped"}

    workspace.mkdir()
    previous = workspace / "previous"
    archives = workspace / "verified-archives"
    candidate = workspace / "candidate"
    base = baseline_pointer = None

    def validate_and_prepare(work_day):
        nonlocal base, baseline_pointer
        require(work_day == day and remote_commit(repo, LIVE_RETRY_DATA_REF) == SEED,
                "Isolated baseline changed before collection")
        baseline_pointer = previous_pointer(repo, SEED, LIVE_RETRY_DATA_REF)
        require(baseline_pointer["manifest_sha256"] == SEED_MANIFEST, "Unapproved baseline manifest")
        unpack(repo, SEED, previous)
        base = read_json(previous / "manifest.json")["base_commit"]
        verify_public(previous, base, file_record(previous / "laws_data.json")["sha256"],
                      SEED_MANIFEST, published=True)
        result["previous"] = SEED

        with durable_daily(repo, revision, initialize=attempt == 1, target=LIVE_RETRY_LEDGER_REF,
                           clock=clock) as (daily, state):
            require(daily.day == BUDGET_DAY and state.phase == ("ready" if attempt == 1 else "candidate-1"),
                    "Wrong attachment ledger date or phase")
            inherited_commit = state.commit if attempt == 2 else None
            inherited = request_rows(daily)
            done = completed_checks(daily)
            if attempt == 2:
                prior, = state.receipts
                require(prior["day"] == day and prior["attempt"] == 1 and prior["budget"]["day_kst"] == daily.day
                        and prior["budget"]["requests"] == state.inherited_charge == len(inherited) > 0
                        and prior["requests_sha256"] == digest(encoded(inherited))
                        and prior["verified_attachments"] == len(done)
                        and prior["checks_sha256"] == digest(encoded(done)), "Attachment checkpoint did not carry over")
            daily.ceiling = 24 if attempt == 1 else SLOT_LIMIT
            batch, future = workspace / "batch", workspace / "future.json"
            collect(batch, future)
            report = prepare_live(batch, previous, candidate, revision, SEED, base, SEED_MANIFEST,
                                  hwp_tools=hwp, future_input=future, release_directory=releases, daily=daily,
                                  source_package=archives)
            require(verify_public(candidate, base, report["batch_sha256"], report["manifest_sha256"])["coverage"]
                    ["laws"] == report["live"]["source_count"] == report["live"]["fetched_count"] == 178
                    and report["live"]["notebooklm_count"] == 11, "Unexpected live coverage")
            verify_no_secret(candidate, secret)
            budget = daily.report()
            rows = request_rows(daily)
            verified = completed_checks(daily)
            require(rows[:len(inherited)] == inherited
                    and len(rows) == budget["requests"] == state.inherited_charge + budget["run_requests"]
                    and 0 < budget["run_requests"] and len(rows) <= daily.ceiling <= SLOT_LIMIT
                    and daily.now().date().isoformat() == daily.day, "Live attachment accounting mismatch")
            completed_before = {row[0] for row in done}
            duplicates = completed_before.intersection(row[1] for row in rows[len(inherited):])
            require(not duplicates, "Retry requested previously verified attachments")
            hashes = {name: file_record(archives / name)["sha256"] for name in report["live"]["hashes"]}
            require(hashes == report["live"]["hashes"], "Live ZIP or manifest hash mismatch")
            result.update(sources=178, notebooklm=11, zip_hashes=hashes,
                          zip_bytes=report["live"]["package_bytes"], batch_sha256=report["batch_sha256"],
                          budget=budget, inherited_requests=len(inherited), inherited_checks=len(done),
                          inherited_ledger=inherited_commit, verified_attachments=len(verified),
                          requests_sha256=digest(encoded(rows)), checks_sha256=digest(encoded(verified)),
                          repeat_verified_requests=len(duplicates))
            state.phase = f"candidate-{attempt}"
            state.receipts.append(dict(result))
        result["attachment_ledger"] = state.commit
        return {"previous": SEED, "batch_hash": report["batch_sha256"],
                "manifest_hash": report["manifest_sha256"]}

    def ship(intent):
        require(batch_day(clock()) == day and clock().astimezone(KST).date().isoformat() == BUDGET_DAY
                and remote_commit(repo, LIVE_RETRY_DATA_REF) == intent["previous"], "Publication gate drifted")
        if attempt == 1:
            raise StopBeforePublish()
        scratch = workspace / "publish"
        scratch.mkdir()
        manifest = verify_public(candidate, base, intent["batch_hash"], intent["manifest_hash"])
        receipt = publish(repo, candidate, manifest, SEED, scratch, target=LIVE_RETRY_DATA_REF)
        require(receipt["result"] == "PUBLISHED", "Isolated latest pointer was not advanced")

    def verify(intent):
        commit = remote_commit(repo, LIVE_RETRY_DATA_REF)
        require(commit != SEED and commit, "Missing new isolated publication")
        readback = workspace / "readback"
        unpack(repo, commit, readback)
        parents = [line[7:].decode() for line in git(repo, "cat-file", "-p", commit).split(b"\n\n", 1)[0]
                   .splitlines() if line.startswith(b"parent ")]
        pointer = previous_pointer(repo, commit, LIVE_RETRY_DATA_REF)
        require(parents == [SEED] and pointer["previous_commit"] == SEED
                and pointer != baseline_pointer
                and previous_pointer(repo, SEED, LIVE_RETRY_DATA_REF) == baseline_pointer,
                "Latest pointer advanced unexpectedly or previous snapshot was lost")
        require(verify_public(readback, base, intent["checked_batch"], intent["candidate_manifest"],
                              published=True)["coverage"]["laws"] == 178
                and len(list((readback / "laws_consolidated").glob("*.txt"))) == 11,
                "Published isolated coverage differs from the verified candidate")
        return {"commit": commit, "checked_batch_sha256": intent["checked_batch"],
                "manifest_sha256": pointer["manifest_sha256"], "result": "PUBLISHED"}

    try:
        completed = execute_reserved(ledger, reservation, owner, revision, validate_and_prepare, ship, verify)
    except StopBeforePublish:
        head = remote_commit(repo, LIVE_RETRY_DATA_REF)
        require(head == SEED and previous_pointer(repo, SEED, LIVE_RETRY_DATA_REF) == baseline_pointer,
                "Injected stop did not preserve the previous pointer")
        active = ledger.read(remote_commit(repo, state_ref))["batch"]
        require(active["status"] == "publishing" and active["run"] == owner, "Publication intent lost")
        failure = ledger.fail(active, {"terminal": True, "publication": "absent", "data_head": head,
                                       "run": owner, "reason": "transient"})
        return result | {"state": failure["status"], "retry_after": failure["retry_after"],
                         "pointer": head, "publications": 0}
    require(completed and completed["status"] == "complete", "Recovery receipt is absent")
    return result | {"state": "complete", "receipt": completed["receipt"], "publications": 1}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("workspace", "hwp-tools", "releases", "proof"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    env = os.environ
    clock = lambda: datetime.now(timezone.utc)
    request = REQUEST.fullmatch(env["RECOVERY_REQUEST"])
    sha = env["APPROVED_SHA"]
    require(request and request[1] == batch_day(clock()) and clock().astimezone(KST).date().isoformat() == BUDGET_DAY
            and env["GITHUB_REPOSITORY"] == REPOSITORY and env["GITHUB_REF"] == f"refs/heads/{BRANCH}"
            and env["GITHUB_WORKFLOW_REF"] == f"{REPOSITORY}/{WORKFLOW}@refs/heads/{BRANCH}"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch" and env["GITHUB_RUN_ATTEMPT"] == "1"
            and COMMIT.fullmatch(sha) and sha == env["GITHUB_SHA"] == git(Path.cwd(), "rev-parse", "HEAD").decode().strip()
            and git(Path.cwd(), "remote", "get-url", "--push", "origin").decode().strip().removesuffix(".git") == ORIGIN,
            "Unapproved live recovery input or workflow")
    secret = env.get("LAW_API_KEY")
    require(secret, "LAW_API_KEY is not configured")
    evidence = run(sha, request[1], int(request[2]), env["GITHUB_RUN_ID"] + ":1",
                   args.workspace, args.hwp_tools, args.releases, secret, clock=clock)
    args.proof.write_bytes(encoded(evidence))
    with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as out:
        print("state=" + evidence["state"], file=out)
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print("LAW_RECOVERY_LIVE " + encoded(evidence).decode().strip(), file=out)


if __name__ == "__main__":
    main()
