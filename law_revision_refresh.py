"""Rebuild changed public attachments and annexes from the current official batch."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from threading import Lock
import time
from urllib.request import BaseHandler, build_opener

from collect_law_attachments import FILE_LIMIT, IMAGE_FORMATS, MIB, detect_format, download, official_sequence
from law_attachment_rotation import IdentityRedirect, ROTATION_WORKERS, RequestBudget, interval, targets
from law_release_package import encoded, read_json, release_link, require
from law_revision_impact import reference_locations
from law_table_sources import EXPECTED, FIELDS, SCHEMA, cache_file
from law_version_events import attachment_events, many, raw_info


LINK = "https://www.law.go.kr/LSW/flDownload.do?flSeq="
RELEASE_REGISTRY = Path(__file__).with_name("config") / "law_attachment_releases.json"
BATCH_BYTES = 1536 * MIB
WORKERS = 8
OBSERVATION_LIMIT = 96
OBSERVATION_BYTES = 128 * MIB
OBSERVATION_SECONDS = 180
TRANSFER_SECONDS = 35 * 60
RULES_VERSION = "law-v22.1"

GROUPS = ("pdf", "office", "other", "image")
PDF_LOCK = Lock()


class CountRequests(BaseHandler):
    """Observe each redirect and retry in the non-ledger download path."""
    def __init__(self):
        self.count = 0

    def https_request(self, request):
        self.count += 1
        return request


def extractor_sha256():
    source = Path(__file__).parent
    names = ("verify_law_tables.py", "verify_law_table_samples.py", "requirements-law-parsers.txt",
             "requirements-law-hwp.txt")
    return sha256(b"\0".join((source / name).read_bytes().replace(b"\r\n", b"\n") for name in names)).hexdigest()


def stale_validator_items(catalog, extractor):
    return {(row["source_key"], row["source_version"], row["kind"], row["annex_key"])
            for row in catalog if (stamp := row.get("verification_evidence", {})).get("extractor_sha256")
            and (stamp["extractor_sha256"] != extractor or stamp.get("rules_version") != RULES_VERSION)}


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
            for pointer, placement, representation, occurrence in sorted(places):
                context = dict(placement)
                kind = attachment_kind(pointer, representation)
                role = context.get("별표구분")
                if role is None and kind == "image":
                    role = next((label for label in ("부칙", "제개정이유") if label in pointer.split("/")), "본문")
                owner = {"source_key": version["source_key"], "source_version": version["version"],
                         "kind": role, "annex_key": context.get("별표키"), "pointer": pointer,
                         "placement": [list(part) for part in placement], "occurrence": occurrence}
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
    return fmt


def readable_transfer(transfer):
    """Reject damaged containers before recording successful live observations."""
    from io import BytesIO
    from zipfile import BadZipFile, ZipFile
    from collect_law_attachments import Transfer

    if not transfer.payload:
        return transfer
    fmt = detect_format(transfer.payload)
    try:
        if fmt == "PDF":
            import pymupdf
            # Downloads run on multiple threads, but the PDF parser cannot.
            with PDF_LOCK, pymupdf.open(stream=transfer.payload, filetype="pdf") as pdf:
                if not len(pdf) or pdf.needs_pass or pdf.is_repaired:
                    raise ValueError("Unreadable PDF")
        elif fmt == "HWP":
            header = transfer.payload[28:32]
            if header not in (b"\xfe\xff\x09\x00", b"\xfe\xff\x0c\x00") or len(transfer.payload) % (1 << header[2]):
                raise ValueError("Invalid HWP sector layout")
        elif fmt == "HWPX":
            with ZipFile(BytesIO(transfer.payload)) as package:
                if "Contents/section0.xml" not in package.namelist() or package.testzip():
                    raise ValueError("Unreadable HWPX")
        elif fmt in IMAGE_FORMATS:
            from PIL import Image
            with Image.open(BytesIO(transfer.payload)) as image:
                image.verify()
    except (BadZipFile, OSError, RuntimeError, ValueError, SyntaxError):
        return Transfer("INVALID_FILE", None, transfer.received, transfer.requests, "damaged container")
    return transfer


def receive_changed(db_path, index, ids, fetch, *, budget=BATCH_BYTES, seconds=TRANSFER_SECONDS,
                    workers=WORKERS, ordered=False, metrics=None):
    observations = {}
    received = 0
    started = time.monotonic()
    with closing(sqlite3.connect(db_path)) as db, ThreadPoolExecutor(max_workers=workers) as executor:
        db.executescript(SCHEMA)
        queues = ([list(ids)] if ordered else
                  [sorted(seq for seq in ids if index[seq]["kind"] == role) for role in GROUPS])
        for queue in queues:
            for start in range(0, len(queue), workers):
                group = queue[start:start + workers]
                limit = min(FILE_LIMIT, (budget - received) // len(group))
                if limit <= 0 or time.monotonic() - started >= seconds:
                    for seq in group:
                        observations[seq] = {"status": "BUDGET_DEFERRED"}
                    continue
                def timed_fetch(seq):
                    start_time = time.monotonic()
                    result = fetch(index[seq]["url"], limit)
                    if metrics is not None:
                        metrics[seq] = {"requests": getattr(result, "physical_requests", None),
                                        "received_bytes": result.received,
                                        "elapsed_ms": round((time.monotonic() - start_time) * 1000),
                                        "cached": bool(result.payload) and not result.requests and not result.received,
                                        "completed_at": datetime.now(timezone.utc).isoformat()}
                    return result
                chunks = executor.map(timed_fetch, group)
                for seq, transfer in zip(group, chunks, strict=True):
                    role = index[seq]["kind"]
                    received += transfer.received
                    body = transfer.payload
                    fmt = allowed_type(body, role) if body is not None else None
                    status = "COLLECTED" if fmt else ("INVALID_FILE" if body is not None else transfer.status)
                    current = {"status": status}
                    if fmt:
                        current.update(format=fmt, bytes=len(body), sha256=sha256(body).hexdigest())
                    if ordered and not fmt and transfer.detail:
                        current["failure_detail"] = transfer.detail
                    observations[seq] = current
                    if role in ("pdf", "office"):
                        cache_file(db, role, LINK + seq, body if fmt else None, status,
                                   transfer.detail, transfer.received, transfer.requests)
                    elif role == "image" and fmt:
                        with db:
                            db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (current["sha256"], body))
                            db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
                                       (seq, LINK + seq, role, status, transfer.detail, fmt, current["sha256"],
                                        current["bytes"], transfer.received, transfer.requests))
    return observations, received


def previous_checks(index, catalog):
    result = {}
    for seq, row in index.items():
        status = row.get("verification", {})
        if status.get("status") == "COLLECTED":
            result[seq] = evidence(status)
        elif status.get("last_verified_sha256"):
            result[seq] = {"status": "COLLECTED", "sha256": status["last_verified_sha256"]}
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


def observe_due(cache, index, current_ids, mandatory, captured_at, fetch=None, limit=OBSERVATION_LIMIT,
                validate=False, metrics=None):
    now = datetime.fromisoformat(captured_at)
    selected, stats = targets(index, index.keys() & current_ids - mandatory, now, limit)
    meter = RequestBudget(limit, seconds=OBSERVATION_SECONDS) if fetch is None else None
    source = meter.fetch if meter else fetch
    transfer = (lambda url, size: readable_transfer(source(url, size))) if validate else source
    observed, received = receive_changed(cache, index, selected, transfer,
                                         budget=OBSERVATION_BYTES, seconds=OBSERVATION_SECONDS,
                                         workers=ROTATION_WORKERS, ordered=True, metrics=metrics)
    if meter and metrics is not None:
        for seq in metrics:
            metrics[seq]["requests"] = meter.requests[seq]
    if meter and meter.stop_status is not None:
        raise ValueError(f"Official attachment service paused the rotation (HTTP {meter.stop_status})")
    attempted = {seq: row for seq, row in observed.items() if row["status"] != "BUDGET_DEFERRED"}
    if metrics is not None:
        # This path includes cold cohorts waiting for their slot in periodic_deferred.
        for seq in (index.keys() & current_ids) - mandatory - observed.keys():
            value = index[seq].get("verification", {}).get("next_check_at")
            if not value or datetime.fromisoformat(value) <= now:
                metrics[seq] = {"rotation_waiting": True}
    return (observed if validate else attempted), received, sum(row["due"] for row in stats.values()) - len(attempted)


def stamp_observation(row, record, batch_sha, captured_at, prior):
    status = record["status"]
    verified = status == "COLLECTED"
    delay = timedelta(days=interval(row) if verified else 1)
    stamp = record | {"observed_at": captured_at, "observation_batch_sha256": batch_sha,
                      "rules_version": RULES_VERSION,
                      "next_check_at": (datetime.fromisoformat(captured_at) + delay).isoformat()}
    if verified:
        stamp["last_verified_at"] = captured_at
        stamp["last_verified_sha256"] = record["sha256"]
    elif prior.get("sha256") or prior.get("last_verified_sha256"):
        stamp["last_verified_sha256"] = prior.get("last_verified_sha256") or prior["sha256"]
        stamp["last_verified_at"] = prior.get("last_verified_at")
    if status == "BUDGET_DEFERRED":
        stamp["next_check_at"] = prior.get("next_check_at") or captured_at
        stamp["observed_at"] = prior.get("observed_at")
    return stamp


def revalidation_closure(index, current_keys, docs, selected, check_ids, aliases):
    by_annex = defaultdict(set)
    by_attachment = defaultdict(set)
    for seq, row in index.items():
        for owner in row["owners"]:
            key = current_keys[owner["source_key"]]
            annex = owner["kind"], owner["annex_key"]
            if annex in docs[key]["appendices"]:
                by_annex[key, annex].add(seq)
                by_attachment[seq].add((key, annex))
    dependents = defaultdict(set)
    for seq, target in aliases.items():
        dependents[target].add(seq)
    for key, entries in selected.items():
        for annex in entries:
            check_ids.update(by_annex[key, annex])
    broken = {seq for seq, target in aliases.items() if target not in index}
    check_ids.update(broken)
    pending = list(check_ids)
    while pending:
        seq = pending.pop()
        linked = set(dependents[seq])
        broken.update(linked)
        for key, annex in by_attachment[seq]:
            chosen = selected.setdefault(key, set())
            if annex not in chosen:
                chosen.add(annex)
                linked.update(by_annex[key, annex])
        pending.extend(linked - check_ids)
        check_ids.update(linked)
    return broken


def refresh_plan(old_index, current, before, after, impact, stale):
    affected = {item["legacy_id"]: item for item in impact["affected_laws"]}
    check_ids = set(impact["revalidate_attachment_ids"])
    # Retry unfinished verified references, even if the law's next API response is byte-identical.
    check_ids.update(seq for seq, row in old_index.items()
                     if row.get("verification", {}).get("status") not in (None, "COLLECTED", "PDF_ALTERNATIVE"))
    index = current_attachments(old_index, current, affected, before["docs"], after["docs"], check_ids)
    check_ids.intersection_update(index)
    aliases = {seq: row["alternative_pdf"]["attachment_id"] for seq, row in old_index.items()
               if seq in index and row.get("alternative_pdf")}

    selected = {key: {(row["kind"], row["annex_key"]) for row in value["annexes"]}
                for key, value in affected.items()}
    current_keys = {doc["version"]["source_key"]: key for key, doc in after["docs"].items()}
    for source, version, kind, annex in sorted(stale or []):
        key = current_keys.get(source)
        if key and after["docs"][key]["version"]["version"] == version and (kind, annex) in after["docs"][key]["appendices"]:
            selected.setdefault(key, set()).add((kind, annex))
    broken_aliases = revalidation_closure(index, current_keys, after["docs"], selected, check_ids, aliases)
    return index, check_ids, selected, broken_aliases


def refresh(previous, output, current, before, after, impact, hwp_tools, scratch, fetch=download,
            periodic=None, periodic_bytes=0, periodic_deferred=0, prior_index=None, stale=None, extractor=None,
            daily=None, metrics=None):
    from verify_law_tables import inspect_annex, record_map, render_output, summarize

    previous_list = read_json(previous / "attachments.json")
    old_index = previous_list["attachments"] if prior_index is None else prior_index
    catalog = read_json(previous / "catalog.json")["items"]
    index, check_ids, selected, broken_aliases = refresh_plan(old_index, current, before, after, impact, stale)
    checks = previous_checks(old_index, catalog)
    periodic = periodic or {}
    affected_annexes = {(after["docs"][key]["version"]["source_key"], *annex)
                        for key, entries in selected.items() for annex in entries}
    affected_annexes.update((before["docs"][key]["version"]["source_key"], *annex)
                            for key, entries in selected.items() if key in before["docs"] for annex in entries)
    drafts = [row for key, entries in selected.items()
              for row in annex_rows(current[key], entries & after["docs"][key]["appendices"].keys())]
    require(all(official_sequence(ref["url"]) in check_ids
                for draft in drafts for refs in draft["files"].values() for ref in refs),
            "재검증할 별표와 공식 첨부 목록 불일치")
    for seq in check_ids:
        index[seq]["delivery"] = "OFFICIAL_LINK"
        index[seq].pop("release", None)
        index[seq].pop("alternative_pdf", None)

    alternatives = image_alternatives(index, check_ids - broken_aliases - periodic.keys())
    cache = scratch / "attachments.sqlite3"
    started = time.monotonic()

    def fetch_source(url, maximum):
        if fetch is download and metrics is not None:
            counter = CountRequests()
            response = readable_transfer(download(url, maximum, opener=build_opener(IdentityRedirect(), counter)))
            response.physical_requests = counter.count
            return response
        return readable_transfer(fetch(url, maximum)) if not daily else fetch(url, maximum)

    observed, received = receive_changed(cache, index, check_ids - alternatives.keys() - periodic.keys(), fetch_source,
                                         budget=BATCH_BYTES - periodic_bytes, workers=1 if daily else WORKERS,
                                         metrics=metrics)
    observed = periodic | observed
    fallback = set()
    for seq, target in alternatives.items():
        checked = observed.get(target) or checks.get(target, {})
        if checked.get("status") == "COLLECTED":
            index[seq]["delivery"] = "OFFICIAL_PDF_ALTERNATIVE"
            index[seq]["alternative_pdf"] = {"attachment_id": target, "url": index[target]["url"],
                                             "target_sha256": checked["sha256"], "equivalence": "UNVERIFIED"}
            observed[seq] = {"status": "PDF_ALTERNATIVE"}
        else:
            fallback.add(seq)
    if fallback:
        direct, extra_bytes = receive_changed(cache, index, fallback, fetch_source,
                                              budget=BATCH_BYTES - periodic_bytes - received,
                                              seconds=TRANSFER_SECONDS - (time.monotonic() - started),
                                              workers=1 if daily else WORKERS, metrics=metrics)
        observed.update(direct)
        received += extra_bytes
    received += periodic_bytes

    # An incomplete transfer invalidates the affected tables, never the entire source batch.
    # Do not let a stale cache entry supply evidence for an unattempted attachment.
    with closing(sqlite3.connect(cache)) as db:
        records = record_map(db)
    for seq, record in observed.items():
        if record["status"] != "COLLECTED":
            records[seq] = {"status": record["status"]}
        elif index[seq]["kind"] in ("pdf", "office", "image"):
            require(records.get(seq, {}).get("sha") == record["sha256"],
                    f"관측 해시와 표 검증 파일 불일치: {seq}")
    updated = []
    for row in drafts:
        item = inspect_annex(cache, row, records, hwp_tools, None)
        item["verification_evidence"] = {"observed_at": (daily.now() if daily else datetime.now(timezone.utc)).isoformat()}
        updated.append(item)
    prior_pass = {(item["source_key"], item["kind"], item["annex_key"]) for item in catalog
                  if item["status"] == "PASS" or item.get("verification_evidence", {}).get("previous_pass")}
    approvals = read_json(RELEASE_REGISTRY)
    for seq, record in observed.items():
        row = index[seq]
        previous_row = old_index.get(seq, {})
        prior = checks.get(seq, {}) | previous_row.get("verification", {})
        sample = (daily.metrics if daily else metrics or {}).get(seq, {})
        completed = sample.get("completed_at", after["captured_at"])
        row["verification"] = stamp_observation(row, record, after["file_sha256"], completed, prior)
        if sample.get("cached") and record["status"] == "COLLECTED":
            require(record["sha256"] == checks.get(seq, {}).get("sha256"), "Unbound cached bytes")
            for field in ("last_verified_at", "observed_at", "next_check_at"):
                row["verification"][field] = prior.get(field)
        if daily is not None and record["status"] == "COLLECTED":
            checked_at = daily.verified_at(seq)
            require(checked_at, "C03 missing verification time")
            proof = row["verification"]
            proof["last_verified_at"] = proof["observed_at"] = checked_at
            days = daily.periods[seq]
            proof["next_check_at"] = (datetime.fromisoformat(checked_at) + timedelta(days=days)).isoformat() if days else None
        if (row["delivery"] == "OFFICIAL_LINK" and previous_row.get("delivery") == "APPROVED_RELEASE"
                and record.get("sha256") == previous_row["release"]["member_sha256"]
                and release_link(approvals, seq, row) == previous_row["release"]):
            row.update(delivery="APPROVED_RELEASE", release=previous_row["release"])


    for item in updated:
        sources = [{"url": ref["url"], "sha256": ref.get("sha"), "status": ref["status"]}
                   for ref in item["sources"]]
        identity = [item["source_key"], item["source_version"], item["kind"], item["annex_key"], item["pointer"],
                    extractor, RULES_VERSION, sources]
        complete = bool(sources) and all(ref["status"] == "COLLECTED" and ref["sha256"] for ref in sources)
        if item["status"] == "PASS" and not complete:
            item.update(status="REVIEW", reason="INCOMPLETE_ATTACHMENT_EVIDENCE")
            item.pop("table", None)
        valid_key = sha256(encoded(identity)).hexdigest() if complete else None
        item["verification_evidence"].update({"source_version": item["source_version"],
            "extractor_sha256": extractor, "evidence_key": valid_key,
            "source_location": item["pointer"],
            "evidence_batch_sha256": after["file_sha256"], "rules_version": RULES_VERSION,
            "result": item["status"], "sources": sources})
        if item["status"] == "SOURCE_MISSING" and (item["original"] or {}).get("status") == "COLLECTED":
            item.update(status="REVIEW", type="GRAPHIC", reason="VERIFIED_IMAGE_ONLY")
            item["verification_evidence"]["result"] = "REVIEW"
        if item["status"] != "PASS":
            if (item["source_key"], item["kind"], item["annex_key"]) in prior_pass and sources:
                item["verification_evidence"]["previous_pass"] = True
            if sources and not item["original"]:
                item["original"] = {"url": sources[0]["url"], "kind": item["sources"][0]["kind"],
                                    "status": "REFERENCE_ONLY"}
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
    known = {seq: record for seq, record in checks.items() if seq in index}
    known.update({seq: row["verification"] for seq, row in index.items() if "verification" in row})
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
              "same_url_changes": byte_events,
              "periodic_checked": sum(row["status"] != "BUDGET_DEFERRED" and (not daily or seq not in daily.restored)
                                      for seq, row in periodic.items()),
              "periodic_deferred": periodic_deferred, "stale_validator_items": len(stale or [])}
    return coverage, dict(Counter(row["delivery"] for row in index.values())), report
