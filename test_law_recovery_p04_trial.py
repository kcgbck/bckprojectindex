"""Exercise both P0-4 callers using the same Git-backed ownership gate."""
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from law_publication import git
from law_recovery_p04_trial import ORIGIN, REPOSITORY, WORKFLOW, authorized_input, run_trial

TRIAL = "202612130600"
CODE = "a" * 40


class TrialTests(unittest.TestCase):
    def test_late_schedule_uses_the_same_receipt_while_external_collects(self):
        clock = lambda: datetime.fromisoformat("2026-12-13T06:24:30+00:00")
        claimed = Event()
        finish = Event()

        def hold(_):
            claimed.set()
            self.assertTrue(finish.wait(20))

        with TemporaryDirectory() as folder:
            root = Path(folder)
            remote, external, native = (root / name for name in ("remote.git", "external", "native"))
            subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
            for repo in (external, native):
                subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
                git(repo, "remote", "add", "origin", str(remote))

            with ThreadPoolExecutor(2) as workers:
                running = workers.submit(run_trial, external, CODE, TRIAL, "external", "501:1",
                                         clock=clock, pause=hold, hold_seconds=240)
                try:
                    self.assertTrue(claimed.wait(15))
                    other = run_trial(native, CODE, TRIAL, "schedule", "502:1",
                                      clock=clock, pause=lambda _: self.fail("duplicate collection"), hold_seconds=1)
                    self.assertEqual(other["decision"], "skip-duplicate")
                    self.assertEqual(other["owner"], "501:1")
                    self.assertEqual(other["observed_status"], "collecting")
                finally:
                    finish.set()
                winner = running.result(timeout=20)
            self.assertEqual(winner["mock_publications"] + other["mock_publications"], 1)
            self.assertEqual(winner["mock_collections"] + other["mock_collections"], 1)
            names = git(remote, "for-each-ref", "--format=%(refname)", "refs/heads").decode().splitlines()
            self.assertEqual(names, [f"refs/heads/codex/law-recovery-p04-{TRIAL}-{suffix}"
                                     for suffix in ("data", "state")])

    def test_one_shot_window_and_native_event_provenance(self):
        args = Namespace(trial=TRIAL, dispatch_trial=TRIAL, schedule="24 6 * * *",
                         expected_schedule="24 6 * * *")
        provenance = {"GITHUB_REPOSITORY": REPOSITORY, "GITHUB_REF": "refs/heads/main",
                      "GITHUB_WORKFLOW_REF": f"{REPOSITORY}/{WORKFLOW}@refs/heads/main",
                      "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ATTEMPT": "1"}
        for instant, passed in (("06:19:59", False), ("06:24:00", True), ("06:55:00", False)):
            now = datetime.fromisoformat(f"2026-12-13T{instant}+00:00")
            if passed:
                self.assertEqual(authorized_input(args, provenance, now)[1], "schedule")
            else:
                with self.assertRaises(ValueError):
                    authorized_input(args, provenance, now)
        now = datetime.fromisoformat("2026-12-13T06:22:00+00:00")
        dispatch = provenance | {"GITHUB_EVENT_NAME": "workflow_dispatch"}
        self.assertEqual(authorized_input(args, dispatch, now)[1], "external")
        args.dispatch_trial = "wrong"
        with self.assertRaisesRegex(ValueError, "Incorrect dispatch trial"):
            authorized_input(args, dispatch, now)
        with self.assertRaisesRegex(ValueError, "provenance"):
            authorized_input(args, provenance | {"GITHUB_REF": "refs/heads/codex/not-main"}, now)


if __name__ == "__main__":
    unittest.main()
