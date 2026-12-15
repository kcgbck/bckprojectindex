from contextlib import chdir
from datetime import datetime, timedelta
from pathlib import Path
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import law_recovery_retry_live as live
from law_publication import git, remote_commit
from law_recovery_p04_trial import write_tree_commit
from law_release_package import digest, encoded


class LiveRetryTests(TestCase):
    def test_only_confirmed_network_diagnostics_can_request_retry(self):
        with TemporaryDirectory() as folder:
            batch = Path(folder)
            failure = CalledProcessError(1, ["node", "update_laws.js"])
            report = {"version": 1, "total": 178, "failCount": 1,
                      "summary": {"category": "TCP_CONNECT_TIMEOUT"},
                      "failureRecords": [{"category": "TCP_CONNECT_TIMEOUT", "status": None}]}
            diagnostics = batch / "laws_fetch_diagnostics.json"
            with patch.object(live, "check_endpoint"), patch.object(live, "collect", side_effect=failure):
                diagnostics.write_bytes(encoded(report))
                with self.assertRaisesRegex(live.LawConnectionFailure, "TCP_CONNECT_TIMEOUT"):
                    live.collect_sources(batch, batch / "future.json")
                report["failureRecords"].append({"category": "HTTP_ACCESS_DENIED", "status": 403})
                report["failCount"] = 2
                diagnostics.write_bytes(encoded(report))
                with self.assertRaises(CalledProcessError):
                    live.collect_sources(batch, batch / "future.json")

    def test_missing_source_due_to_connection_error_is_retryable_after_validation(self):
        with TemporaryDirectory() as folder:
            batch = Path(folder)
            diagnostics = {"version": 1, "total": 178, "successCount": 177, "failCount": 1,
                           "summary": {"category": "TCP_CONNECT_TIMEOUT"},
                           "failureRecords": [{"category": "TCP_CONNECT_TIMEOUT", "status": None}]}
            (batch / "laws_fetch_diagnostics.json").write_bytes(encoded(diagnostics))
            (batch / "laws_data.json").write_bytes(encoded({"metadata": {
                "attemptedCount": 178, "successCount": 177, "failCount": 1}}))
            failure = CalledProcessError(1, ["node", "validate_batch_publication.cjs"])
            with patch.object(live, "check_endpoint"), patch.object(live, "collect", side_effect=failure):
                with self.assertRaisesRegex(live.LawConnectionFailure, "TCP_CONNECT_TIMEOUT"):
                    live.collect_sources(batch, batch / "future.json")

    def test_tls_timeout_is_transient_but_certificate_failure_is_not(self):
        with patch.object(live.socket, "create_connection", side_effect=TimeoutError):
            with self.assertRaisesRegex(live.LawConnectionFailure, "CONNECTION_PREFLIGHT_FAILED"):
                live.check_endpoint()
        with patch.object(live.socket, "create_connection", side_effect=live.ssl.SSLCertVerificationError):
            with self.assertRaises(live.ssl.SSLCertVerificationError):
                live.check_endpoint()

    def test_checkpoint_enables_one_retry_in_a_fresh_runner(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            remote = root / "remote.git"
            git(root, "init", "--quiet", "--bare", str(remote))
            runners = [root / "first", root / "second"]
            for runner in runners:
                git(root, "clone", "--quiet", str(remote), str(runner))
            manifest = {"schema_version": 1, "snapshot_id": "a" * 64, "base_commit": "b" * 40}
            manifest_sha = digest(encoded(manifest))
            pointer = {"schema_version": 1, "snapshot_id": "a" * 64, "manifest_sha256": manifest_sha}
            seed = write_tree_commit(runners[0], {"manifest.json": encoded(manifest),
                                                 "laws_data.json": encoded({}), "latest.json": encoded(pointer)}, None)
            git(runners[0], "push", "origin", seed + ":" + live.LIVE_RETRY_DATA_REF)
            now = datetime.fromisoformat(live.BUDGET_DAY + "T08:00:00+09:00")
            day = live.batch_day(now)

            def run(runner, attempt, number):
                with chdir(runner):
                    return live.run("c" * 40, day, attempt, f"{number}:1", root / str(number), None, None,
                                    "test-placeholder", clock=lambda: now)

            with (patch.object(live, "SEED", seed), patch.object(live, "SEED_MANIFEST", manifest_sha),
                  patch.object(live, "verify_public"), patch.object(live, "publish") as publish,
                  patch.object(live, "collect_sources",
                               side_effect=live.LawConnectionFailure("TCP_CONNECT_TIMEOUT")) as collect):
                first = run(runners[0], 1, 100)
                self.assertEqual(first["state"], "retryable")
                self.assertEqual(first["budget"]["requests"], 0)
                self.assertEqual(first["pointer"], seed)
                self.assertEqual(run(runners[1], 2, 101)["state"], "skipped")
                now += timedelta(minutes=11)
                second = run(runners[1], 2, 102)
                self.assertEqual(second["state"], "blocked")
                self.assertEqual(second["inherited_ledger"], first["attachment_ledger"])
                self.assertEqual(second["requests_sha256"], first["requests_sha256"])
                self.assertEqual(second["checks_sha256"], first["checks_sha256"])
                self.assertEqual(second["pointer"], seed)
                now += timedelta(minutes=25)
                self.assertEqual(run(runners[1], 3, 103)["state"], "skipped")
                self.assertEqual(collect.call_count, 2)
                publish.assert_not_called()
                self.assertEqual(remote_commit(runners[1], live.LIVE_RETRY_DATA_REF), seed)
