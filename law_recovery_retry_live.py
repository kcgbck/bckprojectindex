"""Run an approved pair of real collections on isolated recovery refs."""
import argparse
from datetime import datetime, timezone
from errno import EHOSTUNREACH, ENETUNREACH
import os
from pathlib import Path
import re
import socket
import ssl
from subprocess import CalledProcessError

from law_attachment_daily import KST, SLOT_LIMIT
from law_attachment_state import LIVE_RETRY_LEDGER_REF, LedgerState, durable_daily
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
BUDGET_DAY = "2026-12-16"
STATE_SUFFIX = "1493-state"
REQUEST = re.compile(r"retry-live-(\d{4}-\d{2}-\d{2})-([12])", re.ASCII)
LAW_HOST = "www.law.go.kr"
CONNECTION_CATEGORIES = {"TCP_CONNECT_TIMEOUT", "DNS_FAILURE"}


class StopBeforePublish(Exception):
    """The campaign's first validated candidate stopped at the publication boundary."""


class LawConnectionFailure(Exception):
    """The official server was unreachable before attachment checks began."""


def check_endpoint():
    try:
        with socket.create_connection((LAW_HOST, 443), timeout=12) as connection:
            with ssl.create_default_context().wrap_socket(connection, server_hostname=LAW_HOST):
                pass
    except socket.gaierror as exc:
        if exc.errno != socket.EAI_AGAIN:
            raise
        raise LawConnectionFailure("DNS_FAILURE") from exc
    except (TimeoutError, ConnectionError) as exc:
        raise LawConnectionFailure("CONNECTION_PREFLIGHT_FAILED") from exc
    except OSError as exc:
        if exc.errno not in {EHOSTUNREACH, ENETUNREACH}:
            raise
        raise LawConnectionFailure("CONNECTION_PREFLIGHT_FAILED") from exc


def collect_sources(batch, future):
    check_endpoint()
    try:
        collect(batch, future)
    except CalledProcessError as exc:
        diagnostics = batch / "laws_fetch_diagnostics.json"
        stage = Path(exc.cmd[1]).name
        if (exc.returncode != 1 or stage not in {"update_laws.js", "validate_batch_publication.cjs"}
                or not diagnostics.is_file()):
            raise
        proof = read_json(diagnostics)
        failures = proof.get("failureRecords", [])
        category = proof.get("summary", {}).get("category")
        if (proof.get("version") == 1 and proof.get("total") == 178 and category in CONNECTION_CATEGORIES
                and failures and proof.get("failCount") == len(failures)
                and all(row.get("category") in CONNECTION_CATEGORIES and row.get("status") is None
                        for row in failures)):
            if stage == "validate_batch_publication.cjs":
                # The validator rejects the recorded incomplete count before checking payload content.
                metadata = read_json(batch / "laws_data.json")["metadata"]
                if not (metadata["attemptedCount"] == 178 and metadata["failCount"] == len(failures)
                        and 0 < metadata["successCount"] == proof["successCount"] < 178):
                    raise
            raise LawConnectionFailure(category) from exc
        raise


def request_rows(daily):
    return daily.db.execute("SELECT slot,seq,category,started FROM requests WHERE day=? ORDER BY slot",
                            (daily.day,)).fetchall()


def completed_checks(daily):
    return daily.db.execute("SELECT seq,identity,verified,digest FROM work WHERE state='DONE' ORDER BY seq").fetchall()


def run(revision, day, attempt, owner, workspace, hwp, releases, secret, *, clock):
    repo = Path.cwd()
    state_ref = "refs/heads/codex/law-recovery-p04-" + day.replace("-", "") + STATE_SUFFIX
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

        connection_failure = None
        report = None
        with durable_daily(repo, revision, initialize=attempt == 1, target=LIVE_RETRY_LEDGER_REF,
                           clock=clock) as (daily, state):
            phases = {"ready"} if attempt == 1 else {"candidate-1", "connection-1"}
            require(daily.day == BUDGET_DAY and state.phase in phases,
                    "Wrong attachment ledger date or phase")
            inherited_commit = state.commit if attempt == 2 else None
            inherited = request_rows(daily)
            done = completed_checks(daily)
            if attempt == 2:
                prior, = state.receipts
                require(prior["day"] == day and prior["attempt"] == 1 and prior["budget"]["day_kst"] == daily.day
                        and prior["budget"]["requests"] == state.inherited_charge == len(inherited)
                        and prior["requests_sha256"] == digest(encoded(inherited))
                        and prior["verified_attachments"] == len(done)
                        and prior["checks_sha256"] == digest(encoded(done)), "Attachment checkpoint did not carry over")
                require((state.phase == "connection-1") == ("connection_failure" in prior),
                        "The inherited attachment checkpoint has the wrong outcome")
            daily.ceiling = 24 if attempt == 1 else SLOT_LIMIT
            batch, future = workspace / "batch", workspace / "future.json"
            try:
                collect_sources(batch, future)
            except LawConnectionFailure as exc:
                connection_failure = exc
            if connection_failure is None:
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
                    and len(rows) <= daily.ceiling <= SLOT_LIMIT
                    and daily.now().date().isoformat() == daily.day, "Live attachment accounting mismatch")
            completed_before = {row[0] for row in done}
            duplicates = completed_before.intersection(row[1] for row in rows[len(inherited):])
            require(not duplicates, "Retry requested previously verified attachments")
            result.update(budget=budget, inherited_requests=len(inherited), inherited_checks=len(done),
                          inherited_ledger=inherited_commit, verified_attachments=len(verified),
                          requests_sha256=digest(encoded(rows)), checks_sha256=digest(encoded(verified)),
                          repeat_verified_requests=len(duplicates))
            if connection_failure is not None:
                require(rows == inherited and verified == done and not state.grant and budget["run_requests"] == 0,
                        "Connection failure did not preserve the request ledger")
                result["connection_failure"] = str(connection_failure)
                state.phase = f"connection-{attempt}"
            else:
                require(budget["run_requests"] > 0, "No live attachment requests were observed")
                hashes = {name: file_record(archives / name)["sha256"] for name in report["live"]["hashes"]}
                require(hashes == report["live"]["hashes"], "Live ZIP or manifest hash mismatch")
                result.update(sources=178, notebooklm=11, zip_hashes=hashes,
                              zip_bytes=report["live"]["package_bytes"], batch_sha256=report["batch_sha256"])
                state.phase = f"candidate-{attempt}"
            state.receipts.append(dict(result))
        result["attachment_ledger"] = state.commit
        if connection_failure is not None:
            raise connection_failure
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
    except (StopBeforePublish, LawConnectionFailure) as exc:
        head = remote_commit(repo, LIVE_RETRY_DATA_REF)
        require(head == SEED and previous_pointer(repo, SEED, LIVE_RETRY_DATA_REF) == baseline_pointer,
                "Failed attempt did not preserve the previous pointer")
        require(batch_day(clock()) == day and clock().astimezone(KST).date().isoformat() == BUDGET_DAY,
                "The approved work or request day changed")
        connected = isinstance(exc, StopBeforePublish)
        saved = LedgerState(repo, revision, target=LIVE_RETRY_LEDGER_REF)
        require(saved.commit == result["attachment_ledger"]
                and saved.phase == f"{'candidate' if connected else 'connection'}-{attempt}"
                and saved.loaded["grant"] is None
                and saved.receipts[-1] == {k: v for k, v in result.items() if k != "attachment_ledger"},
                "The verified request checkpoint was not preserved")
        active = ledger.read(remote_commit(repo, state_ref))["batch"]
        require(active["status"] == ("publishing" if connected else "collecting")
                and active["attempt"] == attempt and active["run"] == owner, "Batch owner or phase changed")
        failure = ledger.fail(active, {"terminal": True, "publication": "absent", "data_head": head,
                                       "run": owner, "reason": "transient" if attempt == 1 else "retry_exhausted"})
        return result | {"state": failure["status"], "retry_after": failure.get("retry_after"),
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
