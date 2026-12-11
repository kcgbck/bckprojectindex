"""Publish independently measured source, structure and retention coverage."""
from collections import Counter, defaultdict
import re

from collect_law_attachments import official_sequence
from law_release_package import SHA256


TABLE_TYPES = {"REGULAR", "REGULAR_WITH_NOTES", "MERGED", "MULTIPAGE", "MULTIPLE_TABLES",
               "MULTILEVEL_HEADER", "IRREGULAR", "MIXED_TABLES"}
MAP_TITLE = re.compile(r"구역도|위치도|약도|금지구역.*(?:지도|도면)")


def document_type(item):
    kind = item["type"]
    if kind == "DELETED":
        return "DELETED"
    if item["kind"] == "서식" or kind == "FORM_FIELDS":
        return "FORM"
    if MAP_TITLE.search(item.get("name", "")):
        return "MAP"
    if kind == "GRAPHIC":
        original = item.get("original") or {}
        return "IMAGE" if original.get("kind") == "image" else "MIXED"
    if kind in TABLE_TYPES or item["status"] == "PASS":
        return "TABLE"
    if kind == "NO_GRID":
        return "TEXT"
    return "UNCLASSIFIED"


def source_confirmed(ref):
    return (ref.get("status") == "COLLECTED" and SHA256.fullmatch(ref.get("sha") or "")
            and type(ref.get("size")) is int and ref["size"] > 0)


def classify(catalog, attachments, releases):
    rows, grouped = [], defaultdict(list)
    for item in catalog:
        kind = document_type(item)
        refs = {official_sequence(row["url"]): row for row in item["sources"] if row["url"]}
        original_known = any(source_confirmed(ref) for ref in refs.values())
        active = kind != "DELETED"
        structure = item["status"]
        if structure == "SOURCE_MISSING":
            structure = "MISSING"
        if kind in {"DELETED", "FORM", "MAP", "IMAGE", "TEXT"}:
            structure = "ORIGINAL" if original_known and active else "NOT_APPLICABLE" if not active else "MISSING"
        elif kind == "MIXED":
            structure = "REVIEW" if structure == "PASS" else structure
        declarations = {seq for seq in refs if attachments.get(seq, {}).get("delivery") == "APPROVED_RELEASE"}
        verified = declarations & releases.keys()
        source = "NOT_APPLICABLE" if not active else "COLLECTED" if original_known else (
            "MISSING" if not refs or structure == "MISSING" else "REFERENCE_ONLY")
        retention = "VERIFIED_RELEASE" if verified else "RELEASE_UNVERIFIED" if declarations else "OFFICIAL_ONLY"
        row = {field: item[field] for field in ("source_key", "source_version", "kind", "annex_key", "pointer", "name")}
        row.update(document_type=kind, source_status=source, structure_status=structure, retention_status=retention,
                   legacy_status=item["status"], verification_evidence=item.get("verification_evidence"),
                   attachment_ids=sorted(refs), retained_attachment_ids=sorted(verified))
        rows.append(row)
        grouped[kind].append(row)
    counts = {kind: {"total": len(values), "source": dict(Counter(row["source_status"] for row in values)),
                     "structure": dict(Counter(row["structure_status"] for row in values)),
                     "retention": dict(Counter(row["retention_status"] for row in values))}
              for kind, values in grouped.items()}
    table = counts.get("TABLE", {})
    return {"schema_version": 1, "types": counts, "materials": rows,
            "table_validation": {"denominator": table.get("total", 0),
                                 "pass": table.get("structure", {}).get("PASS", 0)},
            "attachment_retention": {"total": len(attachments), "verified_release": len(releases)}}
