from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from law_publication import git, remote_commit
from law_recovery_retry_mock import fixture, replay


class IsolatedRetryTest(unittest.TestCase):
    def test_failure_preserves_previous_and_next_runner_publishes_once_after_midnight(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            remote = root / "remote.git"
            git(root, "init", "--quiet", "--bare", str(remote))
            runners = [root / f"runner-{number}" for number in range(2)]
            for runner in runners:
                git(root, "clone", "--quiet", str(remote), str(runner))
            day = "2026-12-14"
            now = datetime.fromisoformat(day + "T23:58:00+09:00")
            code = "a" * 40
            base_ref = "refs/heads/codex/law-recovery-p04-202612141401"
            data_ref = base_ref + "-data"
            state_ref = base_ref + "-state"

            def run(runner, attempt, number):
                return replay(runner, code, day, attempt, f"{number}:1", clock=lambda: now)

            failed = run(runners[0], 1, 100)
            self.assertEqual(failed["state"], "retryable")
            self.assertEqual((failed["mock_collections"], failed["mock_publications"]), (0, 0))
            previous = failed["previous"]
            state = remote_commit(runners[0], state_ref)
            self.assertEqual(remote_commit(runners[1], data_ref), previous)
            self.assertEqual(git(runners[0], "show", f"{previous}:latest.json"), fixture(day, "previous")["latest.json"])

            now += timedelta(minutes=5)
            self.assertEqual(run(runners[1], 2, 101)["state"], "skipped")
            self.assertEqual(remote_commit(runners[1], data_ref), previous)
            self.assertEqual(remote_commit(runners[1], state_ref), state)

            now += timedelta(minutes=6)
            self.assertEqual(run(runners[1], 1, 102)["state"], "skipped")
            self.assertEqual(remote_commit(runners[1], state_ref), state)
            self.assertEqual(now.day, 15)
            success = run(runners[1], 2, 103)
            self.assertEqual(success["day"], day)
            self.assertEqual(success["state"], "complete")
            self.assertEqual((success["mock_collections"], success["mock_publications"]), (1, 1))
            published = success["receipt"]["commit"]
            self.assertEqual(git(runners[1], "rev-parse", published + "^").decode().strip(), previous)
            self.assertEqual(git(runners[1], "show", f"{published}:latest.json"), fixture(day, "current")["latest.json"])

            duplicate = run(runners[0], 2, 104)
            self.assertEqual(duplicate["receipt"], success["receipt"])
            self.assertEqual((duplicate["mock_collections"], duplicate["mock_publications"]), (0, 0))
            self.assertEqual(remote_commit(runners[0], data_ref), published)
            self.assertEqual(git(remote, "rev-list", "--count", published).strip(), b"2")
            self.assertEqual(set(git(remote, "for-each-ref", "--format=%(refname)").decode().splitlines()),
                             {data_ref, state_ref})
