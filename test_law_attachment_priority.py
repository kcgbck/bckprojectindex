"""Regression tests for the isolated C02 priority report."""
from unittest import TestCase

from law_attachment_priority import annex_key, check_owners, classify, file_plan, unique_fields


LINK = "https://www.law.go.kr/LSW/flDownload.do?flSeq="


def annex(key, seq, name="별표", status="REVIEW"):
    return {"source_key": "law:001", "kind": "별표", "annex_key": key, "name": name,
            "status": status, "sources": [{"url": LINK + seq}]}


def attachment(*owners):
    return {"owners": list(owners), "kind": "pdf", "url": LINK + "1", "delivery": "OFFICIAL_LINK"}


class PriorityTests(TestCase):
    def test_shared_file_takes_highest_priority_and_keeps_all_reasons(self):
        first = annex("a", "1", "안전 검사 기준")
        other = annex("b", "1", "과태료", "PASS")
        groups, reasons = classify({"1": attachment(first, other)}, [first, other], set())
        self.assertEqual(groups, {"weekly": ["1"], "monthly": [], "on_change": []})
        self.assertEqual(reasons["1"], {"SAFETY_TOPIC", "REGULATORY_TOPIC", "STRUCTURED_PASS"})

    def test_priority_identity_survives_replacement_and_title_miss(self):
        prior = annex("a", "1")
        current = annex("a", "2", "포획ㆍ채취 금지 기간ㆍ구역 및 수심")
        row = attachment(current)
        row["url"] = LINK + "2"
        groups, reasons = classify({"2": row}, [current], {annex_key(prior)})
        self.assertEqual(groups["weekly"], ["2"])
        self.assertEqual(reasons["2"], {"PRIORITY_SAMPLE"})
        with self.assertRaises(ValueError):
            classify({}, [], {annex_key(prior)})

    def test_missing_owner_wrong_source_and_duplicate_key_fail_closed(self):
        owner = {"source_key": "law:001", "source_version": "2", "pointer": "/ref"}
        sources = [{**owner, "raw_data": {"ref": LINK + "1"}}]
        self.assertEqual(check_owners({"1": attachment(owner)}, sources), 1)
        for index in ({}, {"1": attachment(owner, owner)}, {"1": attachment(dict(owner, source_version="1"))}):
            with self.assertRaises(ValueError):
                check_owners(index, sources)
        with self.assertRaises(ValueError):
            unique_fields([("1", True), ("1", False)])

    def test_unobserved_alternative_keeps_unknown_time_and_body_image_is_monthly(self):
        row = dict(attachment({"kind": "본문"}), kind="image", delivery="OFFICIAL_PDF_ALTERNATIVE",
                   verification={"status": "PDF_ALTERNATIVE"})
        groups, reasons = classify({"1": row}, [], set())
        self.assertEqual(groups["monthly"], ["1"])
        plan = file_plan("1", row, 30, reasons["1"])
        self.assertIsNone(plan["last_verified_at"])
        self.assertIsNone(plan["proposed_due_at"])

    def test_ordinary_form_and_prior_failure_do_not_gain_new_verification(self):
        item = annex("a", "1", "일반신청서")
        row = attachment(item)
        groups, reasons = classify({"1": row}, [item], set())
        self.assertEqual(groups["on_change"], ["1"])
        row["verification"] = {"last_verified_at": "2026-12-01T23:00:00+09:00",
                               "last_verified_sha256": "a" * 64, "status": "DOWNLOAD_FAILED"}
        plan = file_plan("1", row, 7, reasons["1"])
        self.assertEqual(plan["proposed_due_at"], "2026-12-08T23:00:00+09:00")
        self.assertEqual(plan["observation_status"], "DOWNLOAD_FAILED")
