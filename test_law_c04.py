"""C04 regression tests using only isolated files and synthetic HTTP responses."""
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.request import Request

from collect_law_attachments import Transfer
from law_attachment_daily import daily_ledger
from law_attachment_priority import check_owners, classify
from law_release_package import encoded, read_json
from law_revision_impact import revision_impact
from law_revision_refresh import (LINK, current_attachments, observe_due, refresh, stamp_observation)
from law_version_events import load_document, material_events
from test_law_attachment_daily import Fixture, NOW


def shared_sources():
    rows = {}
    for number in ("1", "2"):
        annex = {"별표구분": "별표", "별표키": number, "별표제목": "시험",
                 "별표서식PDF파일링크": LINK + "10", "별표서식파일링크": LINK + "2" + number,
                 "별표서식이미지파일링크": LINK + "3" + number}
        raw = {"AdmRulService": {"행정규칙기본정보": {"행정규칙명": "시험", "행정규칙ID": number,
                "행정규칙일련번호": "9", "시행일자": "20260101"}, "별표": {"별표단위": annex}}}
        rows[number] = {"raw_data": raw, "title": "시험", "source_key": "admrul:" + number,
                        "source_version": "9"}
    docs = {k: load_document(k, row["raw_data"], "CURRENT_SNAPSHOT") for k, row in rows.items()}
    return rows, {"file_sha256": "c"*64, "captured_at": NOW.isoformat(), "docs": docs}


class AttachmentReplacementTests(TestCase):
    def test_shared_replacement_with_deferred_companions_removes_both_old_passes(self):
        import pymupdf
        with pymupdf.open() as pdf:
            pdf.new_page()
            body = pdf.tobytes()
        rows, snapshot = shared_sources()
        index = current_attachments({}, rows, rows, {}, snapshot["docs"], set())
        check_owners(index, rows.values())
        old = {"status": "COLLECTED", "sha256": "a"*64, "last_verified_at": (NOW-timedelta(days=7)).isoformat()}
        index["10"]["verification"] = old
        prior = []
        for n in rows:
            index["3"+n].update(delivery="OFFICIAL_PDF_ALTERNATIVE",
                                alternative_pdf={"attachment_id": "10", "url": LINK+"10"})
            index["2"+n]["verification"] = old
            prior.append({"source_key": "admrul:"+n, "kind": "별표", "annex_key": n, "sources": [],
                          "status": "PASS", "outputs": {"json": "obsolete.json"}})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            previous, output = root/"before", root/"after"
            previous.mkdir()
            output.mkdir()
            (previous/"catalog.json").write_bytes(encoded({"items": prior}))
            (previous/"obsolete.json").write_bytes(encoded({"table": {"cells": []}}))
            (previous/"attachments.json").write_bytes(encoded({"attachments": index}))
            original = (previous/"attachments.json").read_bytes()
            http = Fixture({"10": (200, {}, body)})
            with daily_ledger(root/"ledger", initialize=True, clock=lambda: NOW, transport=http) as daily:
                daily.live = True
                daily.limit = 1
                groups = {"weekly": ["10"], "monthly": [], "on_change": ["21", "22", "31", "32"]}
                seen, size, _ = daily.collect(root/"attachments.sqlite3", index, groups, {})
                impact, _ = revision_impact(rows, rows, snapshot, snapshot, {
                    "before": {LINK+"10": old}, "after": {LINK+"10": seen["10"]}})
                self.assertEqual(len(impact["affected_laws"]), 2)
                self.assertEqual(set(impact["revalidate_attachment_ids"]), set(index))
                _, _, report = refresh(previous, output, rows, snapshot, snapshot, impact, None,
                    root, fetch=daily.fetch, daily=daily, periodic=seen, periodic_bytes=size, extractor="e"*64)
                self.assertEqual(http.calls, ["10"])
            self.assertEqual(report["annexes_revalidated"], 2)
            self.assertEqual(report["results"], {"COLLECTED": 1, "BUDGET_DEFERRED": 4})
            self.assertEqual(report["same_url_changes"][0]["after"]["sha256"], sha256(body).hexdigest())
            self.assertEqual((previous/"attachments.json").read_bytes(), original)
            updated = read_json(output/"attachments.json")["attachments"]
            check_owners(updated, rows.values())
            wrong = dict(updated["21"]["owners"][0], annex_key="2")
            with self.assertRaisesRegex(ValueError, "Source references"):
                check_owners(updated | {"21": dict(updated["21"], owners=[wrong])}, rows.values())
            for seq in ("31", "32"):
                self.assertEqual(updated[seq]["delivery"], "OFFICIAL_LINK")
                self.assertNotIn("alternative_pdf", updated[seq])
            self.assertEqual(updated["21"]["verification"]["last_verified_at"], old["last_verified_at"])
            catalog = read_json(output/"catalog.json")["items"]
            self.assertEqual(len(catalog), 2)
            for row in catalog:
                self.assertEqual(row["status"], "REVIEW")
                self.assertNotIn("outputs", row)
                self.assertIsNone(row["verification_evidence"]["evidence_key"])
                self.assertEqual(row["original"]["url"], LINK+"10")
            self.assertFalse((output/"tables").exists())
            self.assertNotIn("obsolete.json", (output/"index.html").read_text(encoding="utf8"))
            self.assertEqual(set(classify(updated, catalog, set())[0]["weekly"]), set(index))
            events = material_events(snapshot, snapshot, previous, output, report)
            self.assertEqual({e["source_key"] for e in events if e["change_type"] == "ATTACHMENT_CHANGED"},
                             {"admrul:1", "admrul:2"})
            self.assertEqual(sum(e["change_type"] == "APPENDIX_VALIDATION_CHANGED" for e in events), 2)

    def test_html_corrupt_pdf_and_timeout_are_not_new_evidence(self):
        index = {"1": {"kind": "pdf", "url": LINK+"1", "owners": []}}
        old = {"last_verified_at": (NOW-timedelta(days=7)).isoformat(), "last_verified_sha256": "1"*64}
        with TemporaryDirectory() as folder:
            for payload in (b"<html>error", b"%PDF-1.7\ncorrupt\n%%EOF", None):
                response = Transfer("RECEIVED" if payload else "DOWNLOAD_FAILED", payload, len(payload or b""), 1)
                seen, _, _ = observe_due(Path(folder)/"cache", index, {"1"}, set(), NOW.isoformat(),
                                          lambda *_: response, validate=True)
                proof = stamp_observation(index["1"], seen["1"], "b"*64, NOW.isoformat(), old)
                self.assertEqual(proof["status"], "INVALID_FILE" if payload else "DOWNLOAD_FAILED")
                self.assertNotIn("sha256", proof)
                self.assertEqual(proof["last_verified_at"], old["last_verified_at"])
                self.assertEqual(proof["last_verified_sha256"], old["last_verified_sha256"])

    def test_held_and_due_items_remain_visible_at_zero_balance(self):
        tiers = {"weekly": ["1", "2"], "monthly": [], "on_change": []}
        index = {seq: {"kind": "pdf", "owners": [], "url": LINK+seq, "verification": {
            "last_verified_at": (NOW-timedelta(days=8)).isoformat()}} for seq in tiers["weekly"]}
        http = Fixture()
        with TemporaryDirectory() as folder:
            path = Path(folder)/"state"
            with daily_ledger(path, initialize=True, clock=lambda: NOW, transport=http) as first:
                first.plan(index, tiers, {})
                first.https_request(Request(LINK+"1"))
            with daily_ledger(path, clock=lambda: NOW, transport=http) as resumed:
                resumed.limit = 0
                seen, used, deferred = resumed.collect(Path(folder)/"cache", index, tiers, {})
                self.assertEqual((used, deferred, http.calls), (0, 2, []))
                self.assertEqual(seen["1"]["failure_detail"], "RESERVED")
                self.assertEqual(seen["2"]["status"], "BUDGET_DEFERRED")
