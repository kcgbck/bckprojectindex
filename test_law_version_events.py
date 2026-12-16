"""Stage 7 regression fixtures. Replacement bytes are supplied at the transport boundary."""
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import struct
import sys
from tempfile import TemporaryDirectory
import unittest
import zlib

from collect_law_attachments import Transfer, collect, initialize
from law_version_events import (
    appendix_events, attachment_events, compare_snapshots, digest, dump, load_document, manifest, node_events,
    raw_info, read_snapshot, table_events, version_states,
)

KST_DAY = date(2026, 12, 10)
OFFICIAL = "https://www.law.go.kr/LSW/flDownload.do?flSeq=152212337"


def article(n, text=None, old=None, **contents):
    return {"조문번호": str(n), "조문여부": "조문", "조문내용": f"제{n}조 {text or '시험 조문'}",
            **({"조문이동이전": old} if old else {}), **contents}


def appendix(n, title, text="비고 1", url=OFFICIAL):
    return {"별표키": f"{n:04d}00E", "별표번호": str(n), "별표구분": "별표", "별표제목": title,
            "별표내용": [text], "별표서식PDF파일링크": url}


def law(articles=(), appendices=(), version="0040262025121635916", effective="20251221", change="일부개정"):
    return {"법령": {"기본정보": {"법령ID": "004026", "법령명_한글": "검증 표본",
                             "시행일자": effective, "제개정구분": change},
                   "법령키": version, "조문": {"조문단위": list(articles)},
                   "별표": {"별표단위": list(appendices)}}}


def document(raw):
    return load_document("test-law", raw, "CURRENT_SNAPSHOT")


def snapshot(doc=None, day=KST_DAY):
    return {"as_of": day, "captured_at": day.isoformat(), "file_sha256": "example",
            "docs": {"test-law": doc} if doc else {}}


def png(red):
    def chunk(kind, data):
        value = kind + data
        return struct.pack(">I", len(data)) + value + struct.pack(">I", zlib.crc32(value))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes((0, red, 10, 12)))) + chunk(b"IEND", b""))


def confirmed(raw, flag=None, kind="CONFIRMED_NOTICE"):
    _, _, v = raw_info(raw)
    return v | {"current_flag": flag, "evidence": kind}


class LawVersionTests(unittest.TestCase):
    evidence = {}

    def record(self, events):
        self.evidence[self._testMethodName] = events

    def test_structured_article_nested_change(self):
        start = article(3, **{"항": {"항번호": "①", "항내용": "기준",
                                   "호": {"호번호": "1.", "호내용": "25만원",
                                          "목": {"목번호": "가.", "목내용": "10미터"}}}})
        end = deepcopy(start)
        end["항"]["항내용"] = "새 기준"
        end["항"]["호"]["호내용"] = "30만원"
        end["항"]["호"]["목"]["목내용"] = "20미터"
        events = node_events(document(law([start])), document(law([end])))
        self.assertEqual({(e["change_type"], e["location"]["path"][-2]) for e in events},
                         {("PROVISION_CHANGED", "항"), ("PROVISION_CHANGED", "호"), ("PROVISION_CHANGED", "목")})
        self.record(events)

    def test_article_add_remove_move(self):
        old = document(law([article(1), article(2), article(3), article(6, "기존값")]))
        new = document(law([article(2, "고친 조문"), article(4, old="000300"),
                            article(5), article(7, "변경값", old="000600")]))
        events = node_events(old, new)
        self.assertCountEqual([e["change_type"] for e in events],
                              ["ARTICLE_ADDED", "ARTICLE_REMOVED", "ARTICLE_CHANGED", "ARTICLE_MOVED", "ARTICLE_MOVED"])
        moves = {e["location"]["from"][-1]: e["content_changed"] for e in events if e["change_type"] == "ARTICLE_MOVED"}
        self.assertEqual(moves, {"3": False, "6": True})
        self.record(events)

    def test_order_only_keys_and_capture_time_have_no_legal_events(self):
        original = law([article(1, "10 미터\r\n두 번째 행", **{"조문변경여부": "N"})])
        modified = {"법령": dict(reversed(list(deepcopy(original["법령"]).items())))}
        changed = modified["법령"]["조문"]["조문단위"][0]
        changed["조문내용"] = changed["조문내용"].replace("\r\n", "\n")
        changed["조문변경여부"] = "Y"
        a = snapshot(document(original))
        b = snapshot(document(modified), date(2026, 12, 11))
        self.assertEqual(compare_snapshots(a, b), [])
        changed["조문내용"] = changed["조문내용"].replace("10 미터", "10 센티미터")
        self.assertEqual(compare_snapshots(a, snapshot(document(modified)))[0]["change_type"], "ARTICLE_CHANGED")
        self.record({"events_on_order_and_timestamp_only": 0, "unit_change": True})

    def test_array_order_is_preserved(self):
        a = document(law([article(1), article(2)]))
        b = document(law([article(2), article(1)]))
        events = compare_snapshots(snapshot(a), snapshot(b))
        self.assertEqual([e["change_type"] for e in events], ["BODY_ORDER_CHANGED"])
        self.record(events)

    def test_text_rule_unambiguous_article_and_incomplete_structure(self):
        info = {"행정규칙ID": "73104", "행정규칙일련번호": "2100000261918", "행정규칙명": "검증 규정",
                "시행일자": "20251221", "조문형식여부": "Y", "현행여부": "Y"}
        raw = {"AdmRulService": {"행정규칙기본정보": info, "조문내용": ["제1장 총칙", "제1조(목적) 원문"]}}
        after = deepcopy(raw)
        after["AdmRulService"]["조문내용"][1] = "제1조(목적) 변경"
        events = node_events(document(raw), document(after))
        self.assertEqual([e["change_type"] for e in events], ["ARTICLE_CHANGED"])
        after["AdmRulService"]["조문내용"].append("제1조(목적) 중복 형식")
        ambiguous = document(after)
        self.assertEqual(list(ambiguous["nodes"]), [("body",)])
        self.record({"article_events": events, "ambiguous_body_fallback": True})

    def test_ordinance_multiple_identical_numbers(self):
        raw = {"LawService": {"자치법규기본정보": {"자치법규ID": "1", "자치법규일련번호": "2",
                                               "자치법규명": "검증 조례", "시행일자": "20251221"},
                              "조문": {"조": [{"조문번호": ["000100", "000100"], "조내용": "제1조(목적) 검증"}]}}}
        self.assertEqual(list(document(raw)["nodes"]), [("article", "1")])
        raw["LawService"]["조문"]["조"][0]["조문번호"][1] = "000200"
        with self.assertRaises(ValueError):
            document(raw)
        self.record({"duplicate_alias_confirmed": True, "conflicting_alias_rejected": True})

    def test_appendix_add_remove_move_and_notes(self):
        a = document(law(appendices=[appendix(1, "이동"), appendix(2, "삭제"), appendix(3, "비고 변경")]))
        b = document(law(appendices=[appendix(4, "이동"), appendix(3, "비고 변경", "비고 2"), appendix(5, "신설")]))
        events = appendix_events(a, b)
        self.assertCountEqual([e["change_type"] for e in events],
                              ["APPENDIX_MOVED", "APPENDIX_REMOVED", "APPENDIX_CHANGED", "APPENDIX_ADDED"])
        self.assertFalse(any(e["change_type"].startswith("TABLE_") for e in events))
        self.record(events)

    def test_version_states_and_effective_repeal_boundary(self):
        v1 = confirmed(law(), "Y", "CURRENT_SNAPSHOT")
        v2 = confirmed(law(version="0040262026121535917", effective="20261215"), "N")
        v3 = confirmed(law(version="0040262026122035918", effective="20261220", change="폐지"), "N")
        phases = [(KST_DAY, ("CURRENT", "UPCOMING", "UPCOMING")),
                  (date(2026, 12, 15), ("HISTORICAL", "CURRENT", "UPCOMING")),
                  (date(2026, 12, 20), ("HISTORICAL", "HISTORICAL", "REPEALED"))]
        results = []
        for day, expected in phases:
            rows = version_states([v1, v2, v3], day)
            actual = tuple(v["status"] for v in rows)
            self.assertEqual(actual, expected)
            results.append({"as_of_kst": day.isoformat(), "version_states": [
                {"version": row["version"], "status": row["status"]} for row in rows]})
        new_law = confirmed(law(version="0040262026122035918", effective="20261220", change="폐지제정"))
        self.assertEqual(version_states([new_law], date(2026, 12, 20))[0]["status"], "CURRENT")
        self.record(results)

    def test_notices_manifest_and_unknown_evidence(self):
        raw_before = law()
        raw_future = law(version="0040262026121535917", effective="20261215")
        registry = {"test-law": {"source_key": "law:004026"}}
        with TemporaryDirectory() as temp:
            path = Path(temp) / "notices.json"
            dump(path, [{"raw_data": raw_future, "observed_on": KST_DAY.isoformat()}])
            a = manifest(snapshot(document(raw_before)), registry, notices=path)
            b = manifest(snapshot(document(raw_before)), registry, notices=path, as_of=date(2026, 12, 15))
        self.assertEqual([v["status"] for v in a["sources"][0]["versions"]], ["CURRENT", "UPCOMING"])
        self.assertEqual([v["status"] for v in b["sources"][0]["versions"]], ["HISTORICAL", "CURRENT"])
        unknown = confirmed(raw_future, None, "UNCERTAIN")
        self.assertEqual(version_states([unknown], KST_DAY)[0]["status"], "UNVERIFIED")
        self.record({"upcoming_activation": True, "unverified_excluded": True})

    def test_manifest_retains_same_version_at_distinct_effective_dates(self):
        registry = {"test-law": {"source_key": "law:004026"}}
        active = document(law())
        future = [confirmed(law(effective=effective)) for effective in ("20261215", "20261220")]
        result = manifest(snapshot(active), registry, future_records={"test-law": future})

        self.assertEqual(
            [(v["source_key"], v["version"], v["effective_date"], v["status"])
             for v in result["sources"][0]["versions"]],
            [("law:004026", active["version"]["version"], effective, status)
             for effective, status in (("2025-12-21", "CURRENT"),
                                       ("2026-12-15", "UPCOMING"), ("2026-12-20", "UPCOMING"))],
        )

    def test_manifest_rejects_conflicting_repeal_for_same_identity(self):
        registry = {"test-law": {"source_key": "law:004026"}}
        active = document(law())
        future = [
            confirmed(law(effective="20261215")),
            confirmed(law(effective="20261215", change="폐지")),
        ]
        with self.assertRaisesRegex(ValueError, "같은 버전의 상태 근거 충돌"):
            manifest(snapshot(active), registry, future_records={"test-law": future})

    def test_missing_and_past_are_not_inferred_repeal(self):
        active = document(law())
        self.assertEqual([e["change_type"] for e in compare_snapshots(snapshot(active), snapshot())], ["LAW_MISSING"])
        ended = confirmed(law(), "N", "HISTORICAL_RECORD")
        self.assertEqual(version_states([ended], KST_DAY)[0]["status"], "HISTORICAL")
        explicit = document(law(version="0040262026121035919", effective="20261210", change="폐지"))
        events = compare_snapshots(snapshot(active), snapshot(explicit))
        self.assertEqual(events[0]["change_type"], "LAW_REPEALED")
        self.record({"missing": "LAW_MISSING", "explicit_repeal": events[0]})

    def test_kst_boundary_in_snapshot(self):
        with TemporaryDirectory() as temp:
            p = Path(temp) / "fixture.json"
            dump(p, {"metadata": {"latestVersion": "2026-12-09T15:01:00Z"},
                     "data": [{"id": "test-law", "lastUpdated": "20300101", "raw_data": law()}]})
            valid = read_snapshot(p, {"test-law": {"source_key": "law:004026"}})
        self.assertEqual(valid["as_of"], KST_DAY)
        self.assertEqual(valid["docs"]["test-law"]["version"]["effective_date"], "2025-12-21")
        self.record({"as_of_kst": valid["as_of"].isoformat(), "ignored_lastUpdated": True})

    def test_verified_table_changes_and_unverified_coarse_fallback(self):
        f = {"source_key": "law:004026", "appendix_key": "001400E", "status": "PASS",
             "sources": [{"kind": k, "status": "COLLECTED", "sha": digest(k)} for k in ("pdf", "office")],
             "table": {"rows": 2, "cols": 2, "footnotes": [{"text_raw": "주: 10미터", "scope": "table"}],
                       "cells": [{"row": r, "col": c, "row_span": 1, "col_span": 1, "text_raw": text}
                                 for r, c, text in ((0, 0, "대상"), (0, 1, "금액"),
                                                    (1, 0, "A"), (1, 1, "20만원"))]}}
        changed = deepcopy(f)
        changed["table"]["cells"][3]["text_raw"] = "30만원"
        changed["table"]["footnotes"][0]["text_raw"] = "주: 20미터"
        changed["sources"][0]["sha"] = digest("updated")
        cell_events = table_events(f, changed)
        self.assertCountEqual([e["change_type"] for e in cell_events], ["TABLE_CELL_CHANGED", "TABLE_FOOTNOTE_CHANGED"])
        reordered = deepcopy(f)
        for cell in reordered["table"]["cells"]:
            cell["col"] = 1 - cell["col"]
        self.assertEqual([e["change_type"] for e in table_events(f, reordered)], ["TABLE_COLUMN_ORDER_CHANGED"])
        changed["status"] = "REVIEW"
        coarse = table_events(f, changed)
        self.assertEqual([e["change_type"] for e in coarse], ["APPENDIX_CHANGED"])
        self.record({"cell_and_footnote": cell_events, "column_order": table_events(f, reordered), "unverified": coarse})

    def test_same_url_replacement_with_history_and_failure(self):
        seq = "152212337"
        candidate = {"seq": seq, "url": OFFICIAL, "expected": ["IMAGE"], "refs": []}
        first, second = png(25), png(50)
        # The injected transport always receives the same public URL.
        requests = []
        def fetch(value, url, limit):
            requests.append(url)
            return Transfer("RECEIVED", value, len(value), 1)
        with sqlite3.connect(":memory:") as db:
            initialize(db, [candidate])
            def observation():
                row = db.execute("SELECT status,sha FROM items WHERE seq=?", (seq,)).fetchone()
                return {OFFICIAL: {"status": row[0], "sha256": row[1]}}
            collect(db, [candidate], fetch=lambda *a: fetch(first, *a), emit=lambda _: None)
            before = observation()
            collect(db, [candidate], recheck=True, fetch=lambda *a: fetch(second, *a), emit=lambda _: None)
            after = observation()
            events = attachment_events(before, after)
            collect(db, [candidate], recheck=True, fetch=lambda *a: fetch(second, *a), emit=lambda _: None)
            self.assertEqual(attachment_events(after, observation()), [])
            collect(db, [candidate], recheck=True,
                    fetch=lambda *_: Transfer("DOWNLOAD_FAILED", None, 0, 1), emit=lambda _: None)
            self.assertEqual(attachment_events(after, observation()), [])
            revisions = db.execute("SELECT sha FROM revisions WHERE seq=?", (seq,)).fetchall()
            self.assertEqual({s for s, in revisions}, {sha256(first).hexdigest(), sha256(second).hexdigest()})
            self.assertEqual(db.execute("SELECT count(*) FROM blobs").fetchone()[0], 2)
        self.assertEqual(requests, [OFFICIAL] * 3)
        self.assertEqual([e["change_type"] for e in events], ["ATTACHMENT_CHANGED"])
        self.record({"events": events, "history_hashes": [before[OFFICIAL]["sha256"], after[OFFICIAL]["sha256"]],
                     "identical_bytes_false_events": 0, "failed_fetch_false_events": 0,
                     "source": "CONTROLLED_TRANSPORT_FIXTURE"})


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--evidence":
        outcome = unittest.main(argv=[sys.argv[0], "-v"], exit=False).result
        if outcome.wasSuccessful():
            dump(Path(sys.argv[2]), {"tests_run": outcome.testsRun, "failures": len(outcome.failures),
                                    "errors": len(outcome.errors), "fixtures": LawVersionTests.evidence})
        raise SystemExit(not outcome.wasSuccessful())
    unittest.main()
