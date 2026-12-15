"""C03 fault injection. No official HTTP traffic or production data writes."""
from contextlib import closing
from datetime import datetime, timedelta
from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from urllib.error import URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from collect_law_attachments import official_sequence
from law_attachment_daily import KST, daily_ledger
from law_attachment_priority import build_report
from law_revision_refresh import LINK, receive_changed

NOW = datetime(2026, 12, 12, 23, tzinfo=KST)
PDF = b"%PDF-1.4\nfixture\n%%EOF"
PIN = "c9d79fe7c9c8fe68904085b06d9eb7da1e224bf05eb5f20628aec5fd2163cd4d"


class Fixture(HTTPSHandler):
    def __init__(self, responses=None, interrupt=None):
        super().__init__()
        self.calls = []
        self.responses = responses or {}
        self.interrupt = interrupt

    def https_open(self, request):
        seq = official_sequence(request.full_url)
        self.calls.append(seq)
        if len(self.calls) == self.interrupt:
            os._exit(73)  # Simulate loss of the worker after a committed reservation.
        status, headers, body = self.responses.pop(seq, (200, {}, PDF))
        msg = Message()
        for key, value in headers.items():
            msg[key] = value
        result = addinfourl(BytesIO(body), msg, request.full_url, status)
        result.msg = "C03 fixture"
        return result


def rows(count):
    return {str(i): {"url": LINK + str(i), "kind": "pdf", "owners": []} for i in range(count)}


def groups(index):
    return {"weekly": [], "monthly": [], "on_change": sorted(index)}


class DailyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        self.cache = Path(tmp.name) / "cache.db"
        self.now = NOW
        self.http = Fixture()
        self.index = rows(3)
        self.changed = dict.fromkeys(self.index, "revision")

    def open(self, init=False):
        return daily_ledger(self.path, initialize=init, clock=lambda: self.now, transport=self.http)

    def run_batch(self, daily):
        return daily.collect(self.cache, self.index, groups(self.index), self.changed)

    def test_published_proof_is_retained_for_related_annex_but_not_new_revision(self):
        self.index = rows(1)
        self.changed = {"0": "first revision"}
        with self.open(True) as daily:
            self.run_batch(daily)
            proof = {"last_verified_at": daily.verified_at("0"), "last_verified_sha256": sha256(PDF).hexdigest()}
            daily.db.execute("UPDATE work SET body=NULL")
            daily.db.commit()
        self.index["0"]["verification"] = proof
        self.now += timedelta(days=1)
        self.changed = {"0": "related annex"}
        with self.open() as daily:
            daily.collect(self.cache, self.index, groups(self.index), self.changed, fresh=set())
            self.assertEqual(daily.fetch(LINK + "0", 1000).detail, "Verified body unavailable")
            self.assertEqual(daily.report()["states"], {"DONE": 1})
            self.assertEqual(daily.sent, 0)
        with self.open() as daily:
            daily.collect(self.cache, self.index, groups(self.index), {"0": "new source revision"}, fresh={"0"})
            self.assertEqual(daily.report()["states"], {"DONE": 1})
            self.assertEqual(daily.sent, 1)

    def test_sheet_fallback_keeps_safe_connection_failure_detail(self):
        class FailedOrigin(Fixture):
            def https_open(self, request):
                raise URLError(TimeoutError("private diagnostic"))

        self.http = FailedOrigin()
        with self.open(True) as daily:
            daily.plan(self.index, groups(self.index), self.changed)
            result, _ = receive_changed(self.cache, self.index, ["0"], daily.fetch, workers=1)
        self.assertEqual(result["0"], {"status": "DOWNLOAD_FAILED", "failure_detail": "URLError/TimeoutError"})

    def test_missing_damaged_duplicate_bootstrap_or_concurrent_ledger_stops(self):
        with self.assertRaises(sqlite3.OperationalError), self.open():
            pass
        with self.open(True):
            with self.assertRaises(sqlite3.OperationalError), self.open():
                pass
        with self.assertRaises(FileExistsError), self.open(True):
            pass
        self.path.write_bytes(b"invalid ledger")
        with self.assertRaises(sqlite3.DatabaseError), self.open():
            pass
        self.assertEqual(self.http.calls, [])

    def test_pause_survives_restart_and_date_header(self):
        self.http.responses["0"] = (429, {"Retry-After": "3600"}, b"")
        with self.open(True) as daily:
            self.run_batch(daily)
            self.assertEqual(daily.report()["pause_reason"], "429")
        self.now += timedelta(minutes=35)
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 1)
        self.now += timedelta(minutes=26)
        self.http.responses["0"] = (503, {"Retry-After": "Sat, 12 Dec 2026 16:00:00 GMT"}, b"")
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.report()["pause_until"], "2026-12-13T01:00:00+09:00")
            self.assertEqual(daily.used(), 1)
        self.assertEqual(self.http.calls, ["0", "0"])

    def test_fallback_redirect_and_invalid_payload_share_the_cap(self):
        self.index = rows(100)
        self.changed = dict.fromkeys(list(self.index)[:94], "revision")
        self.http.responses["0"] = (302, {"Location": LINK.replace("www.", "") + "0"}, b"")
        self.http.responses["1"] = (200, {}, b"<html>")
        with self.open(True) as daily:
            observed, _, _ = self.run_batch(daily)
            self.assertEqual(observed["1"]["status"], "INVALID_FILE")
            self.assertEqual(daily.used(), 95)
            self.assertEqual(daily.fetch(LINK + "98", 100).payload, PDF)
            self.assertEqual(daily.fetch(LINK + "99", 100).status, "BUDGET_DEFERRED")
        self.now += timedelta(minutes=35)
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 96)
            self.assertEqual(daily.report()["by_category"], {"changed": 95, "fallback": 1})
        self.assertEqual(len(self.http.calls), 96)
        self.now += timedelta(minutes=25)
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 2)
        self.assertEqual(set(self.http.calls[-2:]), {"1", "99"})

    def test_prior_proof_preserved_and_cache_tamper_detected(self):
        self.index["0"]["verification"] = {"last_verified_at": NOW.isoformat(), "last_verified_sha256": "a"*64}
        self.http.responses["0"] = (403, {}, b"")
        with self.open(True) as daily:
            self.run_batch(daily)
            self.assertEqual(daily.db.execute("SELECT verified,digest FROM work WHERE seq='0'").fetchone(),
                             (NOW.isoformat(), "a"*64))
            self.assertEqual(daily.used(), 1)
        self.now += timedelta(days=1)
        with self.open() as daily:
            self.run_batch(daily)
            with daily.db:
                daily.db.execute("UPDATE work SET body=X'00' WHERE seq='0'")
        with self.open() as daily, self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.run_batch(daily)

    def test_regular_success_survives_before_assembly_and_rechecks_only_when_due(self):
        tiers = {"weekly": ["0"], "monthly": ["1"], "on_change": ["2"]}
        with self.open(True) as daily:
            daily.collect(self.cache, self.index, tiers, {})
            self.assertEqual(daily.used(), 2)
        with self.open() as daily:
            daily.collect(self.cache, self.index, tiers, {})
            self.assertEqual(daily.restored, {"0", "1"})
            self.assertEqual(daily.sent, 0)
        self.now += timedelta(days=7)
        with self.open() as daily:
            daily.collect(self.cache, self.index, tiers, {})
            self.assertEqual(daily.sent, 1)
            self.assertEqual(daily.restored, {"1"})

    def test_regular_checks_open_before_the_original_deadline(self):
        self.index = rows(2)
        tiers = {"weekly": ["0"], "monthly": ["1"], "on_change": []}
        self.index["0"]["verification"] = {"status": "COLLECTED",
            "last_verified_at": (NOW - timedelta(days=6)).isoformat(), "last_verified_sha256": "a"*64}
        with self.open(True) as daily:
            daily.collect(self.cache, self.index, tiers, {})
        self.assertEqual(self.http.calls, ["1", "0"])
        success = {"status": "COLLECTED", "last_verified_at": NOW.isoformat(), "last_verified_sha256": "b"*64}
        for row in self.index.values():
            row["verification"] = success
        self.now += timedelta(days=5)
        with self.open() as daily:
            daily.collect(self.cache, self.index, tiers, {})
            self.assertEqual(daily.sent, 0)
        self.now += timedelta(days=1)
        with self.open() as daily:
            daily.collect(self.cache, self.index, tiers, {})
            self.assertEqual(daily.sent, 1)
        self.assertEqual(self.http.calls, ["1", "0", "0"])

    def test_deadline_and_urgent_headroom_share_one_daily_cap(self):
        self.index = rows(110)
        daily_ids = ["0", "1"]
        changed_ids = sorted(set(self.index) - set(daily_ids))
        tiers = {"weekly": daily_ids, "monthly": [], "on_change": changed_ids}
        # File 0 is due today, file 1 can be checked a day early.
        with self.open(True) as daily:
            observed, _, _ = daily.collect(self.cache, self.index, tiers, dict.fromkeys(changed_ids, "revision"))
            self.assertEqual(self.http.calls[:11], ["0", *changed_ids[:9], "1"])
            self.assertEqual(daily.sent, 96)
            self.assertEqual(sum(row["status"] == "BUDGET_DEFERRED" for row in observed.values()), 14)
        self.now += timedelta(minutes=35)
        with self.open() as daily:
            daily.collect(self.cache, self.index, tiers, dict.fromkeys(changed_ids, "revision"))
            self.assertEqual(daily.sent, 0)
            self.assertEqual(daily.used(), 96)

    def test_unknown_reservation_is_held_then_retried_the_next_day(self):
        with self.open(True) as daily:
            daily.plan(self.index, groups(self.index), self.changed)
            from urllib.request import Request
            daily.https_request(Request(LINK + "0"))
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 3)
            self.assertEqual(self.http.calls, ["1", "2"])
        self.now += timedelta(hours=1)
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.report()["by_category"], {"retry": 1})
            self.assertEqual(self.http.calls, ["1", "2", "0"])

    def test_new_revision_and_midnight_in_same_worker(self):
        with self.open(True) as daily:
            self.run_batch(daily)
        self.changed["1"] = "new-version"
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 4)
            self.assertEqual(daily.restored, {"0", "2"})
        self.changed["2"] = "newer"
        with self.open() as daily:
            self.now += timedelta(hours=1)
            self.run_batch(daily)
            self.assertEqual(daily.used(), 4)
        with self.open() as daily:
            self.run_batch(daily)
            self.assertEqual(daily.used(), 1)


def exercise(root, snapshot, phase):
    # Real C02 IDs, owner relationships and assignment. Only the test clock, due dates,
    # change set and responses are synthetic. Never label this as source validation.
    plan = build_report(snapshot, PIN)["assignments"]
    tiers = {name: [row["attachment_id"] for row in group] for name, group in plan.items()}
    index = {row["attachment_id"]: dict(row, verification={}) for group in plan.values() for row in group}
    assert len(index) == 10613
    changed = dict.fromkeys(tiers["on_change"][:24], "injected-change")
    due_today = sorted(tiers["weekly"][::7] + tiers["monthly"][::30])
    first, second = due_today[:2]
    path = root / "daily.sqlite3"
    if phase == "inspect":
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("SELECT count(*) FROM requests").fetchone()[0] == 19
            successful = sorted(s for s, in db.execute("SELECT seq FROM work WHERE state='DONE'"))
            assert len(successful) == 16
            assert db.execute("SELECT count(*) FROM work WHERE state='RESERVED'").fetchone()[0] == 1
            assert db.execute("SELECT state FROM work WHERE seq=?", (second,)).fetchone()[0] == "FAILED"
        proof = {"injected": True, "charged": 19, "success": successful, "failed": second,
                 "sha256": sha256(path.read_bytes()).hexdigest()}
        (root / "proof.json").write_text(json.dumps(proof), encoding="utf8")
        print(json.dumps(proof))
        return
    start = phase == "interrupt"
    assert start or phase == "resume"
    if not start:
        proof = json.loads((root / "proof.json").read_bytes())
        assert proof["sha256"] == sha256(path.read_bytes()).hexdigest()
    http = Fixture({first: (302, {"Location": LINK.replace("www.", "") + first}, b""),
                    second: (500, {}, b"")} if start else {}, 19 if start else None)

    def response(request):
        seq = official_sequence(request.full_url)
        role = index[seq]["kind"]
        if seq not in http.responses and role == "image":
            http.responses[seq] = (200, {}, b"\xff\xd8\xfffixture\xff\xd9")
        if seq not in http.responses and role == "office":
            hwp = bytes.fromhex("d0cf11e0a1b11ae1") + "FileHeader".encode("utf-16le") + b"HWP Document File"
            http.responses[seq] = (200, {}, hwp.ljust(512, b"\0"))
        return send(request)

    send = http.https_open
    http.https_open = response
    when = NOW if start else NOW + timedelta(minutes=35)
    with daily_ledger(path, initialize=start, clock=lambda: when, transport=http) as daily:
        daily.collect(root.parent / "scratch.sqlite3", index, tiers, changed)
        assert not start, "Worker did not stop"
        report = daily.report()
        assert daily.used() == 96 and len(http.calls) == len(set(http.calls)) == 77
        assert not set(proof["success"]).intersection(http.calls)
        assert http.calls.count(second) == 1 and daily.verified_at(second)
        assert all(report["by_category"][key] > 0 for key in ("changed", "retry", "weekly", "monthly"))
        assert report["states"]["DONE"] == 93 and report["states"]["RESERVED"] == 1
        eligible_initial = sum(i % days <= 1 for name, days in (("weekly", 7), ("monthly", 30))
                               for i in range(len(tiers[name])))
        assert report["states"]["PENDING"] == eligible_initial + len(changed) - 94
        report.update(mock=True, duplicate_successes=0, recovered_retries=1, physical_excess=0)
        print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3])
