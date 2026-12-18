"""Resume one isolated scheduler publication from measured attachment evidence."""

from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
import json
from pathlib import Path
from subprocess import SubprocessError

from law_attachment_daily import KST, SLOT_LIMIT
from law_attachment_state import SCHEDULER_CARRY_LEDGER_REF, durable_daily
from law_publication import git, remote_commit
from law_release_package import COMMIT, read_json, require
from law_revision_impact import revision_impact
from law_version_events import read_registry, read_snapshot


PREVIOUS = "2e23bd9a86ebdce69d5ba05f5aa4bb7ba7239c1d"
PREVIOUS_MANIFEST = "25fa484b899f084d2c057b38f195a7462c5a92e4239aac44d4b8d77f8fd84750"
DATA_REF = "refs/heads/codex/law-scheduler-live-49658198683-data"
PREVIOUS_DAY = date(2026, 12, 16)
TRIAL_DAY = date(2026, 12, 19)
AUDIT = "cloud-scheduler-carry-" + TRIAL_DAY.isoformat()

RESULTS = {"COLLECTED": 73, "DOWNLOAD_FAILED": 23, "BUDGET_DEFERRED": 401, "PDF_ALTERNATIVE": 1}
ROOT = Path(__file__).resolve().parents[1]


def carry_evidence(previous):
    status = read_json(previous / "run-status.json")
    index = read_json(previous / "attachments.json")["attachments"]
    checks = status["checks"]["attachments"]
    summary = read_json(previous / "revision-impact.json")["verification"]["results"]
    observed = datetime.fromisoformat(status["checked_at"]).astimezone(KST)
    cohort = {field: set() for field in RESULTS}
    for seq, row in index.items():
        proof = row.get("verification", {})
        if proof.get("observation_batch_sha256") == status["checked_batch_sha256"]:
            cohort[proof["status"]].add(seq)
    require(observed.date() == PREVIOUS_DAY and summary == RESULTS == {k: len(v) for k, v in cohort.items()}
            and checks.keys() == index.keys(), "Unexpected previous attachment audit")
    completed, failed, waiting = (cohort[k] for k in ("COLLECTED", "DOWNLOAD_FAILED", "BUDGET_DEFERRED"))
    billed = {seq for seq, row in checks.items() if row["metrics"]["requests"]}
    require(billed == completed | failed and len(billed) == SLOT_LIMIT
            and all(checks[seq]["metrics"]["requests"] == 1 for seq in billed),
            "Previous daily charge does not reconcile with measured requests")
    require(all(checks[seq]["sha256"] == index[seq]["verification"]["last_verified_sha256"]
                and checks[seq]["hash_verified_at"] == index[seq]["verification"]["last_verified_at"]
                for seq in completed), "Previously completed attachment proof changed")
    return index, checks, observed, completed, failed, waiting


def seed_rows(daily, evidence):
    index, checks, observed, completed, failed, waiting = evidence
    daily.index, daily.changed = index, {}
    billed = completed | failed
    timestamp = observed.isoformat()
    # The verified publication contains billed IDs and counts, not wire order.
    requests = [[PREVIOUS_DAY.isoformat(), n, seq, "reconstructed", timestamp]
                for n, seq in enumerate(sorted(billed), 1)]
    work = []
    for ids, state in ((completed, "DONE"), (failed, "FAILED"), (waiting, "PENDING")):
        for seq in ids:
            proof = index[seq].get("verification", {})
            work.append([seq, daily.identity(seq), checks[seq]["group"], state,
                         timestamp if seq in billed else None,
                         proof.get("last_verified_at"), proof.get("last_verified_sha256")])
    return {"control": [[1, PREVIOUS_DAY.isoformat(), None, None]],
            "requests": requests, "work": sorted(work)}


def seed(daily, evidence):
    rows = seed_rows(daily, evidence)
    with daily.db:
        daily.db.executemany("INSERT INTO requests VALUES(?,?,?,?,?)", rows["requests"])
        daily.db.executemany("INSERT INTO work VALUES(?,?,?,?,?,?,?,NULL)", rows["work"])


def takeover(repo, daily, state, expected, run, lookup_run):
    history = state.receipts
    rows = state.loaded["rows"]
    require(lookup_run is not None and history and state.loaded["day"] == TRIAL_DAY.isoformat()
            and rows["requests"] in ([], expected["requests"]),
            "Isolated attachment ledger has already run or has unverified request history")
    inherited = history[-1].get("inherited", "")
    require(isinstance(inherited, str) and COMMIT.fullmatch(inherited),
            "Missing inherited attachment checkpoint")
    runs = set()
    for i, entry in enumerate(history):
        owner = entry.get("run")
        receipt = {"run": owner, "previous": PREVIOUS, "inherited": inherited}
        if i:
            receipt["replaces_failed_run"] = history[i - 1]["run"]
        require(type(owner) is int and owner > 0 and owner != run and owner not in runs and entry == receipt,
                "Invalid or duplicate attachment ledger owner")
        runs.add(owner)
    checkpoint = json.loads(git(repo, "show", f"{inherited}:ledger.json"))
    require(checkpoint == {"day": PREVIOUS_DAY.isoformat(), "phase": "carry-seeded",
                           "grant": None, "rows": expected},
            "Inherited attachment checkpoint does not match the historical evidence")

    owner = history[-1]["run"]
    try:
        prior = lookup_run(owner)
    except (OSError, SubprocessError, ValueError):
        raise ValueError("Could not verify the previous attachment run") from None
    require(isinstance(prior, dict) and prior.get("id") == owner and prior.get("status") == "completed"
            and prior.get("conclusion") == "failure",
            "Previous attachment run was not confirmed as completed with failure")

    # The running checkpoint retains only the current and previous KST days.
    # Rehydrate the verified 12/16 rows for the carry proof without charging today.
    if not rows["requests"]:
        with daily.db:
            daily.db.executemany("INSERT INTO requests VALUES(?,?,?,?,?)", expected["requests"])
    return {"run": run, "previous": PREVIOUS, "inherited": inherited, "replaces_failed_run": owner}


@contextmanager
def resumed_ledger(repo, previous, run_id, *, clock=lambda: datetime.now(KST), transport=None, lookup_run=None):
    require(clock().astimezone(KST).date() == TRIAL_DAY, "Isolated attachment trial is outside its KST date")
    run = int(run_id)
    require(run > 0, "Invalid attachment run ID")
    evidence = carry_evidence(previous)
    observed = evidence[2]
    target = SCHEDULER_CARRY_LEDGER_REF
    if remote_commit(repo, target) is None:
        with durable_daily(repo, PREVIOUS, initialize=True, target=target, clock=lambda: observed) as (daily, state):
            seed(daily, evidence)
            state.phase = "carry-seeded"
    with durable_daily(repo, PREVIOUS, target=target, clock=clock, transport=transport) as (daily, state):
        expected = seed_rows(daily, evidence)
        rows = state.loaded["rows"]
        require(state.loaded["grant"] is None and rows["control"] == expected["control"]
                and rows["work"] == expected["work"],
                "Isolated attachment ledger has already run or does not match the historical evidence")
        if state.phase == "carry-running":
            receipt = takeover(repo, daily, state, expected, run, lookup_run)
        else:
            require(state.phase == "carry-seeded" and not state.receipts
                    and state.loaded["day"] == PREVIOUS_DAY.isoformat() and rows["requests"] == expected["requests"],
                    "Isolated attachment ledger has already run or does not match the historical evidence")
            receipt = {"run": run, "previous": PREVIOUS, "inherited": state.commit}
        state.phase = "carry-running"
        state.receipts.append(receipt)
        state.save(daily)
        yield daily, state, evidence


def carry_result(daily, state, evidence, candidate):
    _, _, _, completed, failed, waiting = evidence
    requests = dict(daily.db.execute("SELECT seq,count(*) FROM requests WHERE day=? GROUP BY seq", (daily.day,)))
    dates = dict(daily.db.execute("SELECT day,count(*) FROM requests GROUP BY day"))
    done = {seq for seq, in daily.db.execute("SELECT seq FROM work WHERE state='DONE'")}
    rechecked = requests.keys() & waiting
    completed_rechecked = sorted(requests.keys() & completed)
    hashes = read_json(candidate / "attachments.json")["attachments"]
    expected = evidence[0]
    preserved = sum(hashes.get(seq, {}).get("verification", {}).get("last_verified_sha256")
                    == expected[seq]["verification"]["last_verified_sha256"] for seq in completed)
    require(not completed_rechecked and completed <= done and preserved == len(completed)
            and 0 < sum(requests.values()) == daily.sent == daily.used() <= SLOT_LIMIT
            and dates == {PREVIOUS_DAY.isoformat(): SLOT_LIMIT, TRIAL_DAY.isoformat(): daily.used()} and rechecked,
            "Attachment carry trial failed budget, no-duplicate or completed-state verification")
    receipt = state.receipts[-1]
    report = {"inherited_ledger": receipt["inherited"], "requests_by_kst_date": dates,
              "prior_completed": len(completed), "prior_completed_retained": len(completed & done),
              "prior_completed_hashes_retained": preserved, "prior_completed_rerequested": len(completed_rechecked),
              "prior_failed": len(failed), "prior_failed_retried": len(requests.keys() & failed),
              "carry_inherited": len(waiting), "carry_attempted": len(rechecked),
              "carry_unrequested": len(waiting - rechecked),
              "carry_results": dict(Counter(hashes.get(seq, {}).get("verification", {}).get("status", "REMOVED")
                                            for seq in rechecked))}
    state.phase = "carry-checked"
    receipt["carry"] = report
    return report


def require_unchanged_completed(previous, batch, completed):
    registry = read_registry(ROOT / "config/law_registry.json")
    old = previous / "laws_data.json"
    current = batch / "laws_data.json"
    old_rows, rows = ({str(row["id"]): row for row in read_json(path)["data"]} for path in (old, current))
    before, after = read_snapshot(old, registry, exact=False), read_snapshot(current, registry)
    impact, ids = revision_impact(old_rows, rows, before, after)
    require(completed <= ids and completed.isdisjoint(impact["revalidate_attachment_ids"]),
            "Previously completed references changed; cannot compare this carry trial without revalidation")
