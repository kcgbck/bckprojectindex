"""Guard reuse of annexes and official attachment evidence after a legal revision."""
from copy import deepcopy
from hashlib import sha256
import unittest

from law_revision_impact import revision_impact


VERSION = {"source_key": "eflaw:123", "version": "18", "effective_date": "2026-12-01"}
URL = "https://www.law.go.kr/LSW/flDownload.do?flSeq=100"
IMAGE = '<img id="100">'
KEY = ("별표", "000100")


def source(raw):
    return {"123": {"id": 123, "raw_data": raw}}


def snapshot(version=VERSION, annexes=None):
    return {"docs": {"123": {"version": version, "appendices": annexes or {}}}, "file_sha256": "a" * 64}


def doc(text, number="1"):
    return {"조문단위": [{"조문번호": number, "조문내용": text}]}


def received(payload):
    return {"status": "COLLECTED", "sha256": sha256(payload).hexdigest()}


class RevisionImpactTests(unittest.TestCase):
    def test_added_source_needs_no_previous_registry_row(self):
        empty = {"docs": {}, "file_sha256": "a" * 64}
        current = snapshot(annexes={KEY: {"links": {"pdf": [URL]}, "content": {}}})
        plan, refs = revision_impact({}, source(doc(URL)), empty, current)
        self.assertEqual(refs, {"100"})
        self.assertEqual(plan["revalidate_attachment_ids"], ["100"])
        self.assertIsNone(plan["affected_laws"][0]["before_version"])
        self.assertEqual(plan["affected_laws"][0]["annexes"][0]["reason"], "ADDED")

    def test_metadata_change_without_reference_drift_reuses_evidence(self):
        old = doc(IMAGE)
        new = deepcopy(old)
        new["captured"] = "new timestamp"
        plan, ids = revision_impact(source(old), source(new), snapshot(), snapshot())
        self.assertEqual(ids, {"100"})
        self.assertFalse(plan["requires_revalidation"])
        self.assertEqual(plan["byte_check"], {"scope": "NOT_CHECKED", "observations": 0})

    def test_same_id_and_raw_pointer_changed_legal_owner(self):
        plan, _ = revision_impact(source(doc(IMAGE, "1")), source(doc(IMAGE, "2")), snapshot(), snapshot())
        entry = plan["affected_laws"][0]["attachments"][0]
        self.assertEqual(entry["reasons"], ["REFERENCE_LOCATION_CHANGED"])
        self.assertEqual(entry["before"][0]["pointer"], entry["after"][0]["pointer"])
        self.assertEqual(entry["after"][0]["owners"], [["조문번호", "2"]])

    def test_same_id_moved_between_source_nodes(self):
        old = {"article1": IMAGE, "article2": ""}
        new = {"article1": "", "article2": IMAGE}
        plan, _ = revision_impact(source(old), source(new), snapshot(), snapshot())
        self.assertEqual(plan["revalidate_attachment_ids"], ["100"])
        entry = plan["affected_laws"][0]["attachments"][0]
        self.assertEqual((entry["before"][0]["pointer"], entry["after"][0]["pointer"]),
                         ("/article1", "/article2"))

    def test_same_image_moved_between_headings_inside_unstructured_notice(self):
        old = {"조문내용": f"제1조(목적){IMAGE}<br>제2조(금지구역)"}
        new = {"조문내용": f"제1조(목적)<br>제2조(금지구역){IMAGE}"}
        plan, _ = revision_impact(source(old), source(new), snapshot(), snapshot())
        entry = plan["affected_laws"][0]["attachments"][0]
        self.assertEqual(entry["reasons"], ["REFERENCE_LOCATION_CHANGED"])
        self.assertEqual(entry["before"][0]["owners"], [["조문번호", "1"]])
        self.assertEqual(entry["after"][0]["owners"], [["조문번호", "2"]])

    def test_version_changes_invalidate_only_laws_with_ancillary_material(self):
        next_version = VERSION | {"version": "19"}
        a = snapshot()
        b = snapshot(next_version)
        plan, _ = revision_impact(source(doc(IMAGE)), source(doc(IMAGE)), a, b)
        self.assertEqual(plan["affected_laws"][0]["attachments"][0]["reasons"], ["SOURCE_VERSION_CHANGED"])
        no_attachments, _ = revision_impact(source(doc("")), source(doc("")), a, b)
        self.assertFalse(no_attachments["requires_revalidation"])

    def test_annex_add_remove_and_same_link_definition_change(self):
        old = {**{KEY: {"links": {"pdf": [URL]}, "content": {"단위": "kg"}}},
               ("별지", "000200"): {"links": {}, "content": {}}}
        new = {**{KEY: {"links": {"pdf": [URL]}, "content": {"단위": "g"}}},
               ("별표", "000300"): {"links": {}, "content": {}}}
        plan, _ = revision_impact(source(doc(URL)), source(doc(URL)), snapshot(annexes=old), snapshot(annexes=new))
        reasons = {(row["kind"], row["annex_key"]): row["reason"] for row in plan["affected_laws"][0]["annexes"]}
        self.assertEqual(reasons, {KEY: "DEFINITION_CHANGED", ("별지", "000200"): "REMOVED", ("별표", "000300"): "ADDED"})
        self.assertEqual(plan["revalidate_attachment_ids"], ["100"])

    def test_same_url_byte_replacement_reports_hashes_and_linked_annex(self):
        old, new = received(b"prior file"), received(b"new file")
        observations = {"before": {URL: old}, "after": {URL: new}}
        ref = source(doc(URL))
        current = snapshot(annexes={KEY: {"links": {"pdf": [URL]}, "content": {}}})
        plan, _ = revision_impact(ref, ref, current, current, observations)
        change = plan["affected_laws"][0]
        self.assertEqual(change["attachments"][0]["reasons"], ["SAME_URL_BYTES_CHANGED"])
        self.assertEqual(change["attachments"][0]["sha256"], {"before": old["sha256"], "after": new["sha256"]})
        self.assertEqual(change["annexes"][0]["reason"], "ATTACHMENT_EVIDENCE_CHANGED")

    def test_failed_download_is_separate_from_byte_change(self):
        observations = {"before": {URL: received(b"prior file")}, "after": {URL: {"status": "MISSING"}}}
        ref = source(doc(URL))
        plan, _ = revision_impact(ref, ref, snapshot(), snapshot(), observations)
        change = plan["affected_laws"][0]["attachments"][0]
        self.assertEqual(change["reasons"], ["DOWNLOAD_UNVERIFIED"])
        self.assertNotIn("sha256", change)



if __name__ == "__main__":
    unittest.main()
