"""Replay a same-URL replacement and the subsequent retry against a pinned public snapshot."""
from datetime import datetime, timedelta
import argparse
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

import pymupdf

from collect_law_attachments import Transfer, official_sequence
from law_live_publication import prepare_live
from law_release_package import digest, encoded, file_record, read_json

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--predecessor", required=True, type=Path)
parser.add_argument("--approved-source-cache", required=True, type=Path)
parser.add_argument("--hwp-tools", required=True, type=Path)
args = parser.parse_args()
prior = args.predecessor
hwp = args.hwp_tools
manifest = read_json(prior / "manifest.json")
commit = "b63ee3f0d0f26b19c2ec42a06872e7ea7f157ac4"
subject = ("law:014619", "000300E")
item = next(x for x in read_json(prior / "catalog.json")["items"] if (x["source_key"], x["annex_key"]) == subject)
refs = {ref["url"]: ref for ref in item["sources"] if ref["status"] == "COLLECTED" and ref["kind"] in ("pdf", "office")}
pdf_url = next(url for url, ref in refs.items() if ref["kind"] == "pdf")
aliases = {seq for seq, row in read_json(prior / "attachments.json")["attachments"].items()
           if row.get("alternative_pdf", {}).get("attachment_id") == official_sequence(pdf_url)}
assert aliases

with sqlite3.connect(args.approved_source_cache.resolve().as_uri() + "?mode=ro", uri=True) as database:
    original = {url: database.execute("SELECT content FROM blobs WHERE sha=?", (ref["sha"],)).fetchone()[0]
                for url, ref in refs.items()}
with pymupdf.open() as pdf:
    pdf.new_page().insert_text((50, 50), "Independent fixture: changed attachment text")
    replacement = pdf.tobytes()
assert digest(replacement) != digest(original[pdf_url])
assert all(digest(raw) == refs[url]["sha"] for url, raw in original.items())


def received(body):
    return Transfer("RECEIVED", body, len(body), 1, "")


def fetch_first(url, _):
    if url == pdf_url:
        return received(replacement)
    if url in original:
        return received(original[url])
    return Transfer("DOWNLOAD_FAILED", None, 0, 1, "injected timeout")


with TemporaryDirectory() as folder:
    work = Path(folder)
    batch = work / "fresh"
    batch.mkdir()
    shutil.copytree(prior / "laws_txt", batch / "laws_txt")
    body = read_json(prior / "laws_data.json")
    when = datetime.fromisoformat(body["metadata"]["latestVersion"])
    first = work / "first"
    body["metadata"]["latestVersion"] = (when + timedelta(hours=1)).isoformat()
    (batch / "laws_data.json").write_bytes(encoded(body))
    event = {"before": {pdf_url: {"status": "COLLECTED", "sha256": digest(original[pdf_url])}},
             "after": {pdf_url: {"status": "COLLECTED", "sha256": digest(replacement)}}}
    report = prepare_live(batch, prior, first, manifest["collection_commit"], commit, manifest["base_commit"],
                          file_record(prior / "manifest.json")["sha256"], observations=event, fetch=fetch_first, hwp_tools=hwp)
    assert not report["law_changes"]
    assert report["future"] == {"coverage": "NOT_RUN", "query": None, "upcoming": 0}
    assert read_json(first / "run-status.json")["future"] == report["future"]
    observed = read_json(first / "events.json")["events"]
    assert any(row["change_type"] == "ATTACHMENT_CHANGED" and row["after"]["sha256"] == digest(replacement) for row in observed)
    changed = next(row for row in read_json(first / "catalog.json")["items"]
                   if (row["source_key"], row["annex_key"]) == subject)
    assert changed["status"] != "PASS" and not (first / item["outputs"]["json"]).exists()
    assert (prior / item["outputs"]["json"]).is_file()
    attached = read_json(first / "attachments.json")["attachments"]
    assert all("alternative_pdf" not in attached[seq] for seq in aliases)
    assert all(attached[seq]["verification"]["status"] == "DOWNLOAD_FAILED" for seq in aliases)

    (first / "latest.json").write_bytes(encoded({"schema_version": 1, "snapshot_id": report["snapshot_id"],
                                                  "manifest_sha256": report["manifest_sha256"]}))
    body["metadata"]["latestVersion"] = (when + timedelta(hours=2)).isoformat()
    (batch / "laws_data.json").write_bytes(encoded(body))
    second = work / "second"
    def fetch_retry(url, limit):
        return received(original[url]) if url in original else received(b"GIF89a12345678;")
    recovered = prepare_live(batch, first, second, manifest["collection_commit"], "c" * 40, manifest["base_commit"],
                             report["manifest_sha256"], fetch=fetch_retry, observation_limit=0, hwp_tools=hwp)
    assert (second / item["outputs"]["json"]).is_file()
    assert aliases <= set(recovered["revalidation"]["retried"])
    print("Unchanged official JSON, PDF replacement, alias failure, removed PASS, retained baseline and successful retry")
