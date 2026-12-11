"""Independent geometry, version-bound originals and defensive-parser regressions."""
from copy import deepcopy
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile, ZipInfo

import pdfplumber
import pymupdf

from collect_law_attachments import detect_format
from law_future import prepare_future
from law_material_status import classify
from law_release_package import digest, encoded
from law_retained_originals import recover_member, release_members, retained_links
from law_version_events import manifest, same_version_events
from test_law_version_events import article, document, law, snapshot
from verify_law_table_samples import parse_office_xml
from verify_law_tables import compare_document, render_cards, render_table, verified_headers


def test_grid(page, top, cells):
    left, right, middle = 40, 280, 160
    for x in (left, middle, right):
        page.draw_line((x, top), (x, top + 60))
    for y in (top, top + 30, top + 60):
        page.draw_line((left, y), (right, y))
    for (row, column), item in cells.items():
        page.insert_text((left + 8 + column * 120, top + 20 + row * 30), item["text"])


def office_grid(amount):
    texts = ["Label", "Amount", "Current", amount]
    return {divmod(n, 2): {"text": v, "span": [1, 1]} for n, v in enumerate(texts)}


class MaterialTests(unittest.TestCase):
    def test_multi_table_geometry_text_and_between_table_context(self):
        expected = [office_grid("100 won"), office_grid("200 won")]
        with pymupdf.open() as raw:
            page = raw.new_page(width=320, height=360)
            page.insert_text((40, 40), "General rule")
            test_grid(page, 60, expected[0])
            page.insert_text((40, 148), "Second application")
            test_grid(page, 175, expected[1])
            page.insert_text((40, 265), "Amounts are per violation")
            data = raw.tobytes()
        contexts = ["General rule", "Second application", "Amounts are per violation"]
        with pdfplumber.open(BytesIO(data)) as extracted:
            report = compare_document({"inline": None}, extracted, expected, contexts)
            self.assertEqual(report["status"], "PASS", report)
            parts = report["table"]["parts"]
            self.assertEqual([part["table_id"] for part in parts], ["table-1", "table-2"])
            self.assertEqual([part["pdf_pages"] for part in parts], [[1], [1]])
            self.assertEqual(render_table(report["table"]).count("<table>"), 2)
            self.assertEqual(render_cards(report["table"]).count("<article>"), 2)
            for mutation in ("900 won", "200 kg", "200", "200 <script>"):
                bad = deepcopy(expected)
                bad[1][1, 1]["text"] = mutation
                self.assertEqual(compare_document({}, extracted, bad, contexts)["status"], "REVIEW")
            bad = deepcopy(expected)
            bad[1][1, 1]["span"] = [2, 1]
            self.assertEqual(compare_document({}, extracted, bad, contexts)["status"], "REVIEW")
            self.assertEqual(compare_document({}, extracted, expected, contexts[:-1] + ["Omitted condition"])["status"], "REVIEW")
            self.assertEqual(compare_document({}, extracted, list(reversed(expected)), contexts)["status"], "REVIEW")

    def test_header_hierarchy_needs_explicit_office_scope(self):
        office = {(0, 0): {"text": "Rate", "span": [1, 2], "header": True},
                  (1, 0): {"text": "First", "span": [1, 1], "header": True},
                  (1, 1): {"text": "Next", "span": [1, 1], "header": True},
                  (2, 0): {"text": "100", "span": [1, 1]}, (2, 1): {"text": "200", "span": [1, 1]}}
        self.assertEqual(verified_headers(office, 3, 2), (2, [["Rate", "First"], ["Rate", "Next"]]))
        office[1, 1].pop("header")
        self.assertEqual(verified_headers(office, 3, 2), (0, None))

    def test_form_map_and_deleted_are_excluded_from_tabular_denominator(self):
        row = {"name": "일반 표", "kind": "별표", "type": "REGULAR", "status": "PASS",
               "source_key": "law:1", "source_version": "11", "annex_key": "001", "pointer": "/1", "sources": []}
        originals = [row, row | {"name": "금지구역도"}, row | {"kind": "서식"}, row | {"type": "DELETED"}]
        report = classify(originals, {}, {})
        self.assertEqual(report["table_validation"], {"denominator": 1, "pass": 1})
        self.assertTrue(all(item["structure_status"] != "PASS" for item in report["materials"][1:]))

    def test_hwpx_rejects_traversals_links_and_xml_entities(self):
        def archive(entry):
            data = BytesIO()
            with ZipFile(data, "w") as zip_file:
                zip_file.writestr("mimetype", b"application/hwp+zip")
                zip_file.writestr("Contents/content.hpf", b"content")
                zip_file.writestr(entry, b"data")
            return data.getvalue()
        self.assertEqual(detect_format(archive("Contents/section0.xml")), "HWPX")
        self.assertIsNone(detect_format(archive("Contents/../section0.xml")))
        link = ZipInfo("Contents/section0.xml")
        link.external_attr = 0o120777 << 16
        self.assertIsNone(detect_format(archive(link)))
        with self.assertRaises(ValueError):
            parse_office_xml(b'<!DOCTYPE doc [<!ENTITY hidden "incorrect amount">]><doc>&hidden;</doc>')
        self.assertEqual(parse_office_xml(b"<doc>100 won</doc>").text, "100 won")

    def test_html_and_mobile_output_escape_untrusted_text(self):
        cells = [{"row": i, "col": 0, "row_span": 1, "col_span": 1, "text_raw": "<script>1</script>"}
                 for i in range(2)]
        model = {"rows": 2, "cells": cells}
        for html in (render_table(model), render_cards(model)):
            self.assertNotIn("<script>", html)
            self.assertIn("&lt;script&gt;", html)

    def test_offline_release_hash_tampering_and_scope(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            archive, checksum = root / "proof.zip", root / "proof.zip.sha256"
            data = b"%PDF-1.4\n100 won\n%%EOF\n"
            member = "attachments/1.pdf"
            with ZipFile(archive, "w") as pack:
                pack.writestr(member, data)
            blob = digest(archive.read_bytes())
            checksum.write_text(f"{blob}  {archive.name}\n", encoding="ascii")
            assets = {"zip_url": f"https://github.com/isolated/release/{archive.name}",
                      "sha256_url": f"https://github.com/isolated/release/{checksum.name}", "zip_sha256": blob}
            prototype = {"official_url": "https://www.law.go.kr/LSW/flDownload.do?flSeq=1", "source_key": "law:1",
                         "source_version": "1", "source_pointer": "/source", "zip_member": member,
                         "bytes": len(data), "sha256": digest(data)}
            registry = {"assets": assets, "files": {"1": prototype}}
            recovered = root / "recovered.pdf"
            recover_member(registry, archive, checksum, digest(data), recovered)
            self.assertEqual(recovered.read_bytes(), data)
            row = {"url": prototype["official_url"], "delivery": "APPROVED_RELEASE", "owners": [], "release": {}}
            with self.assertRaisesRegex(ValueError, "approval"):
                retained_links(registry, {"1": row}, root)
            with self.assertRaisesRegex(ValueError, "ZIP or checksum"):
                wrong = registry | {"assets": assets | {"zip_sha256": "f" * 64}}
                release_members(wrong, archive, checksum)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                wrong = registry | {"files": {"1": prototype | {"sha256": "f" * 64}}}
                release_members(wrong, archive, checksum)

    def test_future_notice_is_retained_on_next_batch_without_promoting_to_current(self):
        active_raw = law((article(1),))
        active = document(active_raw)
        registry = {"test-law": {"source_key": "law:004026"}}
        tomorrow = law((article(1, "예정 법문", 조문시행일자="20261228"),),
                       version="0040262026122200001", effective="20261222")
        day = date(2026, 12, 12)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old, first, second = [root / folder for folder in ("old", "first", "second")]
            for folder in (old, first, second):
                folder.mkdir()
            (old / "versions.json").write_bytes(encoded({"versions": []}))
            future = root / "future.json"
            future.write_bytes(encoded({"coverage": "NATIONAL_LAW_ONLY", "candidates": [
                {"raw_data": tomorrow, "observed_on": day.isoformat()}]}))
            captured, state = prepare_future(old, first, future, registry, {"test-law": active}, day)
            self.assertEqual(captured["test-law"][0]["individual_effective_dates"][0]["official_value"], "20261228")
            self.assertEqual([v["status"] for v in manifest(snapshot(active, day), registry,
                             future_records=captured)["sources"][0]["versions"]], ["CURRENT", "UPCOMING"])
            (first / "versions.json").write_bytes(encoded(state | {"versions": []}))
            later = date(2026, 12, 22)
            retained, state = prepare_future(first, second, None, registry, {"test-law": active}, later)
            self.assertEqual([v["status"] for v in manifest(snapshot(active, later), registry,
                             future_records=retained)["sources"][0]["versions"]], ["CURRENT", "UNVERIFIED"])
            self.assertEqual(state["retained_notices"][0]["freshness"], "RETAINED_OBSERVATION")
            corrected = document(law((article(1, "공식 정정"),)))
            self.assertEqual(same_version_events(snapshot(active), snapshot(corrected))[0]["change_type"],
                             "SAME_VERSION_CORRECTED")


if __name__ == "__main__":
    unittest.main()
