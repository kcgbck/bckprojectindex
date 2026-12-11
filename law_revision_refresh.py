"""Rebuild changed public attachments and annexes from the current official batch."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
import time
from zipfile import BadZipFile, ZipFile

from collect_law_attachments import FILE_LIMIT, IMAGE_FORMATS, MIB, detect_format, download, official_sequence
from law_release_package import encoded, read_json, require
from law_revision_impact import reference_locations
from law_table_sources import EXPECTED, FIELDS, SCHEMA, cache_file
from law_version_events import attachment_events, many, raw_info


LINK = "https://www.law.go.kr/LSW/flDownload.do?flSeq="
BATCH_BYTES = 1536 * MIB
WORKERS = 8
GROUPS = ("pdf", "office", "other", "image")


def evidence(record):
    return {k: record[k] for k in ("status", "sha256", "bytes", "format") if k in record}


def attachment_kind(pointer, representation):
    if representation == "image":
        return "image"
    return next((kind for field, kind in FIELDS.items() if field in pointer.split("/")), "other")


def current_attachments(previous, current, affected, before_docs, after_docs, check_ids):
    previous_keys = {before_docs[key]["version"]["source_key"] for key in affected if key in before_docs}
    result = {}
    for seq, entry in previous.items():
        unchanged = [owner for owner in entry["owners"] if owner["source_key"] not in previous_keys]
        if unchanged:
            result[seq] = entry | {"owners": unchanged}

    for key in sorted(affected):
        version = after_docs[key]["version"]
        for seq, places in reference_locations(current[key]["raw_data"]).items():
            for pointer, placement, representation, _ in sorted(places):
                context = dict(placement)
                kind = attachment_kind(pointer, representation)
                role = context.get("별표구분")
                if role is None and kind == "image":
                    role = next((label for label in ("부칙", "제개정이유") if label in pointer.split("/")), "본문")
                owner = {"source_key": version["source_key"], "source_version": version["version"],
                         "kind": role, "annex_key": context.get("별표키"), "pointer": pointer}
                old = previous.get(seq)
                unchanged = old and old["kind"] == kind and seq not in check_ids
                row = result.setdefault(seq, (old | {"owners": []}) if unchanged else
                                        {"delivery": "OFFICIAL_LINK", "kind": kind, "url": LINK + seq, "owners": []})
                require(row["kind"] == kind, f"공식 첨부 용도 충돌: {seq}")
                if owner not in row["owners"]:
                    row["owners"].append(owner)
    return result


def annex_rows(source, selected):
    raw = source["raw_data"]
    root, _, version = raw_info(raw)
    wrapper = next(k for k, v in raw.items() if v is root)
    base_path = f"/{wrapper}/별표/별표단위"
    annexes = []
    appendix = (root.get("별표") or {}).get("별표단위")
    for index, item in enumerate(many(appendix)):
        ident = str(item["별표구분"]), str(item["별표키"])
        if ident not in selected:
            continue
        files = {}
        for field, kind in FIELDS.items():
            urls = reference_locations(item.get(field))
            if urls:
                files[kind] = [{"url": LINK + seq} for seq in sorted(urls)]
        annexes.append({"source_key": version["source_key"], "source_version": version["version"],
                        "effective_date": version["effective_date"], "law": source["title"], "kind": ident[0],
                        "annex_key": ident[1], "pointer": f"{base_path}/{index}" if isinstance(appendix, list) else base_path,
                        "name": item.get("별표제목") or item.get("별표제목문자열") or " ".join(ident),
                        "inline": item.get("별표내용"), "files": files})
    require(len(annexes) == len(selected), f"개정 별표의 현재 원문과 목록 불일치: {version['source_key']}")
    return annexes


def image_alternatives(index, ids):
    pdfs = {}
    for seq, row in index.items():
        if row["kind"] == "pdf":
            for owner in row["owners"]:
                key = tuple(owner[k] for k in ("source_key", "source_version", "kind", "annex_key"))
                pdfs.setdefault(key, set()).add(seq)

    alternatives = {}
    for seq in sorted(ids):
        if index[seq]["kind"] != "image":
            continue
        owners = index[seq]["owners"]
        matches = [pdfs.get(tuple(owner[k] for k in ("source_key", "source_version", "kind", "annex_key")), set())
                   for owner in owners if owner["annex_key"]]
        if matches and len(matches) == len(owners) and all(len(m) == 1 and m == matches[0] for m in matches):
            alternatives[seq] = next(iter(matches[0]))
    return alternatives


def allowed_type(payload, role):
    fmt = detect_format(payload)
    allowed = EXPECTED.get(role, IMAGE_FORMATS if role == "image" else None)
    if not fmt or (allowed is not None and fmt not in allowed):
        return None
    if fmt == "HWPX":
        try:
            with ZipFile(BytesIO(payload)) as archive:
                if sum(member.file_size for member in archive.infolist()) > 128 * MIB:
                    return None
        except BadZipFile:
            return None
    return fmt


def receive_changed(db_path, index, ids, fetch):
    observations = {}
    received = 0
    started = time.monotonic()
    with closing(sqlite3.connect(db_path)) as db, ThreadPoolExecutor(max_workers=WORKERS) as executor:
        db.executescript(SCHEMA)
        for role in GROUPS:
            ordered = sorted(seq for seq in ids if index[seq]["kind"] == role)
            for start in range(0, len(ordered), WORKERS):
                group = ordered[start:start + WORKERS]
                limit = min(FILE_LIMIT, (BATCH_BYTES - received) // len(group))
                if limit <= 0 or time.monotonic() - started > 35 * 60:
                    for seq in group:
                        observations[seq] = {"status": "BUDGET_DEFERRED"}
                    continue
                chunks = executor.map(lambda seq: fetch(index[seq]["url"], limit), group)
                for seq, transfer in zip(group, chunks, strict=True):
                    received += transfer.received
                    body = transfer.payload
                    fmt = allowed_type(body, role) if body is not None else None
                    status = "COLLECTED" if fmt else ("INVALID_FILE" if body is not None else transfer.status)
                    current = {"status": status}
                    if fmt:
                        current.update(format=fmt, bytes=len(body), sha256=sha256(body).hexdigest())
                    observations[seq] = current
                    if role in ("pdf", "office"):
                        cache_file(db, role, LINK + seq, body if fmt else None, status,
                                   transfer.detail, transfer.received, transfer.requests)
                    elif role == "image" and fmt:
                        with db:
                            db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (current["sha256"], body))
                            db.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
                                       (seq, LINK + seq, role, status, transfer.detail, fmt, current["sha256"],
                                        current["bytes"], transfer.received, transfer.requests))
    return observations, received


def previous_checks(index, catalog):
    result = {}
    for seq, row in index.items():
        status = row.get("verification", {})
        if status.get("status") == "COLLECTED":
            result[seq] = evidence(status)
        if row.get("delivery") == "APPROVED_RELEASE":
            release = row["release"]
            result.setdefault(seq, {"status": "COLLECTED", "sha256": release["member_sha256"],
                                    "bytes": release["member_bytes"]})
    for item in catalog:
        for ref in item["sources"]:
            if ref["status"] == "COLLECTED":
                result.setdefault(official_sequence(ref["url"]),
                    {"status": "COLLECTED", "sha256": ref["sha"], "bytes": ref["size"], "format": ref["format"]})
    return result


def refresh(previous, output, current, before, after, impact, hwp_tools, scratch, fetch=download):
    from verify_law_tables import inspect_annex, record_map, render_output, summarize

    previous_list = read_json(previous / "attachments.json")
    old_index = previous_list["attachments"]
    catalog = read_json(previous / "catalog.json")["items"]
    affected = {item["legacy_id"]: item for item in impact["affected_laws"]}
    check_ids = set(impact["revalidate_attachment_ids"])
    # Retry unfinished verified references, even if the law's next API response is byte-identical.
    check_ids.update(seq for seq, row in old_index.items()
                     if row.get("verification", {}).get("status") not in (None, "COLLECTED", "PDF_ALTERNATIVE"))
    index = current_attachments(old_index, current, affected, before["docs"], after["docs"], check_ids)
    check_ids.intersection_update(index)

    selected = {key: {(row["kind"], row["annex_key"]) for row in value["annexes"]}
                for key, value in affected.items()}
    for item in catalog:
        if any(official_sequence(ref["url"]) in check_ids for ref in item["sources"]):
            key = next((k for k, doc in after["docs"].items()
                        if doc["version"]["source_key"] == item["source_key"]), None)
            if key is not None:
                annex_key = item["kind"], item["annex_key"]
                if annex_key in after["docs"][key]["appendices"]:
                    selected.setdefault(key, set()).add(annex_key)
    affected_annexes = {(after["docs"][key]["version"]["source_key"], *annex)
                        for key, entries in selected.items() for annex in entries}
    affected_annexes.update((before["docs"][key]["version"]["source_key"], *annex)
                            for key, entries in selected.items() if key in before["docs"] for annex in entries)
    drafts = [row for key, entries in selected.items()
              for row in annex_rows(current[key], entries & after["docs"][key]["appendices"].keys())]
    for draft in drafts:
        check_ids.update(official_sequence(ref["url"]) for refs in draft["files"].values() for ref in refs)
    require(check_ids <= index.keys(), "재검증할 별표와 공식 첨부 목록 불일치")
    for seq in check_ids:
        index[seq]["delivery"] = "OFFICIAL_LINK"
        index[seq].pop("release", None)
        index[seq].pop("alternative_pdf", None)

    alternatives = image_alternatives(index, check_ids)
    checks = previous_checks(old_index, catalog)
    cache = scratch / "attachments.sqlite3"
    observed, received = receive_changed(cache, index, check_ids - alternatives.keys(), fetch)
    for seq, target in alternatives.items():
        checked = observed.get(target) or checks.get(target, {})
        if checked.get("status") == "COLLECTED":
            index[seq]["delivery"] = "OFFICIAL_PDF_ALTERNATIVE"
            index[seq]["alternative_pdf"] = {"attachment_id": target, "url": index[target]["url"]}
            observed[seq] = {"status": "PDF_ALTERNATIVE"}
        else:
            observed[seq] = {"status": "BUDGET_DEFERRED"}

    for seq, record in observed.items():
        index[seq]["verification"] = record
    for seq, row in index.items():
        replacement = row.get("alternative_pdf", {}).get("attachment_id")
        if replacement and (replacement not in index or
                            observed.get(replacement, {}).get("status") not in ("COLLECTED", None)):
            row["delivery"] = "OFFICIAL_LINK"
            row.pop("alternative_pdf")
            row["verification"] = {"status": "BUDGET_DEFERRED"}

    with closing(sqlite3.connect(cache)) as db:
        records = record_map(db)
    updated = [inspect_annex(cache, row, records, hwp_tools, None) for row in drafts]
    for item in updated:
        if item["status"] == "SOURCE_MISSING" and (item["original"] or {}).get("status") == "COLLECTED":
            item.update(status="REVIEW", type="GRAPHIC", reason="VERIFIED_IMAGE_ONLY")
    untouched = [item for item in catalog
                 if (item["source_key"], item["kind"], item["annex_key"]) not in affected_annexes]
    for item in untouched:
        if item["status"] == "PASS":
            item["table"] = read_json(previous / item["outputs"]["json"])["table"]
    results = sorted(untouched + updated, key=lambda row: (row["kind"] != "별표", row["source_key"],
                                                             row["annex_key"], row["kind"]))
    current_defs = {(doc["version"]["source_key"], doc["version"]["version"], *annex)
                    for doc in after["docs"].values() for annex in doc["appendices"]}
    keys = {(row["source_key"], row["source_version"], row["kind"], row["annex_key"]) for row in results}
    require(len(results) == len(keys) and keys == current_defs, "현재 별표 전체 목록 또는 검증 결과 누락")
    stats = summarize(results, [], cache, after["file_sha256"])
    known = {seq: record for seq, record in checks.items() if seq in index} | observed
    official_sources = {official_sequence(ref["url"]) for row in results for ref in row["sources"]}
    stats["files"] = dict(Counter(known.get(seq, {}).get("status", "REFERENCE_ONLY") for seq in official_sources))
    stats["received_bytes"] = received
    stats["cache_scope"] = "CURRENT_INCREMENTAL_DOWNLOADS"
    rendered = scratch / "rendered"
    render_output(rendered, results, stats)
    for path in rendered.iterdir():
        path.replace(output / path.name)
    (output / "attachments.json").write_bytes(encoded(previous_list | {
        "source_batch_sha256": after["file_sha256"], "attachments": index,
    }))
    statuses = {seq: "COLLECTED" if known.get(seq, {}).get("status") == "COLLECTED" else "REFERENCE_ONLY"
                for seq in index}
    coverage = {"annexes": len(results), "table_status": stats["status"],
                "attachment_status": dict(Counter(statuses.values())),
                "attachment_kind_counts": dict(Counter(index[seq]["kind"] + ":" + status for seq, status in statuses.items()))}
    byte_events = attachment_events({LINK + seq: ref for seq, ref in checks.items()},
                                    {LINK + seq: ref for seq, ref in observed.items()})
    report = {"checked": len(observed), "received_bytes": received, "retried": sorted(check_ids),
              "results": dict(Counter(row["status"] for row in observed.values())),
              "removed": sorted(old_index.keys() - index.keys()), "annexes_revalidated": len(updated),
              "same_url_changes": byte_events}
    return coverage, dict(Counter(row["delivery"] for row in index.values())), report
