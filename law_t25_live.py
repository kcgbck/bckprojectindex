"""One-day, GitHub-hosted T25 trial on isolated validation refs."""
from datetime import datetime, time
from io import BytesIO
from pathlib import Path
import argparse
import os
import subprocess
import tarfile

from law_attachment_daily import KST, SLOT_LIMIT
from law_attachment_state import T25_LEDGER_REF, durable_daily
from law_live_publication import prepare_live
from law_publication import T25_DATA_REF, git, previous_pointer, publish, remote_commit, verify_public
from law_publication_checks import verify_no_secret
from law_publication_state import CURRENT_STATUS
from law_release_package import COMMIT, encoded, file_record, read_json, require


ROOT = Path(__file__).resolve().parent
SEED = "65c6c3dd435f76a0fd5cb7a17877e2642a712ae5"
SEED_MANIFEST = "c9d79fe7c9c8fe68904085b06d9eb7da1e224bf05eb5f20628aec5fd2163cd4d"
CRONS = {"0 14 12 12 *": "scheduled", "35 14 12 12 *": "recover"}
# Keep the trial below the shared daily maximum and leave real work for the recovery run.
CEILINGS = {"preflight": 8, "scheduled": 24, "recover": 48}


def phase_for(event, cron, now, day):
    require(now.astimezone(KST).date().isoformat() == day, "Outside the approved T25 date")
    wall = now.astimezone(KST).time()
    if event == "workflow_dispatch":
        require(wall < time(23), "T25 preflight must start before the nightly slots")
        return "preflight"
    require(event == "schedule" and cron in CRONS, "Unknown T25 event")
    phase = CRONS[cron]
    require(wall >= (time(23) if phase == "scheduled" else time(23, 35)), "T25 cron started before its slot")
    return phase


def gate(phase, preceding, remaining, backlog):
    allowed = {"preflight": {"ready"}, "scheduled": {"preflight-done"},
               "recover": {"preflight-done", "scheduled", "scheduled-done"}}
    require(preceding in allowed[phase], "Unexpected or already completed T25 predecessor")
    if phase == "recover":
        require(remaining > 0 and (backlog or preceding != "scheduled-done"),
                "No attachment backlog or budget for T25 recovery")


def trial_passed(receipts):
    if [row["phase"] for row in receipts] != ["preflight", "scheduled", "recover"]:
        return False
    if [row["event"] for row in receipts] != ["workflow_dispatch", "schedule", "schedule"]:
        return False
    if len({row["run_id"] for row in receipts}) != 3 or len({row["budget"]["day_kst"] for row in receipts}) != 1:
        return False
    preceding = 0
    for row in receipts:
        budget = row["budget"]
        if (row["sources"] != 178 or row["notebooklm"] != 11 or not row["prior_pointer_verified"]
                or budget["run_requests"] <= 0 or budget["requests"] != preceding + budget["run_requests"]
                or budget["requests"] > SLOT_LIMIT):
            return False
        preceding = budget["requests"]
    return all(second["prior_data_commit"] == first["data_commit"]
               and second["ledger_inherited"] is not None
               and second["inherited_checks"] == first["budget"]["states"].get("DONE", 0) > 0
               for first, second in zip(receipts, receipts[1:]))


def unpack(repo, commit, output):
    git(repo, "fetch", "--no-tags", "--depth=1", "origin", commit)
    output.mkdir()
    with tarfile.open(fileobj=BytesIO(git(repo, "archive", commit))) as archive:
        archive.extractall(output, filter="data")


def collect(work, future):
    work.mkdir()
    node = lambda script, *params, cwd=ROOT: subprocess.run(
        ["node", str(ROOT / script), *map(str, params)], cwd=cwd, check=True, timeout=1800)
    node("update_laws.js", cwd=work)
    node("validate_batch_publication.cjs", work)
    node("validate_laws.js", work)
    node("law_future.cjs", work / "laws_data.json", future)


def run_trial(repo, code, phase, workspace, hwp_tools, releases, secret, *, clock, approved_day,
              event, run_id, collect_batch=collect, transport=None):
    require(COMMIT.fullmatch(code) and git(repo, "rev-parse", "HEAD").decode().strip() == code,
            "T25 code revision mismatch")
    workspace.mkdir()
    head = remote_commit(repo, T25_DATA_REF)
    prior_commit = head or SEED
    require(head is not None or phase == "preflight", "Missing T25 publication predecessor")
    previous = workspace / "previous"
    unpack(repo, prior_commit, previous)
    pointer = read_json(previous / "latest.json")
    base = read_json(previous / "manifest.json")["base_commit"]
    previous_sha = pointer["manifest_sha256"]
    require(head is not None or previous_sha == SEED_MANIFEST, "T25 seed identity changed")
    verify_public(previous, base, file_record(previous / "laws_data.json")["sha256"], previous_sha, published=True)
    with durable_daily(repo, code, initialize=phase == "preflight", target=T25_LEDGER_REF,
                      clock=clock, transport=transport) as (daily, state):
        inherited_commit = state.commit if phase != "preflight" else None
        prior_receipts = state.receipts
        require(not prior_receipts or inherited_commit is not None, "T25 receipt chain missing predecessor")
        inherited_checks = daily.db.execute("SELECT count(*) FROM work WHERE state='DONE'").fetchone()[0]
        backlog = daily.db.execute("SELECT count(*) FROM work WHERE state!='DONE'").fetchone()[0]
        gate(phase, state.phase, SLOT_LIMIT - daily.used(), backlog)
        require(daily.day == approved_day and daily.used() <= CEILINGS[phase], "T25 day or phase budget mismatch")
        state.phase = phase
        state.save(daily)
        daily.ceiling = CEILINGS[phase]
        batch, future, candidate = (workspace / part for part in ("batch", "future.json", "candidate"))
        collect_batch(batch, future)
        report = prepare_live(batch, previous, candidate, code, prior_commit, base, previous_sha,
                              hwp_tools=hwp_tools, future_input=future, release_directory=releases, daily=daily)
        verified = verify_public(candidate, base, report["batch_sha256"], report["manifest_sha256"])
        verify_no_secret(candidate, secret)
        notebooks = len(list((candidate / "laws_consolidated").glob("*.txt")))
        require(verified["coverage"]["laws"] == 178 and notebooks == 11, "Unexpected T25 batch coverage")
        budget = daily.report()
        require(budget["requests"] == state.inherited_charge + budget["run_requests"]
                and budget["requests"] <= daily.ceiling <= SLOT_LIMIT, "T25 ledger accounting mismatch")
        require(clock().astimezone(KST).date().isoformat() == approved_day, "T25 day changed before publication")
    # Only initialize the isolated data ref after the live candidate has passed validation.
    if head is None:
        require(remote_commit(repo, T25_DATA_REF) is None, "T25 data ref was initialized by another runner")
        git(repo, "push", "--no-follow-tags", "origin", f"{SEED}:{T25_DATA_REF}")
    sandbox = workspace / "publish"
    sandbox.mkdir()
    receipt = publish(repo, candidate, verified, prior_commit, sandbox, target=T25_DATA_REF)
    new_commit = receipt["commit"]
    latest = previous_pointer(repo, new_commit, T25_DATA_REF)
    readback = workspace / "readback"
    unpack(repo, new_commit, readback)
    manifest = verify_public(readback, base, file_record(readback / "laws_data.json")["sha256"],
                             latest["manifest_sha256"], published=True)
    require(manifest["coverage"]["laws"] == 178 and remote_commit(repo, T25_DATA_REF) == new_commit,
            "T25 latest public pointer failed verification")
    observed = read_json(readback / (CURRENT_STATUS if receipt["result"] == "VERIFIED_UNCHANGED" else "run-status.json"))
    require(observed["checked_batch_sha256"] == report["batch_sha256"], "T25 verification status did not publish")
    require(previous_pointer(repo, prior_commit, T25_DATA_REF) == pointer, "Previous normal snapshot was lost")
    result = {"phase": phase, "event": event, "run_id": run_id,
              "sources": manifest["coverage"]["laws"], "notebooklm": notebooks,
              "ledger_inherited": inherited_commit, "inherited_checks": inherited_checks, "budget": budget,
              "prior_data_commit": prior_commit, "data_commit": new_commit, "publication": receipt["result"],
              "latest": latest, "checked_batch_sha256": report["batch_sha256"], "prior_pointer_verified": True}
    # Persist the run receipts with the request ledger as independent verification evidence.
    with durable_daily(repo, code, target=T25_LEDGER_REF, clock=clock, transport=transport) as (daily, state):
        require(state.phase == phase and daily.used() == budget["requests"] and state.receipts == prior_receipts,
                "T25 ledger changed while publishing")
        state.phase += "-done"
        state.receipts.append(result)
    return result | {"ledger": state.commit, "trial_passed": trial_passed(state.receipts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", required=True)
    parser.add_argument("--day", required=True)
    parser.add_argument("--cron", default="")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--hwp-tools", required=True, type=Path)
    parser.add_argument("--releases", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    clock = lambda: datetime.now(KST)
    require(os.environ.get("GITHUB_REPOSITORY") == "kcgbck/bckprojectindex"
            and os.environ.get("GITHUB_REF") == "refs/heads/main"
            and os.environ.get("GITHUB_RUN_ATTEMPT") == "1"
            and os.environ.get("GITHUB_WORKFLOW_REF", "").startswith(
                "kcgbck/bckprojectindex/.github/workflows/law-t25-schedule.yml@refs/heads/main"),
            "T25 approved trial caller required")
    phase = phase_for(os.environ["GITHUB_EVENT_NAME"], args.cron, clock(), args.day)
    secret = os.environ.get("LAW_API_KEY")
    require(secret, "LAW_API_KEY is not configured")
    result = run_trial(ROOT, args.code, phase, args.workspace, args.hwp_tools, args.releases, secret,
                       clock=clock, approved_day=args.day, event=os.environ["GITHUB_EVENT_NAME"],
                       run_id=os.environ["GITHUB_RUN_ID"])
    with args.report.open("xb") as output:
        output.write(encoded(result))
    print(encoded(result).decode("utf8"))


if __name__ == "__main__":
    main()
