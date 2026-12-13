"""Replay delayed and unavailable Git ref readback against a runner-local remote."""
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from law_publication import git, remote_commit
from law_recovery_ledger import BatchLedger
from law_recovery_p04_trial import run_trial
from law_release_package import COMMIT, digest, require


TRIAL = "202612130700"
STATE_REF = f"refs/heads/codex/law-recovery-p04-{TRIAL}-state"
DATA_REF = f"refs/heads/codex/law-recovery-p04-{TRIAL}-data"
CLOCK = datetime.fromisoformat("2026-12-13T07:22:58+00:00")


def replay(code, hide_commit):
    with TemporaryDirectory(prefix="p04-readback-") as directory:
        root = Path(directory)
        remote, checkout = root / "remote.git", root / "checkout"
        git(root, "init", "--quiet", "--bare", str(remote))
        git(root, "init", "--quiet", str(checkout))
        git(checkout, "remote", "add", "origin", str(remote))
        candidate = previous = None
        stale_reads = collections = 0

        def instrumented_git(repo, *arguments):
            nonlocal candidate, previous
            is_state_push = arguments[:3] == ("push", "--no-follow-tags", "origin")
            if is_state_push and arguments[-1].endswith(":" + STATE_REF):
                commit = arguments[-1].split(":", 1)[0]
                subject = git(repo, "show", "-s", "--format=%s", commit).decode().strip()
                if subject.endswith(" publishing"):
                    require(candidate is None, "Publication intent was pushed more than once")
                    previous = remote_commit(repo, STATE_REF)
                    candidate = commit
            return git(repo, *arguments)

        def observed_ref(repo, ref):
            nonlocal stale_reads
            current = remote_commit(repo, ref)
            if ref == STATE_REF and candidate is not None and current == candidate and (hide_commit or not stale_reads):
                stale_reads += 1
                return previous
            return current

        def counted_collection(_):
            nonlocal collections
            collections += 1

        def attempt(source, identifier, pause):
            return run_trial(checkout, code, TRIAL, source, identifier,
                             clock=lambda: CLOCK, pause=pause, hold_seconds=0)

        result = failure = None
        with patch("law_recovery_ledger.git", side_effect=instrumented_git), \
             patch("law_recovery_ledger.remote_commit", side_effect=observed_ref), \
             patch("law_recovery_ledger.sleep"):
            try:
                result = attempt("external", "1001:1", counted_collection)
            except ValueError as error:
                failure = str(error)

        require(candidate is not None and collections == 1, "The fault must occur after one mock collection")
        state_head = remote_commit(checkout, STATE_REF)
        batch = BatchLedger(checkout, code, lambda: CLOCK, target=STATE_REF).read(state_head)["batch"]
        data = remote_commit(checkout, DATA_REF)
        if hide_commit:
            require(failure == "Batch write cannot be confirmed" and result is None
                    and state_head == candidate and batch["status"] == "publishing"
                    and batch.get("receipt") is None and data is None and stale_reads == 6,
                    "Unconfirmed intent must leave publication untouched")
            return {"case": "readback-unconfirmed", "stale_reads": stale_reads, "mock_collections": collections,
                    "mock_publications": 0, "state": batch["status"]}

        require(failure is None and result["decision"] == "published" and stale_reads == 1
                and result["mock_collections"] == result["mock_publications"] == 1
                and batch["status"] == "complete" and batch["receipt"] == result["receipt"]
                and git(checkout, "rev-parse", f"{state_head}^").decode().strip() == candidate,
                "Delayed confirmation must complete the exact intent")
        require(data == batch["receipt"]["commit"]
                and git(checkout, "rev-list", "--count", data).strip() == b"1",
                "Exactly one isolated publication commit is required")
        body = git(checkout, "show", f"{data}:mock-laws.json")
        latest = git(checkout, "show", f"{data}:latest.json")
        require(digest(body) == batch["receipt"]["checked_batch_sha256"] == json.loads(latest)["sha256"]
                and digest(latest) == batch["receipt"]["manifest_sha256"], "Readback hashes differ")
        duplicate = attempt("schedule", "1002:1", counted_collection)
        require(duplicate["decision"] == "skip-duplicate" and duplicate["owner"] == "1001:1"
                and duplicate["mock_collections"] == duplicate["mock_publications"] == 0
                and collections == 1 and remote_commit(checkout, DATA_REF) == data
                and remote_commit(checkout, STATE_REF) == state_head, "A duplicate modified the result")
        return {"case": "readback-delayed", "stale_reads": stale_reads, "mock_collections": collections,
                "mock_publications": 1, "mock_publication_commits": 1, "duplicate_skipped": True,
                "sha256_verified": True}


def main():
    code = git(Path.cwd(), "rev-parse", "HEAD").decode().strip()
    require(COMMIT.fullmatch(code), "Missing fixed code SHA")
    proof = {"fixed_code": code, "scenarios": [replay(code, False), replay(code, True)]}
    print("P04_READBACK_RESULT " + json.dumps(proof, sort_keys=True))


if __name__ == "__main__":
    main()
