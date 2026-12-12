"""Offline C02 classification. No downloads, publication or rotation state changes."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from collect_law_attachments import official_sequence
from law_attachment_rotation import SLOT_LIMIT, capacity
from law_publication import verify_public
from law_publication_state import previous_observations
from law_release_package import SHA256, encoded, file_record, read_json, require
from law_revision_impact import reference_locations
from law_version_events import read_registry, read_snapshot

ROOT = Path(__file__).resolve().parent
TOPIC = re.compile("과태료|범칙금|벌칙|행정처분|금어기|금지체장|금지구역")
SAFETY = re.compile("안전장비|안전검사|승무기준|승무정원")
WEEKLY_REASONS = {"STRUCTURED_PASS", "PRIORITY_SAMPLE", "PREVIOUS_PASS"}


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def annex_key(row):
    return row["source_key"], row["kind"], row["annex_key"]


def check_owners(index, sources):
    expected = set()
    for law in sources:
        for seq, places in reference_locations(law["raw_data"]).items():
            for pointer, context, *_ in places:
                owner = dict(context)
                key = owner.get("별표키")
                expected.add((seq, law["source_key"], law["source_version"], pointer,
                              key, owner.get("별표구분") if key else None))
    actual = set()
    for seq, item in index.items():
        require(official_sequence(item["url"]) == seq and item["owners"], f"Invalid attachment: {seq}")
        recorded = set()
        for owner in item["owners"]:
            identity = (owner["source_key"], owner["source_version"], owner["pointer"], owner.get("occurrence"))
            require(identity not in recorded, f"Duplicate attachment owner: {seq}")
            recorded.add(identity)
            key = owner.get("annex_key")
            actual.add((seq, owner["source_key"], owner["source_version"], owner["pointer"],
                        key, owner.get("kind") if key else None))
        alt = item.get("alternative_pdf")
        if alt:
            target = index.get(alt["attachment_id"])
            require(target and target["kind"] == "pdf" and target["url"] == alt["url"],
                    f"Invalid PDF reference: {seq}")
    require(actual == expected, f"Source references missing={len(expected-actual)}, extra={len(actual-expected)}")
    return len(expected)


def classify(index, catalog, priority_keys):
    # Bind to the stable annex identity, so that a revision can replace its file IDs.
    linked = defaultdict(set)
    reasons = defaultdict(set)
    for seq, row in index.items():
        for owner in row["owners"]:
            if owner.get("annex_key"):
                linked[annex_key(owner)].add(seq)
            if row["kind"] == "image" and owner["kind"] == "본문":
                reasons[seq].add("BODY_IMAGE")

    seen = set()
    for item in catalog:
        key = annex_key(item)
        require(key not in seen, f"Duplicate annex: {key}")
        seen.add(key)
        ids = {official_sequence(ref["url"]) for ref in item["sources"]}
        require(ids == linked.get(key, set()), f"Incorrect annex references: {key}")
        flags = set()
        if item["status"] == "PASS":
            flags.add("STRUCTURED_PASS")
        elif item.get("verification_evidence", {}).get("previous_pass"):
            flags.add("PREVIOUS_PASS")
        if key in priority_keys:
            flags.add("PRIORITY_SAMPLE")
        if flags:
            require(ids, f"Missing evidence for priority annex: {key}")
        title = re.sub(r"\s+", "", item["name"])
        if TOPIC.search(title):
            flags.add("REGULATORY_TOPIC")
        if SAFETY.search(title):
            flags.add("SAFETY_TOPIC")
        for seq in ids:
            reasons[seq].update(flags)
    require(priority_keys <= seen, f"Unresolved priority samples: {priority_keys-seen}")
    require(linked.keys() <= seen, "Attachment references an unknown annex")

    groups = {"weekly": [], "monthly": [], "on_change": []}
    for seq in sorted(index):
        flags = reasons[seq]
        if flags & WEEKLY_REASONS:
            group = "weekly"
        elif flags:
            group = "monthly"
        else:
            group = "on_change"
        groups[group].append(seq)
    return groups, reasons


def file_plan(seq, row, days, flags):
    proof = row.get("verification", {})
    last = proof.get("last_verified_at")
    due = None
    if last:
        stamp = datetime.fromisoformat(last)
        require(stamp.tzinfo and SHA256.fullmatch(proof.get("last_verified_sha256") or ""),
                f"Invalid verification evidence: {seq}")
        if days:
            due = (stamp + timedelta(days=days)).isoformat()
    return {"attachment_id": seq, "url": row["url"], "kind": row["kind"], "owners": row["owners"],
            "reasons": sorted(flags) or ["CHANGE_OR_SPARE_CAPACITY"],
            "delivery": row["delivery"], "alternative_pdf": row.get("alternative_pdf"),
            "last_verified_at": last, "last_verified_sha256": proof.get("last_verified_sha256"),
            "observation_status": proof.get("status"), "proposed_due_at": due}


def build_report(snapshot, manifest_sha):
    manifest = verify_public(snapshot, read_json(snapshot / "manifest.json")["base_commit"],
                             file_record(snapshot / "laws_data.json")["sha256"], manifest_sha, published=True)
    registry = read_registry(ROOT / "config/law_registry.json")
    batch = read_snapshot(snapshot / "laws_data.json", registry)
    attachments = json.loads((snapshot / "attachments.json").read_bytes(), object_pairs_hook=unique_fields)
    require(attachments["source_batch_sha256"] == batch["file_sha256"], "Attachment batch mismatch")
    index = previous_observations(snapshot, manifest, attachments["attachments"])
    locations = check_owners(index, read_json(snapshot / "laws_data.json")["data"])
    catalog = read_json(snapshot / "catalog.json")["items"]
    expected_annexes = {(doc["version"]["source_key"], kind, key, doc["version"]["version"])
                        for doc in batch["docs"].values() for kind, key in doc["appendices"]}
    actual_annexes = {(*annex_key(row), row["source_version"]) for row in catalog}
    require(actual_annexes == expected_annexes, "Current annex identities do not match the source batch")
    samples = read_json(ROOT / "verification/law-v22-material-audit.json")["priority"]
    keys = {annex_key(item) for item in samples}
    require(keys and len(keys) == len(samples), "Empty or duplicate priority samples")
    groups, reasons = classify(index, catalog, keys)
    all_ids = [seq for group in groups.values() for seq in group]
    assigned = set(all_ids)
    missing = len(index.keys() - assigned)
    duplicates = len(all_ids) - len(assigned)
    require(not missing and not duplicates and assigned == index.keys(), "Non-exclusive assignment")
    counts = {7: len(groups["weekly"]), 30: len(groups["monthly"])}
    need = capacity(counts)
    summary = {"snapshot_id": manifest["snapshot_id"], "manifest_sha256": manifest_sha,
               "as_of": batch["captured_at"], "laws": len(batch["docs"]), "annexes": len(catalog),
               "source_locations": locations, "unique_files": len(index), "missing": missing,
               "duplicate_assignments": duplicates,
               "priority_samples": len(keys), "pass_annexes": sum(row["status"] == "PASS" for row in catalog),
               "reason_counts_including_overlap": dict(Counter(flag for flags in reasons.values() for flag in flags)),
               "capacity": need, "trial_request_cap": SLOT_LIMIT,
               "ideal_spare_requests": SLOT_LIMIT - need["balanced_daily_peak_checks"], "groups": {}}
    result = {}
    for name, days in (("weekly", 7), ("monthly", 30), ("on_change", None)):
        rows = [file_plan(seq, index[seq], days, reasons[seq]) for seq in groups[name]]
        result[name] = rows
        summary["groups"][name] = {
            "files": len(rows), "days": days, "daily_ceiling": (len(rows) + days - 1) // days if days else None,
            "kinds": dict(Counter(row["kind"] for row in rows)),
            "unknown_verification_time": sum(not row["last_verified_at"] for row in rows),
        }
    return {"summary": summary, "assignments": result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = build_report(args.snapshot, args.manifest_sha256)
    with args.report.open("xb") as output:
        output.write(encoded(report))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
