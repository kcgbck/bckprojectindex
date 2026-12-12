"""Replay a pinned snapshot with synthetic HTTP on an isolated runner, without publishing to GitHub."""
from collections import Counter
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pymupdf

from law_attachment_daily import daily_ledger
from law_live_publication import prepare_live
from law_publication import VALIDATION_REF, git, previous_pointer, publish, remote_commit, verify_public
from law_release_package import encoded, file_record, read_json, require
from law_revision_refresh import LINK
from test_law_attachment_daily import Fixture


PIN = "65c6c3dd435f76a0fd5cb7a17877e2642a712ae5"
MANIFEST = "c9d79fe7c9c8fe68904085b06d9eb7da1e224bf05eb5f20628aec5fd2163cd4d"
PDF, OFFICE = "156414309", "156414305"


def exercise_publication(folder, snapshot, previous, output, candidate, table):
    remote, client = folder / "temporary.git", folder / "writer"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(client)], check=True)
    require(git(client, "remote", "get-url", "--push", "origin").decode().strip().replace("\\", "/")
            == remote.as_posix(), "Unexpected publication destination")

    def send(source, manifest, parent, name):
        scratch = folder / name
        scratch.mkdir()
        return publish(client, source, manifest, parent, scratch, target=VALIDATION_REF)

    first = send(snapshot, previous, "empty", "initial")
    parent = first["commit"]
    pointer = git(client, "show", parent + ":latest.json")
    hook = remote / "hooks/pre-receive"
    hook.write_bytes(b"#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    try:
        send(output, candidate, parent, "reject")
    except subprocess.CalledProcessError as exc:
        require("push" in exc.cmd, "Unexpected error before push")
    else:
        raise AssertionError("Fault injection did not reject the push")
    head = remote_commit(client, VALIDATION_REF)
    require(head == parent and git(client, "show", head + ":latest.json") == pointer,
            "Failed publication moved the pointer")
    require(previous_pointer(client, head, VALIDATION_REF)["snapshot_id"] == previous["snapshot_id"],
            "Previous manifest failed verification")
    hook.write_bytes(b"#!/bin/sh\nexit 0\n")
    retry = send(output, candidate, parent, "retry")
    latest = previous_pointer(client, retry["commit"], VALIDATION_REF)
    require(latest["previous_commit"] == parent and latest["previous_snapshot_id"] == previous["snapshot_id"]
            and latest["snapshot_id"] == candidate["snapshot_id"], "Broken recovery chain")
    for path in table["outputs"].values():
        require(git(client, "show", parent + ":" + path) == (snapshot / path).read_bytes(),
                "Lost previous table output")
    require(git(client, "show", retry["commit"] + ":catalog.json") == (output / "catalog.json").read_bytes(),
            "Recovered catalog does not match candidate")
    return {"target": "runner-local bare Git", "rejected_push": True, "pointer_unchanged": True,
            "pointer_sha256": sha256(pointer).hexdigest(), "previous_snapshot": previous["snapshot_id"],
            "previous_table_files_verified": len(table["outputs"]), "retry": retry["result"],
            "recovered_snapshot": latest["snapshot_id"]}


def verify(snapshot, folder, commit):
    base = read_json(snapshot / "manifest.json")["base_commit"]
    batch_hash = file_record(snapshot / "laws_data.json")["sha256"]
    previous = verify_public(snapshot, base, batch_hash, MANIFEST, published=True)
    before = [row for row in read_json(snapshot / "catalog.json")["items"] if row["status"] == "PASS"]
    table, = [row for row in before if any(ref["url"] == LINK + PDF for ref in row["sources"])]
    prior_pdf, = [ref for ref in table["sources"] if ref["kind"] == "pdf"]
    batch, output = folder / "batch", folder / "candidate"
    batch.mkdir()
    shutil.copytree(snapshot / "laws_txt", batch / "laws_txt")
    fixture = read_json(snapshot / "laws_data.json")
    # Only the replay envelope has a synthetic clock. The 178 source bodies remain untouched.
    clock = datetime.fromisoformat(previous["captured_at"]) + timedelta(minutes=20)
    fixture["metadata"]["latestVersion"] = clock.isoformat()
    (batch / "laws_data.json").write_bytes(encoded(fixture))
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "C04 synthetic replacement")
        replacement = pdf.tobytes()
    http = Fixture({PDF: (200, {}, replacement), OFFICE: (200, {}, b"<html>error</html>")})
    index = read_json(snapshot / "attachments.json")["attachments"]
    # Isolate one due PDF. Its Office dependency must be discovered by the actual refresh path.
    groups = {"weekly": [PDF], "monthly": [], "on_change": sorted(index.keys() - {PDF})}
    with daily_ledger(folder / "ledger.db", initialize=True, clock=lambda: clock, transport=http) as daily:
        with patch("law_attachment_daily.classify", return_value=(groups, {})):
            result = prepare_live(batch, snapshot, output, commit, PIN, base, MANIFEST, daily=daily)
        require(http.calls == [PDF, OFFICE] and daily.used() == 2, "Incorrect dependency fetch or duplicate")
    candidate = verify_public(output, base, result["batch_sha256"], result["manifest_sha256"])
    after = read_json(output / "catalog.json")["items"]
    key = lambda r: (r["source_key"], r["kind"], r["annex_key"])
    changed, = [row for row in after if key(row) == key(table)]
    audit = result["revalidation"]
    event, = audit["same_url_changes"]
    require(event["official_url"] == prior_pdf["url"] and event["before"]["sha256"] == prior_pdf["sha"]
            and event["after"]["sha256"] == sha256(replacement).hexdigest()
            and audit["annexes_revalidated"] == 1, "Missing same-URL replacement")
    require(changed["status"] == "REVIEW" and changed["original"]["url"] == prior_pdf["url"]
            and changed["verification_evidence"]["evidence_key"] is None
            and "outputs" not in changed and all(not (output / p).exists() for p in table["outputs"].values()),
            "Unverified structure survived")
    page = (output / "index.html").read_text(encoding="utf8")
    require(prior_pdf["url"] in page and all(p not in page for p in table["outputs"].values()),
            "Missing official fallback or obsolete link")
    require(read_json(output / "run-status.json")["retry"][OFFICE] == "INVALID_FILE", "Lost failed companion")
    retained = [path for row in before if key(row) != key(table) for path in row["outputs"].values()]
    require(len(retained) == 279 and all((output / p).read_bytes() == (snapshot / p).read_bytes() for p in retained),
            "Unrelated table outputs changed")
    counts = Counter(e["change_type"] for e in read_json(output / "events.json")["events"])
    require(counts["ATTACHMENT_CHANGED"] == counts["APPENDIX_VALIDATION_CHANGED"] == 1, "Event mismatch")
    notebooks = len(list((output / "laws_consolidated").glob("*.txt")))
    require(candidate["coverage"]["laws"] == 178 and notebooks == 11 and len(before) == 94
            and candidate["coverage"]["table_status"]["PASS"] == 93, "Unexpected snapshot coverage")
    proof = exercise_publication(folder, snapshot, previous, output, candidate, table)
    verify_public(snapshot, base, batch_hash, MANIFEST, published=True)
    return {"commit": commit, "snapshot_commit": PIN, "mock_http": True, "laws": 178, "notebooks": notebooks,
            "annex": table["name"], "official_url": prior_pdf["url"], "old_sha256": prior_pdf["sha"],
            "new_sha256": event["after"]["sha256"], "status": changed["status"], "reason": changed["reason"],
            "prior_pass": 94, "remaining_pass": 93, "unchanged_files": len(retained), "events": counts,
            "retry_attachment": OFFICE, "publication": proof}


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        report = verify(Path(sys.argv[1]).resolve(), Path(folder).resolve(), sys.argv[2])
        data = encoded(report)
        Path(sys.argv[3]).write_bytes(data)
        print(data.decode("utf8"))
