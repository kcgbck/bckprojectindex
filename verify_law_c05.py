"""C05 read-only Actions proof against a pinned snapshot and runner-local fault fixtures."""
from datetime import timedelta
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from law_attachment_priority import build_report
from law_check_status import build_checks, instant, query
from law_publication import VALIDATION_REF, git
from law_release_package import encoded, read_json, require
from law_revision_refresh import stamp_observation
from verify_law_c04 import MANIFEST, OFFICE, PDF, PIN, verify as replay


EXPECTED = {"weekly": (349, 337, 135, 12), "monthly": (793, 718, 447, 75),
            "on_change": (9471, 9078, 4402, 0)}


def check_baseline(snapshot):
    plan = build_report(snapshot, MANIFEST)
    original = query(snapshot, MANIFEST)
    files = original["attachments"]
    require(len(original["laws"]) == 178 and len(files) == 10613 and len(original["tables"]) == 2777
            and original["future_supported_laws"] == 143 and original["future_unsupported_laws"] == 35
            and not original["future"]["checked_at"] and not any(t["checked_at"] for t in original["tables"])
            and instant(original["body_checked_at"]) == instant(plan["summary"]["as_of"]),
            "Missing coverage or invented historical timestamp")
    require(original["reconstructed_waiting"] == 10133 and original["unassigned_deferred"] == 0,
            "Unreconciled rotation backlog")
    later = "2027-01-13T04:10:33+09:00"
    expired = query(snapshot, MANIFEST, as_of=later, flag="overdue")["attachments"]
    seen = set()
    overdue = {}
    for name, (total, unknown, missing, late) in EXPECTED.items():
        group = original["groups"][name]
        require([group[k] for k in ("total", "unknown", "no_hash", "rotation_waiting", "deferred",
                                    "budget_deferred", "overdue", "failed")] ==
                [total, unknown, missing, unknown, unknown, 0, 0, 0], f"Incorrect group totals: {name}")
        rows = plan["assignments"][name]
        for row in rows:
            seq = row["attachment_id"]
            item = files[seq]
            require(seq not in seen and item["group"] == name, f"Assignment mismatch: {seq}")
            seen.add(seq)
            for key, field in (("last_verified_at", "hash_verified_at"), ("proposed_due_at", "due_at")):
                expected, actual = row[key], item[field]
                require((not expected and not actual) or (expected and actual and instant(expected) == instant(actual)),
                        f"Incorrect {field}: {seq}")
            require(("unknown" in item["flags"]) == (not row["last_verified_at"])
                    and (seq in expired) == bool(row["proposed_due_at"] and instant(row["proposed_due_at"]) < instant(later)),
                    f"Incorrect evidence flags: {seq}")
        waiting = query(snapshot, MANIFEST, group=name, flag="rotation_waiting")["attachments"]
        require(set(waiting) == {row["attachment_id"] for row in rows if not row["last_verified_at"]},
                f"Waiting IDs mismatch: {name}")
        overdue[name] = sum(item["group"] == name for item in expired.values())
        require(overdue[name] == late, f"Incorrect simulated deadlines: {name}")
    require(seen == files.keys(), "Unassigned file")
    return {"matched": len(seen), "body_checked_at": original["body_checked_at"], "tables": len(original["tables"]),
            "future": original["future"], "supported": 143, "unsupported": 35, "groups": original["groups"],
            "simulated_as_of": later, "simulated_overdue": overdue}


def check_replay(folder):
    target = folder / "candidate"
    pointer = git(folder / "temporary.git", "show", VALIDATION_REF + ":latest.json")
    (target / "latest.json").write_bytes(pointer)
    manifest = read_json(target / "latest.json")["manifest_sha256"]
    report = query(target, manifest)
    weekly = report["groups"]["weekly"]
    require(weekly["requests"] == 2 and weekly["fresh_success"] == weekly["failed"] == 1
            and not report["future"]["checked_at"]
            and set(query(target, manifest, flag="failed")["attachments"]) == {OFFICE}
            and "fresh_success" in report["attachments"][PDF]["flags"], "Replay counters mismatch")
    table, = [row for row in report["tables"] if row["checked_at"]]
    require(table["status"] == "REVIEW" and not table["last_pass_at"], "Unverified table promoted")

    # A separate synthetic status-only observation in the disposable candidate directory.
    state = read_json(target / "run-status.json")
    index = read_json(target / "attachments.json")["attachments"]
    catalog = read_json(target / "catalog.json")["items"]
    body = instant(state["checked_at"]) + timedelta(hours=1)
    future = body + timedelta(minutes=1)
    now = future + timedelta(minutes=1)
    state.update(checked_at=body.isoformat(), periodic_deferred=3, periodic_checked=3,
                 future={"coverage": "NATIONAL_LAW_ONLY", "query": {"checked_at": future.isoformat(),
                                                                     "official_results_read": 0}})
    failures, deferred = {}, {}
    for name in EXPECTED:
        dated = sorted(seq for seq, item in report["attachments"].items()
                       if item["group"] == name and item["hash_verified_at"] and seq != PDF)
        failures[name], deferred[name] = dated[:2]
        for seq, status in ((failures[name], "DOWNLOAD_FAILED"), (deferred[name], "BUDGET_DEFERRED")):
            row = index[seq]
            row["verification"] = stamp_observation(row, {"status": status}, state["checked_batch_sha256"],
                                                     now.isoformat(), row["verification"])
            state["observations"][seq] = row["verification"]
    state["checks"] = build_checks(state, index, catalog, now)
    (target / "status.json").write_bytes(encoded(state))
    current = query(target, manifest)
    failed = query(target, manifest, flag="failed")["attachments"]
    held = query(target, manifest, flag="budget_deferred")["attachments"]
    require(set(failed) == {OFFICE, *failures.values()} and set(held) == set(deferred.values())
            and held == query(target, manifest, flag="deferred")["attachments"], "Filtered ID mismatch")
    for name in EXPECTED:
        group = current["groups"][name]
        require(group["failed"] == (2 if name == "weekly" else 1) and group["deferred"] == 1
                and group["rotation_waiting"] == 0, f"Failure/defer mismatch: {name}")
        for seq in (failures[name], deferred[name]):
            for key in ("hash_verified_at", "sha256"):
                require(current["attachments"][seq][key] == report["attachments"][seq][key],
                        f"Previous proof lost: {seq}")
    dates = {"body": current["body_checked_at"], "future": current["future"]["checked_at"],
             "attachment": failed[failures["weekly"]]["hash_verified_at"],
             "table": next(t["checked_at"] for t in current["tables"] if t["checked_at"])}
    require(len(set(dates.values())) == 4 and all(dates.values()) and dates["body"] == body.isoformat()
            and dates["future"] == future.isoformat() and dates["table"] == table["checked_at"], "Date collision")
    for domain in ("admrul", "ordin", "law"):
        key = next(k for k, s in current["laws"].items() if s.startswith(domain + ":"))
        scoped = query(target, manifest, law_id=key)["future"]
        require(scoped["checked_at"] == (dates["future"] if domain == "law" else None), "Future scope leak")
    return {"dates": dates, "replacement": weekly, "groups": current["groups"],
            "failed_ids": sorted(failed), "deferred_ids": sorted(held), "prior_hashes_preserved": 6}


if __name__ == "__main__":
    snapshot = Path(sys.argv[1]).resolve()
    baseline = check_baseline(snapshot)
    with TemporaryDirectory() as temp:
        folder = Path(temp).resolve()
        proof = replay(snapshot, folder, sys.argv[2])
        simulated = check_replay(folder)
    result = {"commit": sys.argv[2], "snapshot_commit": PIN, "manifest_sha256": MANIFEST, "mock_http": True,
              "laws": proof["laws"], "notebooks": proof["notebooks"], "baseline": baseline,
              "simulated": simulated, "publication": proof["publication"]}
    Path(sys.argv[3]).write_bytes(encoded(result))
    print(encoded(result).decode("utf8"))
