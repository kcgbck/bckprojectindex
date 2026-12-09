"""Exercise the release pointer with two fully validated package layouts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import law_release_package as p


def fingerprints(folder):
    return {f.name: p.file_record(f) for f in folder.iterdir()}


def wait_checkpoint(process, signal):
    deadline = time.monotonic() + 150
    while not signal.exists() and time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"Publisher stopped before checkpoint: {process.returncode}")
        time.sleep(.1)
    assert signal.is_file(), "Publisher did not reach checkpoint"


def run_child(args):
    def checkpoint(phase, path):
        if phase == "after-validation":
            args.signal.write_text(path.name, encoding="ascii")
            while True:
                time.sleep(.5)
    p.publish(args.candidate, args.store, args.expected, checkpoint=checkpoint)


def verify_failures(prior, candidate, store, evidence):
    assert not store.exists()
    old = p.publish(prior, store, "empty")
    old_id = old["snapshot_id"]
    checked_candidate = p.verify(candidate)
    new_id = checked_candidate["snapshot_id"]
    assert old_id != new_id and old["batch_sha256"] == checked_candidate["batch_sha256"]
    print("Baseline snapshot installed", flush=True)
    pointer = store / "latest.json"
    original_pointer = p.file_record(pointer)
    original_data = store / "snapshots" / old_id
    original_assets = fingerprints(original_data)
    cases = {}

    def preserved(case, message):
        assert p.file_record(pointer) == original_pointer, f"{case}: latest.json changed"
        assert p.latest(store)["snapshot_id"] == old_id, f"{case}: active snapshot changed"
        assert fingerprints(original_data) == original_assets, f"{case}: previous ZIP or manifest changed"
        cases[case] = {"gate": "PASS", "result": message, "previous_snapshot_id": old_id,
                       "latest_sha256": original_pointer["sha256"], "previous_files_checked": len(original_assets)}
        print(f"{case}: old pointer and {len(original_assets)} files unchanged", flush=True)

    try:
        p.publish(candidate, store, old_id, expected_batch="0" * 64)
        raise AssertionError("Wrong source batch accepted")
    except ValueError as problem:
        assert "배치 해시" in str(problem)
        preserved("wrong_batch", "BATCH_SHA256_REJECTED")

    def cut_transfer(source, target):
        if source.name == "laws-current.zip":
            with source.open("rb") as origin, target.open("xb") as dest:
                dest.write(origin.read(32768))
            raise OSError("simulated upload interrupted after some bytes")
        p.copy_asset(source, target)

    try:
        p.publish(candidate, store, old_id, transfer=cut_transfer)
        raise AssertionError("Incomplete transfer accepted")
    except OSError as problem:
        assert "simulated upload interrupted" in str(problem)
        preserved("interrupted_upload", "PARTIAL_DESTINATION_WRITE_REJECTED")

    def corrupt(phase, directory):
        if phase == "after-transfer":
            with (directory / "laws-tables.zip").open("r+b") as f:
                f.seek(10)
                original = f.read(1)
                f.seek(10)
                f.write(bytes((original[0] ^ 1,)))

    try:
        p.publish(candidate, store, old_id, checkpoint=corrupt)
        raise AssertionError("Changed byte accepted")
    except ValueError as problem:
        assert "패키지 SHA-256" in str(problem)
        preserved("corrupt_received_archive", "RECEIVED_ZIP_SHA256_REJECTED")

    signal = store.parent / (store.name + "-worker-checkpoint.txt")
    assert not signal.exists()
    proc_args = [sys.executable, "-B", __file__, "--candidate", str(candidate), "--store", str(store),
                 "--expected", old_id, "--signal", str(signal)]
    worker = subprocess.Popen(proc_args)
    try:
        wait_checkpoint(worker, signal)
        staged = store / "snapshots" / signal.read_text(encoding="ascii")
        assert staged.is_dir() and not (store / "snapshots" / new_id).exists()
        worker.kill()
        worker.wait(timeout=15)
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=15)
    assert worker.returncode != 0 and staged.is_dir()
    preserved("process_killed_after_validation", "PROCESS_TERMINATED_BEFORE_POINTER")

    actual_replace = os.replace
    def deny_pointer_write(src, dst):
        if Path(dst) == pointer:
            raise PermissionError(13, "simulated pointer write permission denied", str(dst))
        return actual_replace(src, dst)

    try:
        with patch.object(p.os, "replace", side_effect=deny_pointer_write):
            p.publish(candidate, store, old_id)
        raise AssertionError("Denied pointer write was reported successful")
    except PermissionError as problem:
        assert problem.errno == 13 and (store / "snapshots" / new_id).is_dir()
        preserved("permission_denied_during_pointer_switch", "POINTER_WRITE_DENIED")

    # Reuse the verified candidate prepared by the failed publication and race two attempts.
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: p.publish(candidate, store, old_id), range(2)))
    assert sorted(r["result"] for r in results) == ["ALREADY_CURRENT", "PUBLISHED_FOR_VALIDATION"]
    latest = p.latest(store)
    assert latest["snapshot_id"] == new_id and latest["previous_snapshot_id"] == old_id
    assert p.verify(store / "snapshots" / new_id) == checked_candidate
    assert fingerprints(original_data) == original_assets
    try:
        p.publish(prior, store, old_id)
        raise AssertionError("Stale expected pointer overwrote recovery")
    except ValueError as problem:
        assert "다른 실행에서" in str(problem)
        assert p.latest(store) == latest
    report = {
        "failure_cases": cases, "failure_cases_passed": len(cases),
        "previous_pointer": original_pointer, "previous_snapshot_id": old_id, "promoted_snapshot_id": new_id,
        "recovery": {"concurrent_results": sorted(r["result"] for r in results), "stale_writer_rejected": True,
                     "previous_files_unchanged_after_recovery": len(original_assets), "latest": latest},
        "verification": {k: v for k, v in checked_candidate.items() if k != "notebooklm"},
        "notebooklm": {k: v for k, v in checked_candidate["notebooklm"].items() if k != "files"} | {
            "files": {n: {"bytes": s["bytes"], "sha256": s["sha256"], "law_count": len(s["laws"]),
                          "whitespace_words": s["whitespace_words"]}
                      for n, s in checked_candidate["notebooklm"]["files"].items()}},
    }
    with evidence.open("xb") as f:
        f.write(p.encoded(report))
    print("Recovery, concurrent retry, stale writer rejection: PASS", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ("prior", "candidate", "store", "evidence", "signal"):
        ap.add_argument("--" + name, type=Path)
    ap.add_argument("--expected")
    a = ap.parse_args()
    if a.signal:
        run_child(a)
    else:
        verify_failures(a.prior, a.candidate, a.store, a.evidence)


if __name__ == "__main__":
    main()
