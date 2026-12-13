"""Run the nightly ownership gate against a temporary Git remote."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest
from unittest.mock import patch

from law_publication import git, remote_commit
from law_attachment_state import durable_daily
from law_recovery_ledger import BatchLedger, REF, batch_day, execute_reserved
from test_law_attachment_daily import Fixture, groups, rows


CODE = "a" * 40
PREVIOUS = "b" * 40
PUBLISHED = "c" * 40
BATCH_HASH = "d" * 64
MANIFEST_HASH = "e" * 64


class NightlyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.remote = root / "isolated.git"
        subprocess.run(["git", "init", "--quiet", "--bare", self.remote], check=True)
        self.now = datetime.fromisoformat("2026-12-12T23:22:00+09:00")
        self.clients = []
        for name in ("scheduler", "manual", "external"):
            work = root / name
            subprocess.run(["git", "init", "--quiet", work], check=True)
            git(work, "remote", "add", "origin", str(self.remote))
            self.clients.append(BatchLedger(work, CODE, lambda: self.now))
        self.main = self.clients[0]

    def persisted(self):
        return self.main.read(remote_commit(self.main.repo, REF))["batch"]

    def test_successful_push_can_temporarily_read_the_previous_ref(self):
        day = batch_day(self.now)
        reservation = self.main.reserve("external", "5:1", day)
        owner = self.main.claim(reservation, "10:1", CODE)
        parent = remote_commit(self.main.repo, REF)
        reads = 0

        def delayed_read(repo, target):
            nonlocal reads
            reads += 1
            return parent if reads <= 3 else remote_commit(repo, target)

        with patch("law_recovery_ledger.remote_commit", side_effect=delayed_read), patch("law_recovery_ledger.sleep"):
            prepared = self.main.prepare_publish(owner, PREVIOUS, BATCH_HASH, MANIFEST_HASH)
        self.assertEqual(prepared["status"], "publishing")
        self.assertEqual(self.persisted(), prepared)
        head = remote_commit(self.main.repo, REF)
        self.assertEqual(git(self.main.repo, "rev-parse", f"{head}^").decode().strip(), parent)
        self.assertEqual(reads, 4)

    def test_unconfirmed_ref_never_authorizes_publication(self):
        day = batch_day(self.now)
        reservation = self.main.reserve("external", "5:1", day)
        old = remote_commit(self.main.repo, REF)
        with patch("law_recovery_ledger.remote_commit", return_value=old), patch("law_recovery_ledger.sleep"):
            with self.assertRaisesRegex(ValueError, "Batch write cannot be confirmed"):
                execute_reserved(self.main, reservation, "10:1", CODE,
                                 lambda _: self.fail("unconfirmed collection"),
                                 lambda _: self.fail("unconfirmed publication"), self.verified)
        self.assertEqual(self.persisted()["status"], "collecting")
        head = remote_commit(self.main.repo, REF)
        self.assertEqual(git(self.main.repo, "rev-parse", f"{head}^").decode().strip(), old)

    def test_concurrent_sources_have_one_collection_and_publish_owner(self):
        day = batch_day(self.now)
        with ThreadPoolExecutor(3) as workers:
            calls = [workers.submit(client.reserve, source, f"{index}:1", day)
                     for index, (client, source) in enumerate(zip(self.clients, ("schedule", "manual", "external")), 1)]
            reservations = [call.result() for call in calls]
        self.assertEqual(sum(reservation is not None for reservation in reservations), 1)
        reservation = self.persisted()
        with ThreadPoolExecutor(3) as workers:
            claims = [workers.submit(client.claim, reservation, f"{index}:1", CODE)
                      for index, client in enumerate(self.clients, 11)]
            owners = [claim.result() for claim in claims]
        self.assertEqual(sum(owner is not None for owner in owners), 1)
        owner = self.persisted()
        with self.assertRaisesRegex(ValueError, "owner changed"):
            self.main.prepare_publish(reservation, PREVIOUS, BATCH_HASH, MANIFEST_HASH)
        intent = self.main.prepare_publish(owner, PREVIOUS, BATCH_HASH, MANIFEST_HASH)
        self.main.complete(intent, self.verified)
        self.assertEqual(self.persisted()["status"], "complete")
        self.assertIsNone(self.main.reserve("manual", "99:1", day))

    @staticmethod
    def verified(intent):
        return {"commit": PUBLISHED, "manifest_sha256": MANIFEST_HASH, "result": "PUBLISHED",
                "checked_batch_sha256": intent["checked_batch"]}

    def test_midnight_keeps_batch_date_and_new_kst_slot_can_advance(self):
        day = batch_day(self.now)
        reservation = self.main.reserve("schedule", "1:1", day)
        self.now += timedelta(minutes=48)
        self.assertEqual(self.now.date().isoformat(), "2026-12-13")
        self.assertEqual(batch_day(self.now), day)
        self.assertIsNone(self.clients[2].reserve("external", "2:1", day))
        owner = self.clients[1].claim(reservation, "10:1", CODE)
        self.assertEqual(owner["started_at"][:10], "2026-12-13")
        self.assertEqual(owner["day"], "2026-12-12")
        intent = self.main.prepare_publish(owner, PREVIOUS, BATCH_HASH, MANIFEST_HASH)
        self.clients[2].complete(intent, self.verified)
        self.now += timedelta(hours=23)
        next_day = batch_day(self.now)
        newer = self.main.reserve("schedule", "3:1", next_day)
        self.assertEqual(newer["day"], "2026-12-13")
        self.assertIsNone(self.clients[1].reserve("manual", "5:1", day))
        with self.assertRaisesRegex(ValueError, "owner changed"):
            self.main.complete(intent, self.verified)

    def test_crash_after_publish_waits_for_a_verified_receipt(self):
        day = batch_day(self.now)
        owner = self.main.claim(self.main.reserve("schedule", "1:1", day), "10:1", CODE)
        intent = self.main.prepare_publish(owner, PREVIOUS, BATCH_HASH, MANIFEST_HASH)
        observer = self.clients[1]
        self.assertIsNone(observer.reserve("external", "2:1", day))
        with self.assertRaisesRegex(ValueError, "uncertain"):
            observer.fail(intent, {"terminal": True, "publication": "unknown", "run": "10:1", "reason": "transient"})
        with self.assertRaisesRegex(ValueError, "Unexpected published candidate"):
            observer.complete(intent, lambda fields: self.verified(fields) | {"manifest_sha256": "0" * 64})
        with self.assertRaisesRegex(ValueError, "Data head moved"):
            observer.fail(intent, {"terminal": True, "publication": "absent", "run": "10:1",
                                   "reason": "transient", "data_head": PUBLISHED})
        self.assertEqual(observer.complete(intent, self.verified)["receipt"]["commit"], PUBLISHED)
        self.assertIsNone(self.clients[2].reserve("manual", "4:1", day))

    def test_retry_attempts_and_delays_shared_between_sources(self):
        day = batch_day(self.now)
        for i, delay in enumerate((10, 20, None), 1):
            reservation = self.main.reserve("schedule", f"{i}:1", day)
            self.assertEqual(reservation["attempt"], i)
            owner = self.main.claim(reservation, f"{10 + i}:1", CODE)
            self.assertIsNone(self.clients[1].reserve("manual", "99:1", day))
            failed = self.clients[2].fail(owner, {"terminal": True, "publication": "absent",
                                                  "run": owner["run"], "reason": "transient"})
            if delay:
                self.assertEqual(failed["status"], "retryable")
                self.now += timedelta(minutes=delay - 1)
                self.assertIsNone(self.clients[2].reserve("external", "99:1", day))
                self.now += timedelta(minutes=1)
            else:
                self.assertEqual(failed["status"], "blocked")
        self.now += timedelta(hours=1)
        self.assertIsNone(self.main.reserve("schedule", "8:1", day))

    def test_integrity_failure_and_unapproved_claim_stop(self):
        day = batch_day(self.now)
        reservation = self.main.reserve("schedule", "1:1", day)
        with self.assertRaisesRegex(ValueError, "Unapproved"):
            self.main.claim(reservation, "10:1", "0" * 40)
        owner = self.main.claim(reservation, "10:1", CODE)
        result = self.clients[1].fail(owner, {"terminal": True, "publication": "absent",
                                              "run": "10:1", "reason": "integrity"})
        self.assertEqual(result["status"], "blocked")
        self.now += timedelta(hours=1)
        self.assertIsNone(self.clients[2].reserve("external", "88:1", day))

    def test_resumed_batch_uses_durable_request_day_and_executes_only_once(self):
        day = batch_day(self.now)
        reservation = self.main.reserve("schedule", "1:1", day)
        transport = Fixture()
        index = rows(110)
        changed = dict.fromkeys(index, "revision")
        with TemporaryDirectory() as folder:
            cache = Path(folder) / "attachments.sqlite"
            with durable_daily(self.main.repo, CODE, initialize=True, clock=lambda: self.now,
                               transport=transport) as (daily, _):
                daily.collect(cache, index, groups(index), changed)
                self.assertEqual((daily.day, daily.used(), daily.sent), (day, 96, 96))
            self.now += timedelta(minutes=48)
            ticks = []

            def collect(original_day):
                ticks.append(("collect", original_day))
                with durable_daily(self.clients[2].repo, CODE, clock=lambda: self.now,
                                   transport=transport) as (daily, state):
                    daily.collect(cache, index, groups(index), changed)
                    self.assertEqual((daily.day, daily.used(), daily.sent), ("2026-12-13", 14, 14))
                    prior, = daily.db.execute("SELECT count(*) FROM requests WHERE day=?", (day,)).fetchone()
                    self.assertEqual((prior, state.inherited_charge), (96, 0))
                return {"previous": PREVIOUS, "batch_hash": BATCH_HASH, "manifest_hash": MANIFEST_HASH}

            def publish(_candidate):
                ticks.append(("publish", day))

            result = execute_reserved(self.clients[2], reservation, "10:1", CODE, collect, publish, self.verified)
            self.assertEqual(result["receipt"]["commit"], PUBLISHED)
            self.assertIsNone(execute_reserved(self.clients[1], reservation, "11:1", CODE,
                                               collect, publish, self.verified))
            self.assertEqual(ticks, [("collect", day), ("publish", day)])
            self.assertEqual(len(transport.calls), len(set(transport.calls)))


if __name__ == "__main__":
    unittest.main()
