"""Identify V2 publication evidence that needs renewal after an official source change."""
from collections import defaultdict
from html import unescape
import re

from collect_law_attachments import official_sequence
from law_version_events import article_number, attachment_events, norm


REFERENCE = re.compile(r'flDownload\.do\?flSeq=([0-9]+)|<img\b[^>]*?\bid=["\']([0-9]+)["\']', re.I)
VERSION_FIELDS = ("source_key", "version", "effective_date")
OWNER_FIELDS = ("조문키", "조문번호", "조문가지번호", "항번호", "호번호", "목번호", "별표구분", "별표키")
BODY_BOUNDARY = re.compile(r"\n|<br\b[^>]*>|</(?:p|div|li)\s*>", re.I)
HTML_TAG = re.compile(r"<[^>]+>")


def heading_before_reference(text, offset):
    for line in reversed(BODY_BOUNDARY.split(text[:offset])):
        heading = article_number(HTML_TAG.sub("", line))
        if heading is not None:
            return heading
    return None


def reference_locations(raw):
    locations = defaultdict(set)

    def visit(value, path, owners):
        if isinstance(value, dict):
            identity = tuple((name, str(norm(value[name]))) for name in OWNER_FIELDS if name in value)
            if identity:
                owners = (*owners, *identity)
            for key, part in value.items():
                visit(part, (*path, key.replace("~", "~0").replace("/", "~1")), owners)
        elif isinstance(value, list):
            for index, part in enumerate(value):
                visit(part, (*path, str(index)), owners)
        elif isinstance(value, str):
            pointer = "/" + "/".join(path)
            text = unescape(value)
            unstructured_body = not owners and "조문내용" in path
            for occurrence, match in enumerate(REFERENCE.finditer(text)):
                file_seq, image_seq = match.groups()
                kind = "download" if file_seq else "image"
                heading = heading_before_reference(text, match.start()) if unstructured_body else None
                placement = owners if heading is None else (("조문번호", heading),)
                locations[file_seq or image_seq].add((pointer, placement, kind, occurrence))

    visit(raw, (), ())
    return locations


def describe(locations):
    return [{"pointer": path, "owners": [list(owner) for owner in owners], "kind": kind, "occurrence": occurrence}
            for path, owners, kind, occurrence in sorted(locations)]


def checked_attachments(observations):
    if observations is None:
        return {}, set(), 0
    before, after = observations["before"], observations["after"]
    confirmed = {}
    for snapshot in (before, after):
        for url, record in snapshot.items():
            official_sequence(url)
            if record["status"] == "COLLECTED" and not re.fullmatch(r"[0-9a-f]{64}", record.get("sha256") or ""):
                raise ValueError(f"수신 성공 첨부의 SHA-256 형식이 잘못됐습니다: {url}")
    for event in attachment_events(before, after):
        confirmed[event["location"]["flSeq"]] = {
            "before": event["before"]["sha256"], "after": event["after"]["sha256"],
        }
    unverified = {official_sequence(url) for url, seen in after.items() if seen["status"] != "COLLECTED"}
    return confirmed, unverified, len(after)


def annex_impacts(previous, current, version_changed, suspect_bytes):
    changes = []
    for kind, key in sorted(previous.keys() | current.keys()):
        identity = kind, key
        old, new = previous.get(identity), current.get(identity)
        if old is None:
            reason = "ADDED"
        elif new is None:
            reason = "REMOVED"
        elif norm(old) != norm(new):
            reason = "DEFINITION_CHANGED"
        elif version_changed:
            reason = "SOURCE_VERSION_CHANGED"
        elif suspect_bytes and suspect_bytes.intersection(reference_locations(new)):
            reason = "ATTACHMENT_EVIDENCE_CHANGED"
        else:
            continue
        changes.append({"kind": kind, "annex_key": key, "reason": reason,
                        "action": "REMOVE" if new is None else "REVERIFY",
                        "attachment_ids": sorted(reference_locations(new))})
    return changes


def revision_impact(previous_source, current_source, before, after, observations=None):
    changed_bytes, unverified, observations_count = checked_attachments(observations)
    current_ids = set()
    previous_ids = set()
    affected = []
    for key, new_doc in sorted(after["docs"].items()):
        old_doc = before["docs"].get(key)
        old = reference_locations(previous_source[key]["raw_data"]) if old_doc else {}
        new = reference_locations(current_source[key]["raw_data"])
        current_ids.update(new)
        previous_ids.update(old)
        version_changed = old_doc is not None and any(
            old_doc["version"][field] != new_doc["version"][field] for field in VERSION_FIELDS)
        attachments = []
        for seq in sorted(old.keys() | new.keys()):
            earlier, latest = old.get(seq, {}), new.get(seq, {})
            reasons = []
            if seq not in old:
                reasons.append("ADDED")
            elif seq not in new:
                reasons.append("REMOVED")
            elif earlier != latest:
                reasons.append("REFERENCE_LOCATION_CHANGED")
            if latest and version_changed:
                reasons.append("SOURCE_VERSION_CHANGED")
            if latest and seq in changed_bytes:
                reasons.append("SAME_URL_BYTES_CHANGED")
            if latest and seq in unverified:
                reasons.append("DOWNLOAD_UNVERIFIED")
            if reasons:
                entry = {"attachment_id": seq, "reasons": reasons, "action": "REVERIFY" if latest else "REMOVE",
                         "before": describe(earlier), "after": describe(latest)}
                if seq in changed_bytes:
                    entry["sha256"] = changed_bytes[seq]
                attachments.append(entry)

        annexes = annex_impacts(old_doc["appendices"] if old_doc else {}, new_doc["appendices"], version_changed,
                               changed_bytes.keys() | unverified)
        if attachments or annexes:
            affected.append({"legacy_id": key,
                             "before_version": ({field: old_doc["version"][field] for field in VERSION_FIELDS}
                                                if old_doc else None),
                             "after_version": {field: new_doc["version"][field] for field in VERSION_FIELDS},
                             "attachments": attachments, "annexes": annexes})
    check_scope = "SUPPLIED_OBSERVATIONS" if observations_count else "NOT_CHECKED"
    revalidate_ids = {row["attachment_id"] for law in affected for row in law["attachments"]
                      if row["action"] == "REVERIFY"}
    revalidate_ids.update(seq for law in affected for annex in law["annexes"] for seq in annex["attachment_ids"])
    return {
        "schema_version": 1,
        "previous_batch_sha256": before["file_sha256"],
        "current_batch_sha256": after["file_sha256"],
        "laws_checked": len(after["docs"]),
        "byte_check": {"scope": check_scope, "observations": observations_count},
        "affected_laws": affected,
        "revalidate_attachment_ids": sorted(revalidate_ids),
        "unreferenced_attachment_ids": sorted(previous_ids - current_ids),
        "requires_revalidation": bool(affected),
    }, current_ids
