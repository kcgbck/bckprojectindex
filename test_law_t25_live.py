"""Validation date, schedule provenance and recovery gates for T25."""
from datetime import datetime
from unittest import TestCase

from law_t25_live import gate, phase_for, trial_passed


DAY = "2026-12-12"


def stamp(value):
    return datetime.fromisoformat(value)


class T25Gates(TestCase):
    def test_exact_schedule_and_kst_sole_approved_date(self):
        for event, cron, instant, phase in (
            ("workflow_dispatch", "", "2026-12-12T13:59:00+00:00", "preflight"),
            ("schedule", "0 14 12 12 *", "2026-12-12T14:00:01+00:00", "scheduled"),
            ("schedule", "35 14 12 12 *", "2026-12-12T14:35:02+00:00", "recover"),
        ):
            with self.subTest(phase=phase):
                self.assertEqual(phase_for(event, cron, stamp(instant), DAY), phase)
        for cron, instant in (("0 14 12 12 *", "2026-12-12T13:59:59+00:00"),
                              ("35 14 12 12 *", "2026-12-12T15:00:00+00:00"),
                              ("35 14 * * *", "2026-12-12T14:35:00+00:00")):
            with self.assertRaises(ValueError):
                phase_for("schedule", cron, stamp(instant), DAY)

    def test_recovery_uses_remaining_budget_with_a_successful_or_failed_primary(self):
        gate("scheduled", "preflight-done", 88, 10)
        gate("recover", "scheduled", 72, 0)
        gate("recover", "preflight-done", 88, 10)
        gate("recover", "scheduled-done", 72, 10)
        for preceding, budget, backlog in (("recover-done", 72, 5), ("scheduled-done", 0, 10),
                                             ("scheduled-done", 72, 0)):
            with self.assertRaises(ValueError):
                gate("recover", preceding, budget, backlog)

    def test_final_verdict_rejects_non_schedule_runs_or_reset_ledger(self):
        rows = []
        charged = 0
        for slot, phase in enumerate(("preflight", "scheduled", "recover")):
            charged += 8
            rows.append({
                "phase": phase, "event": "workflow_dispatch" if not slot else "schedule", "run_id": str(slot),
                "sources": 178, "notebooklm": 11, "prior_pointer_verified": True,
                "prior_data_commit": str(slot - 1), "data_commit": str(slot),
                "ledger_inherited": "stored" if slot else None, "inherited_checks": slot,
                "budget": {"day_kst": DAY, "requests": charged, "run_requests": 8, "states": {"DONE": slot + 1}},
            })
        self.assertTrue(trial_passed(rows))
        rows[-1]["event"] = "workflow_dispatch"
        self.assertFalse(trial_passed(rows))
        rows[-1]["event"] = "schedule"
        rows[-1]["budget"]["requests"] = 8
        self.assertFalse(trial_passed(rows))
