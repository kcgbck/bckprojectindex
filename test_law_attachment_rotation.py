from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from urllib.request import Request

from law_attachment_rotation import RequestBudget, RequestDeferred, capacity, targets


NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
LINK = "https://www.law.go.kr/LSW/flDownload.do?flSeq="


class RotationTests(TestCase):
    def test_capacity_does_not_equate_one_slot_with_a_day(self):
        result = capacity({7: 5594, 30: 5019})
        self.assertEqual(result["minimum_average_daily_checks"], 967)
        self.assertEqual(result["balanced_daily_peak_checks"], 968)
        self.assertEqual(result["balanced_slots_per_day"], 11)
        self.assertGreater(result["minimum_shortfall_over_cycle"], 0)
        self.assertEqual(capacity({7: 5594, 30: 5019}, 11)["minimum_shortfall_over_cycle"], 0)

    def test_cold_rotation_reserves_both_tiers_and_prefers_earliest_in_tier(self):
        index = {str(i): {"kind": "pdf" if i < 5594 else "other", "owners": []}
                 for i in range(10613)}
        first, stats = targets(index, set(index), NOW, 96)
        self.assertEqual((stats[7]["selected"], stats[30]["selected"]), (79, 17))
        self.assertEqual(len(first), len(set(first)))
        self.assertEqual(stats[30]["unknown_age"], 5019)
        self.assertIn(stats[30]["eligible_now"], (167, 168))
        self.assertIn(stats[7]["eligible_now"], (799, 800))
        for seq in index:
            index[seq]["verification"] = {"next_check_at": (NOW + timedelta(days=2)).isoformat(),
                                            "last_verified_at": (NOW - timedelta(days=40)).isoformat()}
        for seq, days in (("1", 2), ("2", 3), ("5594", 1)):
            index[seq]["verification"]["next_check_at"] = (NOW - timedelta(days=days)).isoformat()
        chosen, stats = targets(index, set(index), NOW, 2)
        self.assertEqual(chosen, ["2", "5594"])
        self.assertEqual(stats[7]["overdue_verified"], 5594)

    def test_idle_tier_lends_its_slots(self):
        index = {"0": {"kind": "pdf", "owners": [], "verification": {"next_check_at": (NOW + timedelta(days=1)).isoformat()}}}
        index.update({str(i): {"kind": "other", "owners": [], "verification": {
            "next_check_at": (NOW - timedelta(days=1)).isoformat()}} for i in range(1, 101)})
        chosen, stats = targets(index, set(index), NOW, 96)
        self.assertEqual((len(chosen), stats[7]["selected"], stats[30]["selected"]), (96, 0, 96))

    def test_budget_counts_redirects_and_does_not_follow_throttle(self):
        a, b = Request(LINK + "1"), Request(LINK + "2")
        meter = RequestBudget(2, spacing=0)
        meter.https_request(a)
        meter.https_request(a)
        with self.assertRaises(RequestDeferred):
            meter.https_request(b)
        self.assertEqual(meter.requests, {"1": 2})
        meter = RequestBudget(96, spacing=0)
        meter.https_request(a)
        response = SimpleNamespace(code=429, headers={"Retry-After": "90"})
        self.assertIs(meter.https_response(a, response), response)
        with self.assertRaises(RequestDeferred):
            meter.https_request(b)
        self.assertEqual((meter.stop_status, meter.retry_after), (429, 90))
