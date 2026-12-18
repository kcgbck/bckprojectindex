from contextlib import nullcontext
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from verification import law_attachment_carry as carry
from verification import law_scheduler_e2e as scheduler
from verification.carry_trial import readback_carry


class CarryRunLookupTests(unittest.TestCase):
    def run_record(self):
        return {"id": 99, "path": ".github/workflows/update.yml", "head_branch": scheduler.BRANCH,
                "head_sha": "a" * 40, "event": "workflow_dispatch", "run_attempt": 1,
                "display_title": f"V2 validation / publish-live-v2 / {carry.AUDIT}",
                "status": "completed", "conclusion": "failure", "html_url": "fixture"}

    def test_lookup_checks_the_workflow_and_audit(self):
        row = self.run_record()
        with patch.object(scheduler, "api", return_value=row) as api:
            self.assertEqual(scheduler.carry_run_status(99), row)
            api.assert_called_once_with("actions/runs/99")
            row["display_title"] = "Another run"
            with self.assertRaisesRegex(ValueError, "Unexpected previous attachment trial"):
                scheduler.carry_run_status(99)

    def test_readback_excludes_midnight_run_with_same_audit(self):
        row = self.run_record()
        old = row | {"id": 98, "created_at": "2026-12-19T00:10:44+09:00"}
        retry = row | {"id": 100, "created_at": "2026-12-19T06:10:00Z"}
        with patch.object(readback_carry, "api", return_value=[{"workflow_runs": [old, retry]}]) as api:
            self.assertEqual(readback_carry.run_status(row["head_sha"])["id"], 100)
            query = parse_qs(urlsplit(api.call_args.args[0]).query)
            self.assertEqual(query["created"], [">=2026-12-19T06:10:00Z"])


class CarryOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.seed_commit = "a" * 40
        self.prior = {"run": 99, "previous": carry.PREVIOUS, "inherited": self.seed_commit}
        self.observed = datetime(2026, 12, 16, 7, tzinfo=carry.KST)
        observed = self.observed
        self.clock = lambda: datetime(2026, 12, 19, 15, 10, tzinfo=carry.KST)
        self.rows = {
            "control": [[1, "2026-12-16", None, None]],
            "requests": [["2026-12-16", slot, str(slot), "reconstructed", observed.isoformat()]
                         for slot in range(1, 97)],
            "work": [["1", "identity", "monthly", "DONE", observed.isoformat(), observed.isoformat(), "digest"]],
        }
        self.seed = {"day": "2026-12-16", "phase": "carry-seeded", "grant": None, "rows": self.rows}
        self.daily = Mock(db=MagicMock())
        self.state = SimpleNamespace(phase="carry-running", commit="b" * 40, receipts=[self.prior.copy()],
                                     loaded=self.seed | {"day": "2026-12-19",
                                                         "rows": self.rows | {"requests": []}}, save=Mock())
        self.status = Mock(return_value={"id": 99, "status": "completed", "conclusion": "failure"})
        for binding, value in (
            ("carry_evidence", (None, None, observed)), ("seed_rows", self.rows),
            ("remote_commit", self.state.commit), ("durable_daily", nullcontext((self.daily, self.state))),
            ("git", json.dumps(self.seed).encode()),
        ):
            self.enterContext(patch.object(carry, binding, return_value=value))

    def enter_ledger(self, run=100):
        with carry.resumed_ledger(Path("."), Path("previous"), run, clock=self.clock, lookup_run=self.status):
            pass

    def test_failed_run_without_new_requests_can_be_replaced(self):
        self.enter_ledger()
        self.status.assert_called_once_with(99)
        self.assertEqual(self.state.receipts, [self.prior, self.prior | {"run": 100, "replaces_failed_run": 99}])
        self.daily.db.executemany.assert_called_once_with(
            "INSERT INTO requests VALUES(?,?,?,?,?)", self.rows["requests"])
        self.state.save.assert_called_once_with(self.daily)

    def test_refuses_unverified_active_or_successful_run(self):
        for response in ({"id": 99, "status": "in_progress", "conclusion": None},
                         {"id": 99, "status": "completed", "conclusion": "success"},
                         {"id": 99, "status": "completed", "conclusion": "cancelled"},
                         {"id": 42, "status": "completed", "conclusion": "failure"}, {}):
            with self.subTest(response=response):
                self.status.return_value = response
                with self.assertRaisesRegex(ValueError, "not confirmed"):
                    self.enter_ledger()
        self.status.side_effect = subprocess.TimeoutExpired("fixture", 30)
        with self.assertRaisesRegex(ValueError, "Could not verify"):
            self.enter_ledger()
        self.assertEqual(self.state.receipts, [self.prior])
        self.state.save.assert_not_called()

    def test_refuses_requests_open_grant_changed_work_and_same_run(self):
        original = self.state.loaded
        for loaded, run in (
            (original | {"rows": original["rows"] | {"requests": [["2026-12-19", 1, "1", "monthly", None]]}}, 100),
            (original | {"grant": {"day": "2026-12-19"}}, 100),
            (original | {"rows": original["rows"] | {"work": []}}, 100),
            (original, 99),
        ):
            with self.subTest(run=run, loaded=loaded):
                self.state.loaded = loaded
                with self.assertRaises(ValueError):
                    self.enter_ledger(run)
        self.status.assert_not_called()
        self.state.save.assert_not_called()

    def test_seeded_ledger_uses_first_run_without_lookup(self):
        self.state.phase = "carry-seeded"
        self.state.loaded = self.seed
        self.state.receipts = []
        self.enter_ledger()
        self.status.assert_not_called()
        self.state.save.assert_called_once_with(self.daily)
        self.assertEqual(self.state.receipts, [{"run": 100, "previous": carry.PREVIOUS,
                                                "inherited": self.state.commit}])

    def test_missing_retry_ref_is_seeded_from_the_previous_day(self):
        target = "refs/heads/codex/law-scheduler-carry-ledger-r2"
        self.assertEqual("refs/heads/" + readback_carry.LEDGER, target)
        seeded = SimpleNamespace(phase="ready")
        self.state.phase = "carry-seeded"
        self.state.loaded = self.seed
        self.state.commit = self.seed_commit
        self.state.receipts = []
        carry.remote_commit.return_value = None
        carry.durable_daily.side_effect = [nullcontext((self.daily, seeded)), nullcontext((self.daily, self.state))]
        with patch.object(carry, "seed") as seed:
            self.enter_ledger()
            seed.assert_called_once_with(self.daily, (None, None, self.observed))
        carry.remote_commit.assert_called_once_with(Path("."), target)
        self.assertEqual(seeded.phase, "carry-seeded")
        self.assertEqual(carry.durable_daily.call_args_list, [
            call(Path("."), carry.PREVIOUS, initialize=True, target=target, clock=unittest.mock.ANY),
            call(Path("."), carry.PREVIOUS, target=target, clock=self.clock, transport=None),
        ])
        self.assertEqual(carry.durable_daily.call_args_list[0].kwargs["clock"](), self.observed)
        self.status.assert_not_called()
        self.state.save.assert_called_once_with(self.daily)
        self.assertEqual(self.state.receipts, [self.prior | {"run": 100}])


class CarryConnectionTests(unittest.TestCase):
    def setUp(self):
        variables = {"TRIAL_AUDIT": carry.AUDIT, "TRIAL_CODE": "fixture-code",
                     "TRIAL_PREVIOUS": carry.PREVIOUS, "TRIAL_MANIFEST": carry.PREVIOUS_MANIFEST,
                     "TRIAL_BASE": "fixture-base", "GITHUB_RUN_ID": "100",
                     "LAW_API_KEY": "fixture-only", "RUNNER_TEMP": "."}
        self.enterContext(patch.dict(os.environ, variables))
        self.enterContext(patch.object(Path, "mkdir"))
        self.enterContext(patch.multiple(scheduler, unpack=Mock(), verify_public=Mock(), file_record=Mock(
            return_value={"sha256": "batch"}), read_json=Mock(return_value={"base_commit": "fixture-base"}),
            remote_commit=Mock(return_value=carry.PREVIOUS)))
        self.daily = Mock()
        self.enterContext(patch.object(carry, "resumed_ledger", return_value=nullcontext((self.daily, None, None))))
        self.time = 0
        self.enterContext(patch.object(scheduler, "monotonic", side_effect=lambda: self.time))
        self.enterContext(patch.object(scheduler, "sleep", side_effect=self.advance))
        self.probe = self.enterContext(patch.object(scheduler.subprocess, "run"))
        self.prepare = self.enterContext(patch.object(scheduler, "prepare_live"))

    def advance(self, seconds):
        self.time += seconds

    def test_two_failures_then_recovery_starts_collection(self):
        self.probe.side_effect = [subprocess.TimeoutExpired("openssl", 15),
                                  SimpleNamespace(returncode=1), SimpleNamespace(returncode=0)]
        with patch.object(scheduler, "collect", side_effect=InterruptedError("Reached collection")) as collect:
            with self.assertRaisesRegex(InterruptedError, "Reached collection"):
                scheduler.publish_collected("fixture-code")
        self.assertEqual(self.probe.call_count, 3)
        self.assertEqual(self.time, 360)
        collect.assert_called_once()

    def test_timeout_ends_before_any_collection_or_attachment_request(self):
        def failed_probe(*args, timeout, **kwargs):
            self.advance(timeout)
            raise subprocess.TimeoutExpired(args[0], timeout)

        self.probe.side_effect = failed_probe
        with patch.object(scheduler, "collect") as collect:
            with self.assertRaisesRegex(ValueError, "within 10 minutes"):
                scheduler.publish_collected("fixture-code")
        self.assertEqual(self.time, 600)
        self.assertEqual(self.probe.call_count, 4)
        collect.assert_not_called()
        self.prepare.assert_not_called()
        self.daily.fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
