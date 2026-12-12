"""C05 evidence and run counters for run-status.json and status-only updates."""
import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path

from collect_law_attachments import official_sequence
from law_attachment_priority import ROOT, annex_key, classify
from law_attachment_rotation import KST
from law_publication import verify_public
from law_publication_state import CANDIDATE_STATUS, CURRENT_STATUS, previous_observations
from law_release_package import SHA256, encoded, file_record, read_json, require
from law_revision_refresh import previous_checks


PERIODS = {"weekly": 7, "monthly": 30, "on_change": None}
FLAGS = ("unknown", "no_hash", "deadline_unknown", "due", "overdue", "failed", "deferred",
         "rotation_waiting", "budget_deferred", "fresh_success", "cached")
METRICS = ("requests", "received_bytes", "elapsed_ms")


def instant(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.tzinfo is not None, "Evidence timestamp must have a timezone")
    return stamp.astimezone(KST)


def latest_state(root):
    latest = root / CURRENT_STATUS
    path = latest if latest.is_file() else root / CANDIDATE_STATUS
    return read_json(path) if path.is_file() else {}


def future_dates(future, previous):
    query = future.get("query") or {}
    completed = future["coverage"] == "NATIONAL_LAW_ONLY"
    current = query.get("checked_at") if completed else None
    if current:
        current = instant(current).isoformat()
    prior = previous.get("checks", {}).get("future", {})
    return {"coverage": future["coverage"], "checked_at": current,
            "last_success_at": current or prior.get("last_success_at"),
            "last_success_query": query if current else prior.get("last_success_query"),
            "supported": ["law"], "unsupported": ["admrul", "ordin"], "query": query or None}


def scoped_future(future, source):
    if not source or source.split(":", 1)[0] in future["supported"]:
        return future
    return future | {"coverage": "UNSUPPORTED", "checked_at": None, "last_success_at": None,
                     "last_success_query": None, "query": None}


def table_dates(catalog, previous):
    # A status-only update can contain newer evidence than the immutable catalog.
    prior = {(annex_key(item), item["source_version"]): item
             for item in previous.get("checks", {}).get("tables", [])}
    results = []
    for item in catalog:
        evidence = item.get("verification_evidence") or {}
        old = prior.get((annex_key(item), item["source_version"]), {})
        observed = evidence.get("observed_at")
        if observed:
            observed = instant(observed).isoformat()
        if old.get("checked_at") and (not observed or instant(old["checked_at"]) > instant(observed)):
            observed = old["checked_at"]
        passed = item["status"] == "PASS" and SHA256.fullmatch(evidence.get("evidence_key") or "")
        row = {key: item[key] for key in ("source_key", "source_version", "kind", "annex_key", "status")}
        row.update(checked_at=observed, last_pass_at=observed if passed else old.get("last_pass_at"))
        results.append(row)
    return results


def summarize(files, measured=True):
    result = {}
    for name, days in PERIODS.items():
        rows = [r for r in files.values() if r["group"] == name]
        fields = {"days": days, "total": len(rows)}
        for key in FLAGS:
            fields[key] = sum(key in r["flags"] for r in rows)
        if not measured:
            fields["fresh_success"] = fields["cached"] = None
        for key in METRICS:
            values = [r["metrics"][key] for r in rows]
            fields[key] = None if not measured or None in values else sum(values)
        result[name] = fields
    return result


def deadlines(row, now):
    flags = [flag for flag in row["flags"] if flag not in ("due", "overdue")]
    if row["due_at"]:
        due = instant(row["due_at"])
        if now >= due:
            flags.append("due")
        # A cold cohort is scheduled for a whole KST day. Subsequent deadlines are exact.
        if (now > due if row["hash_verified_at"] else now.date() > due.date()):
            flags.append("overdue")
    row["flags"] = flags


def build_checks(state, index, catalog, now, *, previous=None, metrics=None, first_due=None,
                 restored=(), priority_keys=None, prior_waiting=()):
    previous = previous or {}
    now = instant(now.isoformat())
    if priority_keys is None:
        samples = read_json(ROOT / "verification/law-v22-material-audit.json")["priority"]
        priority_keys = {annex_key(item) for item in samples}
    groups, _ = classify(index, catalog, priority_keys)
    known = previous_checks(index, catalog)
    files = {}
    for group, ids in groups.items():
        days = PERIODS[group]
        for seq in ids:
            record = index[seq].get("verification", {})
            status = record.get("status", "REFERENCE_ONLY")
            last = record.get("last_verified_at")
            bound = record.get("last_verified_sha256")
            digest = bound or known.get(seq, {}).get("sha256")
            require(not digest or SHA256.fullmatch(digest), f"Invalid hash for {seq}")
            require(not last or bound, f"Missing hash for dated evidence {seq}")
            if status == "COLLECTED" and last:
                require(bound == record.get("sha256"), f"Conflicting hash for {seq}")
            if last:
                last = instant(last)
            due = None
            if days:
                due = last + timedelta(days=days) if last else (first_due or {}).get(seq)
            sample = (metrics or {}).get(seq, {})
            cached = seq in restored or sample.get("cached", False)
            counters = {key: sample.get(key, 0 if metrics is not None else None) for key in METRICS}
            flags = []
            if not last:
                flags.append("unknown")
            if not digest:
                flags.append("no_hash")
            if days and not due:
                flags.append("deadline_unknown")
            if seq in prior_waiting or sample.get("rotation_waiting"):
                flags.extend(("rotation_waiting", "deferred"))
            elif status == "BUDGET_DEFERRED":
                flags.extend(("budget_deferred", "deferred"))
            if status not in ("COLLECTED", "REFERENCE_ONLY", "PDF_ALTERNATIVE", "BUDGET_DEFERRED"):
                flags.append("failed")
            if cached:
                flags.append("cached")
            elif (status == "COLLECTED" and last and sample.get("received_bytes", 0) > 0
                  and sample.get("requests") != 0 and digest == record.get("sha256")):
                flags.append("fresh_success")
            row = {"group": group, "status": status, "flags": flags, "metrics": counters,
                   "hash_verified_at": last.isoformat() if last else None, "sha256": digest,
                   "due_at": due.isoformat() if due else None, "failure_detail": record.get("failure_detail"),
                   "observed_at": record.get("observed_at")}
            deadlines(row, now)
            files[seq] = row
    require(len(files) == len(index) == sum(map(len, groups.values())), "Incomplete C05 group accounting")
    recorded = state.get("periodic_deferred")
    unassigned = max(0, (recorded or 0) - sum("deferred" in r["flags"] for r in files.values()))
    return {"as_of": now.isoformat(), "body_checked_at": instant(state["checked_at"]).isoformat(),
            "periodic_checked": state.get("periodic_checked"), "periodic_deferred": recorded,
            "unassigned_deferred": unassigned, "reconstructed_waiting": len(prior_waiting),
            "future": future_dates(state["future"], previous), "groups": summarize(files, metrics is not None),
            "run_measured": metrics is not None, "attachments": files, "tables": table_dates(catalog, previous)}


def rotation_backlog(snapshot, state, index):
    """Reconstruct an older all-success rotation only when its manifest and counters reconcile."""
    path = snapshot / "revision-impact.json"
    if not state.get("periodic_deferred") or not path.is_file() or (snapshot / CURRENT_STATUS).exists():
        return set()
    audit = read_json(path).get("verification", {})
    attempted = state.get("periodic_checked")
    if (not attempted or audit.get("results") != {"COLLECTED": attempted} or audit.get("retried")
            or audit.get("periodic_deferred") != state["periodic_deferred"]):
        return set()
    waiting = set()
    collected = set()
    for seq, item in index.items():
        record = item.get("verification", {})
        if record.get("observation_batch_sha256") == state["checked_batch_sha256"]:
            collected.add(seq)
        elif not record.get("next_check_at") or instant(record["next_check_at"]) <= instant(state["checked_at"]):
            waiting.add(seq)
    if len(collected) == attempted and len(waiting) == state["periodic_deferred"]:
        return waiting
    return set()


def query(snapshot, manifest_sha, *, law_id=None, group=None, flag=None, attachment_id=None, as_of=None):
    manifest = verify_public(snapshot, read_json(snapshot / "manifest.json")["base_commit"],
                             file_record(snapshot / "laws_data.json")["sha256"], manifest_sha, published=True)
    state = latest_state(snapshot) or {"checked_at": manifest["captured_at"], "future": {"coverage": "NOT_RUN"}}
    index = previous_observations(snapshot, manifest, read_json(snapshot / "attachments.json")["attachments"])
    catalog = read_json(snapshot / "catalog.json")["items"]
    checks = state.get("checks") or build_checks(state, index, catalog, instant(state["checked_at"]),
                                               prior_waiting=rotation_backlog(snapshot, state, index))
    files = checks["attachments"]
    require(files.keys() == index.keys() and summarize(files, checks["run_measured"]) == checks["groups"],
            "C05 coverage mismatch")
    if as_of:
        now = instant(as_of)
        require(now >= instant(checks["as_of"]), "Cannot reconstruct historical evidence")
        for row in files.values():
            deadlines(row, now)
        checks["as_of"] = now.isoformat()
    laws = {str(row["id"]): row["source_key"] for row in read_json(snapshot / "laws_data.json")["data"]}
    require(law_id is None or law_id in laws, "Unknown law ID")
    require(attachment_id is None or attachment_id in files, "Unknown attachment ID")
    source = laws.get(law_id)
    filtered = {seq: row for seq, row in files.items()
                if (not group or row["group"] == group) and (not flag or flag in row["flags"])
                and (not attachment_id or seq == attachment_id)
                and (not source or any(o["source_key"] == source for o in index[seq]["owners"]))}
    tables = [item for item in checks["tables"] if not source or item["source_key"] == source]
    if group or flag or attachment_id:
        linked = {annex_key(t) for t in catalog
                  if any(official_sequence(r["url"]) in filtered for r in t["sources"])}
        tables = [item for item in tables if annex_key(item) in linked]
    selected = {law_id: source} if source else laws
    eligible = [key for key, value in selected.items() if value.startswith("law:")]
    return checks | {"groups": summarize(filtered, checks["run_measured"]), "attachments": filtered,
                     "future": scoped_future(checks["future"], source),
                     "tables": tables, "laws": selected, "snapshot_id": manifest["snapshot_id"],
                     "future_supported_laws": len(eligible), "future_unsupported_laws": len(selected)-len(eligible)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--manifest-sha256", dest="manifest_sha", required=True)
    parser.add_argument("--law-id")
    parser.add_argument("--attachment-id")
    parser.add_argument("--group", choices=PERIODS)
    parser.add_argument("--flag", choices=FLAGS)
    parser.add_argument("--as-of", help="Recompute deadlines at an ISO timestamp with timezone")
    parser.add_argument("--report", type=Path)
    args = vars(parser.parse_args())
    target = args.pop("report")
    result = query(**args)
    if target:
        with target.open("xb") as output:
            output.write(encoded(result))
    if not args["law_id"] and not args["attachment_id"]:
        result = {k: v for k, v in result.items() if k not in ("attachments", "tables", "laws")}
    print(json.dumps(result, ensure_ascii=False, indent=2))
