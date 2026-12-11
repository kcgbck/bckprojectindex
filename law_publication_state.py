"""Keep the outcome of an observation independent of its preserved data snapshot."""
from datetime import datetime

from law_release_package import SHA256, digest, encoded, read_json, require


CANDIDATE_STATUS = "run-status.json"
CURRENT_STATUS = "status.json"
VOLATILE = {"observed_at", "next_check_at", "last_verified_at", "observation_batch_sha256", "evidence_batch_sha256",
            "observed_on", "freshness"}


def stable(value):
    if isinstance(value, dict):
        return {key: stable(part) for key, part in value.items() if key not in VOLATILE}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return value


def stable_attachments(attachments, catalog):
    from law_revision_refresh import previous_checks

    known = previous_checks(attachments, catalog)
    result = {}
    for seq, row in attachments.items():
        record = row.get("verification", {})
        fallback = known.get(seq, {})
        status = record.get("status") or fallback.get("status") or "REFERENCE_ONLY"
        checksum = record.get("sha256") or record.get("last_verified_sha256") or fallback.get("sha256")
        result[seq] = {key: val for key, val in row.items() if key != "verification"} | {
            "byte_evidence": {"status": status, "sha256": checksum},
        }
    return result


def capture_status(payload, documents, versions, coverage, revalidation, batch):
    attachments = read_json(payload / "attachments.json")["attachments"]
    catalog = read_json(payload / "catalog.json")["items"]
    material = {"documents": {key: value["version"]["normalized_source_sha256"] for key, value in documents.items()},
                "versions": stable(versions["sources"]), "coverage": coverage, "attachments": stable_attachments(attachments, catalog),
                "catalog": stable(catalog),
                "tables": {item["outputs"]["json"]: read_json(payload / item["outputs"]["json"])["table"]
                           for item in catalog if item["status"] == "PASS"}}
    return {"schema_version": 1, "semantic_sha256": digest(encoded(material)), "checked_at": batch["captured_at"],
            "checked_batch_sha256": batch["file_sha256"], "laws": coverage["laws"], "coverage": coverage,
            "observations": {seq: row["verification"] for seq, row in attachments.items() if "verification" in row},
            "retry": {seq: row["verification"]["status"] for seq, row in attachments.items()
                      if row.get("verification", {}).get("status") not in (None, "COLLECTED", "PDF_ALTERNATIVE")},
            "received_bytes": revalidation.get("received_bytes", 0),
            "periodic_checked": revalidation.get("periodic_checked", 0),
            "periodic_deferred": revalidation.get("periodic_deferred", 0)}


def check_status(status, manifest):
    when = datetime.fromisoformat(status["checked_at"])
    require(status["schema_version"] == 1 and status["semantic_sha256"] == manifest["semantic_sha256"]
            and SHA256.fullmatch(status["checked_batch_sha256"]) and when.tzinfo is not None
            and len(status["observations"]) <= sum(manifest["coverage"]["attachment_status"].values())
            and status["laws"] == manifest["coverage"]["laws"], "Invalid law observation status")
    return status


def previous_observations(snapshot, manifest, index):
    path = snapshot / CURRENT_STATUS
    if not path.is_file():
        return index
    state = check_status(read_json(path), manifest)["observations"]
    require(state.keys() <= index.keys(), "Observation not present in the law attachment list")
    return {seq: row | {"verification": state[seq]} if seq in state else row for seq, row in index.items()}
