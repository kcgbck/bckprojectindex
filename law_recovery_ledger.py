"""Persistent ownership of one nightly recovery batch on an isolated Git ref."""
from datetime import date, timedelta
import json
from pathlib import Path
import re
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from time import sleep

from law_attachment_daily import KST
from law_publication import git, remote_commit, snapshot_tree
from law_release_package import COMMIT, SHA256, digest, encoded, require


REF = "refs/heads/codex/law-v22-recovery-batches"
SOURCES = {"schedule", "manual", "external"}
RETRY_DELAY = (10, 20)
OWNER = re.compile(r"[1-9][0-9]*:[1-9][0-9]*")


def batch_day(now):
    require(now.tzinfo is not None, "Nightly clock must have a time zone")
    local = now.astimezone(KST)
    return (local.date() - timedelta(days=local.hour < 23)).isoformat()


class BatchLedger:
    """Use a normal, non-forced Git push as the atomic state transition."""

    def __init__(self, repo, code, clock, target=REF):
        require(COMMIT.fullmatch(code), "Expected approved collection SHA")
        require(target == REF or re.fullmatch(r"refs/heads/codex/law-recovery-p04-[0-9]{12}-state", target),
                "Unapproved batch state ref")
        self.repo, self.code, self.clock, self.target = repo, code, clock, target

    def read(self, commit):
        if commit is None:
            return {"schema": 1, "code": self.code, "batch": None}
        git(self.repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", commit)
        raw = git(self.repo, "show", f"{commit}:batch.json")
        state = json.loads(raw)
        require(git(self.repo, "ls-tree", "--name-only", commit).splitlines() == [b"batch.json", b"sha256"]
                and git(self.repo, "show", f"{commit}:sha256").decode().strip() == digest(raw)
                and state["schema"] == 1 and state["code"] == self.code,
                "Batch state hash, schema or approved SHA mismatch")
        return state

    def _observe_push(self, parent):
        observed = remote_commit(self.repo, self.target)
        # A remote read can still see the old ref immediately after a successful push.
        for delay in (0.25, 0.5, 1, 2, 4):
            if observed != parent:
                break
            sleep(delay)
            observed = remote_commit(self.repo, self.target)
        return observed

    def update(self, transform):
        for _ in range(4):
            parent = remote_commit(self.repo, self.target)
            state = self.read(parent)
            replacement = transform(state["batch"])
            if replacement is None:
                return None
            raw = encoded(state | {"batch": replacement})
            with TemporaryDirectory(prefix="law-batch-state-") as folder:
                scratch = Path(folder)
                state_file, checksum = scratch / "batch.json", scratch / "sha256"
                state_file.write_bytes(raw)
                checksum.write_text(digest(raw) + "\n", encoding="ascii")
                tree = snapshot_tree(self.repo, {"batch.json": state_file, "sha256": checksum}, scratch)
                ancestry = ("-p", parent) if parent else ()
                commit = git(self.repo, "-c", "user.name=law-v2[bot]", "-c",
                             "user.email=law-v2@users.noreply.github.com", "commit-tree", tree, *ancestry,
                             "-m", f"Nightly batch {replacement['day']} {replacement['status']}").decode().strip()
                if remote_commit(self.repo, self.target) != parent:
                    continue
                try:
                    git(self.repo, "push", "--no-follow-tags", "origin", f"{commit}:{self.target}")
                except CalledProcessError:
                    # A lost push response and a competing writer are distinct outcomes.
                    observed = self._observe_push(parent)
                    if observed == commit:
                        return replacement
                    if observed != parent:
                        continue
                    raise
                require(self._observe_push(parent) == commit, "Batch write cannot be confirmed")
                return replacement
        raise ValueError("Batch ledger state kept changing")

    def reserve(self, source, dispatcher, dispatch_day, *, expected_attempt=None):
        """Reserve one attempt before contacting GitHub; the ID travels with the dispatch."""
        require(source in SOURCES and OWNER.fullmatch(dispatcher), "Invalid dispatcher")
        now = self.clock().astimezone(KST)
        latest = batch_day(now)
        require(date.fromisoformat(dispatch_day).isoformat() == dispatch_day and dispatch_day <= latest,
                "Invalid batch date")

        def reserve(current):
            if current and dispatch_day < current["day"]:
                return None
            if current and current["status"] in {"reserved", "collecting", "publishing"}:
                return None
            if current and current["day"] == dispatch_day:
                if current["status"] != "retryable" or now.isoformat() < current["retry_after"]:
                    return None
                attempt = current["attempt"] + 1
            else:
                # Do not create a historical batch when no reservation survives.
                if dispatch_day != latest:
                    return None
                attempt = 1
            if expected_attempt is not None and attempt != expected_attempt:
                return None
            return {"day": dispatch_day, "attempt": attempt, "source": source, "dispatcher": dispatcher,
                    "status": "reserved", "run": None, "reserved_at": now.isoformat()}

        return self.update(reserve)

    def claim(self, reservation, run, approved_code):
        require(approved_code == self.code and OWNER.fullmatch(run), "Unapproved collection run")

        def claim(current):
            if current is None or current != reservation or current["status"] != "reserved":
                return None
            return current | {"run": run, "status": "collecting", "started_at": self.clock().isoformat()}

        return self.update(claim)

    def prepare_publish(self, owner, previous, batch_hash, manifest_hash):
        require(COMMIT.fullmatch(previous) and SHA256.fullmatch(batch_hash) and SHA256.fullmatch(manifest_hash),
                "Invalid candidate publication evidence")
        intent = {"previous": previous, "checked_batch": batch_hash, "candidate_manifest": manifest_hash}
        return self.owned_update(owner, "collecting", {"status": "publishing", "intent": intent})

    def complete(self, owner, verify_publication):
        """Allow an observer to finish an interrupted receipt using verified remote evidence."""
        require(owner.get("status") == "publishing", "Missing publication intent")
        receipt = verify_publication(owner["intent"])
        require(COMMIT.fullmatch(receipt.get("commit", "")) and SHA256.fullmatch(receipt.get("manifest_sha256", ""))
                and receipt.get("checked_batch_sha256") == owner["intent"]["checked_batch"]
                and receipt.get("result") in {"PUBLISHED", "VERIFIED_UNCHANGED", "ALREADY_CURRENT"},
                "Unverified batch publication receipt")
        if receipt["result"] == "PUBLISHED":
            require(receipt["commit"] != owner["intent"]["previous"]
                    and receipt["manifest_sha256"] == owner["intent"]["candidate_manifest"],
                    "Unexpected published candidate")
        if receipt["result"] == "ALREADY_CURRENT":
            require(receipt["commit"] == owner["intent"]["previous"], "Unexpected reused snapshot")
        return self.owned_update(owner, "publishing", {"status": "complete", "receipt": receipt})

    def fail(self, owner, evidence):
        """Consume a terminal attempt only after reconciling its GitHub and publication records."""
        status = owner["status"]
        require(status in {"reserved", "collecting", "publishing"}, "Batch is not active")
        require(evidence["terminal"] and evidence["publication"] == "absent"
                and evidence["run"] == owner["run"], "Execution or publication outcome is uncertain")
        # Once publication began, only an authoritative terminal failure with
        # the original remote head still visible may be classified as absent.
        if status == "publishing":
            require(evidence.get("data_head") == owner["intent"]["previous"], "Data head moved")
        if evidence["reason"] == "transient" and owner["attempt"] <= len(RETRY_DELAY):
            after = self.clock().astimezone(KST) + timedelta(minutes=RETRY_DELAY[owner["attempt"] - 1])
            result = {"status": "retryable", "retry_after": after.isoformat()}
        else:
            result = {"status": "blocked"}
        return self.owned_update(owner, status, result | {"failure": evidence["reason"]})

    def owned_update(self, owner, status, values):
        def change(current):
            require(current == owner and current["status"] == status, "Batch owner changed")
            return current | values
        return self.update(change)


def execute_reserved(ledger, reservation, run, approved_code, collect, publish, verify_publication):
    """Gate the isolated collection adapter and persist its intent before publication."""
    owner = ledger.claim(reservation, run, approved_code)
    if owner is None:
        return None
    candidate = collect(owner["day"])
    publishing = ledger.prepare_publish(owner, candidate["previous"],
                                        candidate["batch_hash"], candidate["manifest_hash"])
    require(ledger.read(remote_commit(ledger.repo, ledger.target))["batch"] == publishing,
            "Batch owner changed before publication")
    publish(candidate)
    return ledger.complete(publishing, verify_publication)
