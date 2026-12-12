"""Safety checks for the Git-backed validation ledger."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase

from law_attachment_daily import daily_ledger
from law_attachment_state import LedgerState, REF, durable_daily
from law_publication import git, remote_commit, snapshot_tree
from law_release_package import encoded
from test_law_attachment_daily import Fixture, NOW, groups, rows


STREAM = "a" * 40


class LedgerStateTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        remote = self.root / "remote.git"
        self.writer = self.root / "writer"
        subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(self.writer)], check=True)

    def test_missing_and_mismatched_state_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "Missing durable"):
            LedgerState(self.writer, STREAM)
        with durable_daily(self.writer, STREAM, initialize=True, clock=lambda: NOW):
            pass
        with self.assertRaisesRegex(ValueError, "already exists"):
            LedgerState(self.writer, STREAM, initialize=True)
        with self.assertRaisesRegex(ValueError, "stream, parent or digest"):
            LedgerState(self.writer, "b" * 40)

    def test_stale_writer_cannot_replace_a_newer_checkpoint(self):
        with durable_daily(self.writer, STREAM, initialize=True, clock=lambda: NOW):
            pass
        first = LedgerState(self.writer, STREAM)
        stale = LedgerState(self.writer, STREAM)
        with daily_ledger(self.root / "check.sqlite", initialize=True, clock=lambda: NOW) as daily:
            first.save(daily)
            with self.assertRaisesRegex(ValueError, "advanced in another run"):
                stale.reserve(daily, "0")
        self.assertEqual(remote_commit(self.writer, REF), first.commit)

    def test_attachment_bytes_excluded_and_corruption_detected(self):
        index = rows(1)
        with durable_daily(self.writer, STREAM, initialize=True, clock=lambda: NOW,
                           transport=Fixture()) as (daily, state):
            daily.collect(self.root / "cache.sqlite", index, groups(index), {"0": "change"})
        valid = git(self.writer, "show", f"{state.commit}:ledger.json")
        self.assertNotIn(b"%PDF", valid)
        self.assertIn(b'"DONE"', valid)
        scratch = self.root / "scratch"
        scratch.mkdir()
        bad, manifest = scratch / "bad.json", scratch / "manifest.json"
        bad.write_bytes(valid + b" ")
        previous = json.loads(git(self.writer, "show", f"{state.commit}:manifest.json"))
        manifest.write_bytes(encoded(previous | {"parent": state.commit}))
        tree = snapshot_tree(self.writer, {"ledger.json": bad, "manifest.json": manifest}, scratch)
        commit = git(self.writer, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                     "commit-tree", tree, "-p", state.commit, "-m", "Tampered test data").decode().strip()
        git(self.writer, "push", "origin", f"{commit}:{REF}")
        with self.assertRaisesRegex(ValueError, "stream, parent or digest"):
            LedgerState(self.writer, STREAM)
