"""C05 checks for the evidence behind the status counters."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from law_attachment_daily import daily_ledger
from law_check_status import build_checks, future_dates, latest_state, rotation_backlog, scoped_future, table_dates
from law_release_package import encoded
from law_revision_refresh import LINK, stamp_observation
from law_version_events import attachment_events, same_version_events
from test_law_attachment_daily import Fixture, NOW, rows


def status():
    return {"checked_at": (NOW - timedelta(minutes=20)).isoformat(),
            "future": {"coverage": "NATIONAL_LAW_ONLY", "query": {
                "official_results_read": 0, "checked_at": (NOW - timedelta(minutes=15)).isoformat()}}}


def proof(days):
    return {"status": "COLLECTED", "last_verified_sha256": "a"*64, "sha256": "a"*64,
            "last_verified_at": (NOW - timedelta(days=days)).isoformat()}


def sample():
    index = rows(6)
    for seq in ("0", "1", "2"):
        index[seq]["owners"] = [{"source_key": "law:1", "kind": "별표", "annex_key": "01"}]
    for seq in ("3", "4"):
        index[seq].update(kind="image", owners=[{"kind": "본문"}])
    item = {"source_key": "law:1", "source_version": "8", "kind": "별표", "annex_key": "01",
            "name": "시험", "status": "PASS", "sources": [
                {"url": LINK+str(i), "status": "COLLECTED", "sha": "a"*64, "size": 100, "format": "PDF"}
                for i in range(3)],
            "verification_evidence": {"observed_at": (NOW-timedelta(minutes=1)).isoformat(),
                                      "evidence_key": "e"*64}}
    return index, [item]


class StatusTests(TestCase):
    def test_four_dates_and_failed_future_search_never_claim_a_success(self):
        index, catalog = sample()
        index["1"]["verification"] = proof(1)
        report = build_checks(status(), index, catalog, NOW, priority_keys=set())
        dates = [report["body_checked_at"], report["future"]["checked_at"],
                 report["attachments"]["1"]["hash_verified_at"], report["tables"][0]["last_pass_at"]]
        self.assertEqual(len(set(dates)), 4)
        self.assertNotIn(None, dates)
        self.assertEqual(report["future"]["unsupported"], ["admrul", "ordin"])
        self.assertEqual(scoped_future(report["future"], "law:1")["checked_at"], dates[1])
        for source in ("admrul:1", "ordin:1"):
            restricted = scoped_future(report["future"], source)
            self.assertEqual(restricted["coverage"], "UNSUPPORTED")
            self.assertIsNone(restricted["checked_at"])
            self.assertIsNone(restricted["last_success_at"])
        old = {"checks": report}
        for coverage in ("LOOKUP_FAILED", "NOT_RUN"):
            future = future_dates({"coverage": coverage}, old)
            self.assertIsNone(future["checked_at"])
            self.assertEqual(future["last_success_at"], dates[1])
        catalog[0].update(status="REVIEW", verification_evidence={"observed_at": NOW.isoformat()})
        item = table_dates(catalog, old)[0]
        self.assertEqual(item["checked_at"], NOW.isoformat())
        self.assertEqual(item["last_pass_at"], dates[3])
        catalog[0]["source_version"] = "9"
        self.assertIsNone(table_dates(catalog, old)[0]["last_pass_at"])

    def test_flags_cover_expired_failure_deferred_cold_and_link_only(self):
        index, catalog = sample()
        index["0"]["verification"] = stamp_observation(index["0"], {"status": "DOWNLOAD_FAILED"},
                                                        "b"*64, NOW.isoformat(), proof(8))
        index["1"]["verification"] = proof(7)
        index["2"]["verification"] = {"status": "BUDGET_DEFERRED"}
        index["3"]["verification"] = {"status": "PDF_ALTERNATIVE"}
        index["4"]["verification"] = proof(31)
        index["5"]["verification"] = proof(90)
        report = build_checks(status(), index, catalog, NOW, priority_keys=set(),
                              first_due={"2": NOW-timedelta(days=1)})
        weekly, monthly, other = report["groups"].values()
        self.assertEqual([weekly[k] for k in ("total","unknown","due","overdue","failed","deferred")],
                         [3, 1, 3, 2, 1, 1])
        self.assertEqual((monthly["unknown"], monthly["overdue"], other["overdue"]), (1, 1, 0))
        self.assertEqual((weekly["budget_deferred"], weekly["rotation_waiting"]), (1, 0))
        first = report["attachments"]["0"]
        self.assertEqual(first["hash_verified_at"], proof(8)["last_verified_at"])
        self.assertEqual(first["observed_at"], NOW.isoformat())
        self.assertEqual(first["sha256"], "a"*64)
        self.assertIsNone(report["attachments"]["3"]["hash_verified_at"])
        self.assertIsNone(report["attachments"]["5"]["due_at"])
        self.assertIsNone(other["requests"])

    def test_daily_redirect_retry_cache_and_zero_balance(self):
        index, catalog = sample()
        groups = {"weekly": ["0","1","2"], "monthly": ["3","4"], "on_change": ["5"]}
        index["0"]["verification"] = proof(8)
        index["1"]["verification"] = proof(8)
        index["2"]["verification"] = proof(8)
        http = Fixture({"0": (302, {"Location": LINK.replace("www.", "")+"0"}, b""),
                        "1": (500, {}, b"")})
        with TemporaryDirectory() as directory:
            path = Path(directory)/"checks"
            for run in (1, 2):
                with daily_ledger(path, initialize=run==1, clock=lambda: NOW, transport=http) as daily:
                    daily.limit = 3 if run == 1 else 1
                    observed, received, _ = daily.collect(Path(directory)/f"cache{run}", index, groups,
                                                          {"0":"event","1":"event"})
                    current = dict(index)
                    for seq, record in observed.items():
                        stamped = stamp_observation(index[seq], record, "c"*64, NOW.isoformat(),
                                                    index[seq].get("verification", {}))
                        current[seq] = index[seq] | {"verification": stamped}
                    summary = build_checks(status(), current, catalog, NOW, metrics=daily.metrics,
                                           restored=daily.restored, first_due=daily.first_due, priority_keys=set())
                    weekly = summary["groups"]["weekly"]
                    self.assertEqual(sum(r["received_bytes"] for r in summary["groups"].values()), received)
                    self.assertEqual(sum(r["requests"] for r in summary["groups"].values()), daily.sent)
                    if run == 1:
                        self.assertEqual((weekly["requests"],weekly["failed"],weekly["deferred"]), (3,1,1))
                    else:
                        self.assertEqual((weekly["requests"],weekly["failed"],weekly["cached"]), (1,0,1))
                    self.assertEqual(weekly["fresh_success"], 1)
        self.assertEqual(http.calls, ["0","0","1","1"])

    def test_status_only_precedence_and_missing_evidence(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"run-status.json").write_bytes(encoded(status()))
            latest = status() | {"checked_at": NOW.isoformat()}
            (root/"status.json").write_bytes(encoded(latest))
            self.assertEqual(latest_state(root), latest)
        index, catalog = sample()
        catalog[0].pop("verification_evidence")
        report = build_checks(status(), index, catalog, NOW, priority_keys=set())
        self.assertIsNone(report["tables"][0]["checked_at"])
        index["1"]["verification"] = {"last_verified_at": NOW.isoformat()}
        with self.assertRaisesRegex(ValueError, "Missing hash"):
            build_checks(status(), index, catalog, NOW, priority_keys=set())

    def test_change_correction_and_unchanged_replay(self):
        def doc(digest):
            return {"docs": {"1": {"version": {"source_key": "law:1", "version": "1",
                "effective_date": "2026-01-01", "legacy_id": "1", "title": "시험법",
                "official_url": "https://www.law.go.kr/", "normalized_source_sha256": digest}}}}
        def observed(digest):
            return {LINK+"1": {"status":"COLLECTED", "sha256":digest}}
        sequence = ["a"*64, "b"*64, "b"*64, "c"*64]
        for a,b in zip(sequence, sequence[1:]):
            self.assertEqual(len(same_version_events(doc(a), doc(b))), int(a!=b))
            self.assertEqual(len(attachment_events(observed(a), observed(b))), int(a!=b))

    def test_unattributed_rotation_is_not_assigned_on_count_mismatch(self):
        index, catalog = sample()
        state = status() | {"periodic_deferred": 5, "periodic_checked": 1, "checked_batch_sha256": "c"*64}
        index["0"]["verification"] = proof(1) | {"observation_batch_sha256": "c"*64}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            audit = {"results": {"COLLECTED": 1}, "periodic_deferred": 5, "retried": []}
            (root/"revision-impact.json").write_bytes(encoded({"verification": audit}))
            waiting = rotation_backlog(root, state, index)
            self.assertEqual(waiting, set(index)-{"0"})
            details = build_checks(state, index, catalog, NOW, priority_keys=set(), prior_waiting=waiting)
            self.assertEqual(details["unassigned_deferred"], 0)
            self.assertEqual(details["groups"]["weekly"]["rotation_waiting"], 2)
            self.assertEqual(details["groups"]["weekly"]["budget_deferred"], 0)
            index["1"]["verification"] = {"next_check_at": (NOW+timedelta(days=7)).isoformat()}
            self.assertFalse(rotation_backlog(root, state, index))
            self.assertEqual(build_checks(state, index, catalog, NOW, priority_keys=set())["unassigned_deferred"], 5)
