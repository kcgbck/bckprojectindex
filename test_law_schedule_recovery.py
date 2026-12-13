"""Offline end-to-end scheduler decisions with recorded IDs and injected faults."""
import base64
from hashlib import sha256
import json
import subprocess
import unittest

import law_schedule_recovery as scheduler


CODE = "6d5fc139fd6b66242d2a4090f95d1c7c67784fe9"
PREVIOUS = "b63ee3f0d0f26b19c2ec42a06872e7ea7f157ac4"
PUBLISHED = "f242470f8bb84b1a5a71c7944a1ff4aed0fa239e"
CHILD = 48944515090
PARENT = 48944503082
FOLLOWUP = 48945603172
AUDIT = "cloud-kst-2026-12-11"
BASE = "a13c72269987309474b556c9b3870568519c5a9f"
BATCH = "f6ab96746eccad8c8a62b196488677682fbae18f904662f342258c82a2b6a0be"
PARENT_TIME = "2026-12-12T06:59:30Z"
CHILD_TIME = "2026-12-12T06:59:39Z"
FOLLOWUP_TIME = "2026-12-12T07:11:37Z"


class MockGitHub:
    """Identifiers and times are recorded; manifests and exceptional replies are fixtures."""

    def __init__(self):
        self.parent = {"id": FOLLOWUP, "event": "schedule", "head_branch": "main",
                       "created_at": FOLLOWUP_TIME, "conclusion": "success"}
        self.run = {"id": CHILD, "head_branch": scheduler.CODE_BRANCH, "head_sha": CODE,
                    "event": "workflow_dispatch", "path": ".github/workflows/update.yml",
                    "display_title": f"V2 validation / publish-live-v2 / {AUDIT}",
                    "created_at": CHILD_TIME, "run_attempt": 1, "status": "completed",
                    "conclusion": "success"}
        self.entries = [self.run.copy()]
        self.replies = []
        self.posts = []
        self.reads = []
        self.verifications = []
        self.elapsed = 0
        self.visible = PUBLISHED
        self.no_result = False
        self.lost = False
        self.search_error = False
        self.bad_payload = False
        self.commit = PUBLISHED
        self.previous = PREVIOUS
        self.manifests, self.pointers = {}, {}
        self.snapshot(PREVIOUS, "a" * 64, "0" * 40, "b" * 64)
        self.snapshot(PUBLISHED, "c" * 64, PREVIOUS, "a" * 64)
        self.jobs = [
            self.job(150537086103, "prepare-publication-artifact", scheduler.CHECK, scheduler.UPLOAD),
            self.job(150539955516, "publish-v2", scheduler.PUBLISH),
        ]

    def job(self, id_, name, *steps):
        return {"id": id_, "name": name, "run_id": CHILD, "head_sha": CODE,
                "conclusion": "success", "steps": [
                    {"name": label, "number": i, "conclusion": "success"}
                    for i, label in enumerate(steps, 1)]}

    def snapshot(self, commit, snapshot, previous, prior_snapshot, laws=178, notebooks=11):
        manifest = {"schema_version": 1, "snapshot_id": snapshot, "base_commit": BASE,
                    "batch_sha256": BATCH, "coverage": {"laws": laws}, "collection_commit": CODE,
                    "files": {f"laws_consolidated/{i}.txt": {} for i in range(notebooks)}}
        self.manifests[commit] = json.dumps(manifest).encode()
        self.pointers[commit] = {"schema_version": 1, "snapshot_id": snapshot,
                                 "manifest_sha256": sha256(self.manifests[commit]).hexdigest(),
                                 "previous_commit": previous, "previous_snapshot_id": prior_snapshot}

    def pause(self, seconds):
        self.elapsed += seconds

    def api(self, path, *flags, payload=None):
        self.reads.append(path)
        if path == f"actions/runs/{self.parent['id']}":
            return self.parent
        if path == f"actions/runs/{CHILD}":
            return self.replies.pop(0) if self.replies else self.run
        if path.startswith(f"actions/runs/{CHILD}/attempts/"):
            return [{"total_count": len(self.jobs), "jobs": self.jobs}]
        if path.startswith(f"{scheduler.WORKFLOW}/runs?"):
            if self.search_error:
                raise subprocess.CalledProcessError(1, "read")
            self.assert_paginate(flags)
            count = len(self.entries) + int(self.no_result)
            return [{"total_count": count, "workflow_runs": self.entries[i:i + 100]}
                    for i in range(0, len(self.entries), 100)] or [{"total_count": count, "workflow_runs": []}]
        if path.endswith("/dispatches"):
            self.posts.append(json.loads(payload))
            self.entries = [self.run.copy()]
            if self.lost:
                raise subprocess.TimeoutExpired("dispatch", 45)
            return {"workflow_run_id": CHILD}
        if path.startswith("git/ref/heads/"):
            branch = path.removeprefix("git/ref/heads/")
            return {"ref": f"refs/heads/{branch}", "object": {"sha": CODE if branch == scheduler.CODE_BRANCH else self.visible}}
        if path.startswith("git/commits/"):
            return {"parents": [{"sha": PREVIOUS}]}
        if path.startswith("contents/"):
            name, commit = path.removeprefix("contents/").split("?ref=")
            value = self.manifests[commit] if name == "manifest.json" else json.dumps(self.pointers[commit]).encode()
            return {"encoding": "base64", "content": base64.b64encode(value).decode()}
        raise AssertionError(path)

    @staticmethod
    def assert_paginate(flags):
        if flags != ("--paginate", "--slurp"):
            raise AssertionError(flags)

    def raw(self, path):
        if path != "actions/jobs/150539955516/steps/1/logs":
            raise AssertionError(path)
        rows = [f"2026-12-12T07:09:47Z   EXPECTED_{name}: {value}"
                for name, value in (("CURRENT", self.previous), ("BASE", BASE), ("BATCH", BATCH),
                                    ("MANIFEST", sha256(self.manifests[self.commit]).hexdigest()))]
        if self.commit != self.previous:
            rows.append(f"2026-12-12T07:10:01Z    b63ee3f..f242470  {self.commit} -> {scheduler.DATA_BRANCH}")
        return "\n".join(rows)

    def verify(self, code, commit, fields):
        self.verifications.append((code, commit, fields))
        if self.bad_payload:
            raise scheduler.Unverified("fixture package byte hash mismatch")

    def schedule(self):
        return scheduler.run_scheduler(self.api, self.raw, self.verify, str(self.parent["id"]),
                                       self.parent["event"], CODE, pause=self.pause, clock=lambda: self.elapsed)


class SchedulerTests(unittest.TestCase):
    def test_T01_historical_child_recovered_without_post(self):
        gh = MockGitHub()
        self.assertEqual(gh.schedule()["child_id"], CHILD)
        self.assertEqual(gh.verifications[0][:2], (CODE, PUBLISHED))
        self.assertEqual(gh.posts, [])
        gh.parent.update(id=PARENT, created_at=PARENT_TIME, conclusion="failure")
        self.assertEqual(gh.schedule()["audit_id"], AUDIT)
        self.assertEqual(gh.posts, [])

    def test_T02_pending_and_deadline_never_dispatch(self):
        gh = MockGitHub()
        gh.run.update(status="queued", conclusion=None)
        with self.assertRaisesRegex(scheduler.Unverified, "still pending"):
            gh.schedule()
        self.assertEqual(gh.posts, [])
        self.assertEqual(gh.verifications, [])

    def test_T03_response_lost_reconciles_existing(self):
        gh = MockGitHub()
        gh.entries = []
        gh.lost = True
        gh.visible = PREVIOUS
        self.assertEqual(gh.schedule()["commit"], PUBLISHED)
        self.assertEqual(len(gh.posts), 1)

    def test_T04_metadata_visibility(self):
        gh = MockGitHub()
        gh.replies = [gh.run | {"head_sha": None}, gh.run | {"display_title": ""}]
        self.assertEqual(gh.schedule()["commit"], PUBLISHED)
        self.assertEqual(gh.elapsed, 10)
        gh.run["head_sha"] = None
        with self.assertRaisesRegex(scheduler.Unverified, "head_sha"):
            gh.schedule()
        self.assertEqual(gh.posts, [])

    def test_T05_mismatched_approval_fields_are_terminal(self):
        for field in ("head_sha", "head_branch", "event", "display_title", "path"):
            with self.subTest(field=field):
                gh = MockGitHub()
                gh.run[field] = "different"
                with self.assertRaisesRegex(scheduler.Unverified, field):
                    gh.schedule()
                self.assertEqual(gh.elapsed, 0)
                self.assertEqual(gh.posts, [])

    def test_T06_bad_pointer_manifest_size_and_payload(self):
        for fault in ("pointer", "manifest", "laws", "notebooks", "payload"):
            with self.subTest(fault=fault):
                gh = MockGitHub()
                saved_previous = gh.pointers[PREVIOUS].copy()
                if fault == "pointer":
                    gh.pointers[PUBLISHED]["snapshot_id"] = "d" * 64
                if fault == "manifest":
                    gh.manifests[PUBLISHED] += b" "
                if fault in ("laws", "notebooks"):
                    gh.snapshot(PUBLISHED, "c" * 64, PREVIOUS, "a" * 64,
                                laws=177 if fault == "laws" else 178, notebooks=10 if fault == "notebooks" else 11)
                if fault == "payload":
                    gh.bad_payload = True
                with self.assertRaises(scheduler.Unverified):
                    gh.schedule()
                self.assertEqual(gh.posts, [])
                self.assertEqual(gh.pointers[PREVIOUS], saved_previous)

    def test_T07_published_but_parent_interrupted_and_already_current(self):
        gh = MockGitHub()
        gh.parent.update(id=PARENT, created_at=PARENT_TIME, conclusion="failure")
        gh.visible = "e" * 40
        self.assertEqual(gh.schedule()["result"], "PUBLISHED")
        gh.commit = gh.previous = PREVIOUS
        self.assertEqual(gh.schedule()["result"], "ALREADY_CURRENT")
        gh.jobs[1]["steps"] = []
        with self.assertRaisesRegex(scheduler.Unverified, "publication steps"):
            gh.schedule()
        self.assertEqual(gh.posts, [])

    def test_T08_ambiguity_and_search_error_and_other_day_are_fail_closed(self):
        for fault in ("multiple", "read error", "wrong day", "unknown title"):
            with self.subTest(fault=fault):
                gh = MockGitHub()
                if fault == "multiple":
                    gh.entries.append(gh.run.copy() | {"id": 99})
                if fault == "read error":
                    gh.search_error = True
                if fault == "wrong day":
                    gh.run["created_at"] = "2026-12-10T23:59:59Z"
                if fault == "unknown title":
                    gh.entries = [{"id": 99, "display_title": None}]
                with self.assertRaises((scheduler.Unverified, subprocess.CalledProcessError)):
                    gh.schedule()
                self.assertEqual(gh.posts, [])

    def test_T09_pagination_and_incomplete_results(self):
        gh = MockGitHub()
        gh.entries[:0] = [{"id": i, "display_title": "Unrelated diagnostic"} for i in range(1, 102)]
        self.assertEqual(gh.schedule()["child_id"], CHILD)
        gh.no_result = True
        with self.assertRaisesRegex(scheduler.Unverified, "Incomplete"):
            gh.schedule()
        self.assertEqual(gh.posts, [])

    def test_integrity_failure_cannot_trigger_retry(self):
        gh = MockGitHub()
        gh.run["conclusion"] = "failure"
        with self.assertRaisesRegex(scheduler.Unverified, "concluded failure"):
            gh.schedule()
        self.assertEqual(gh.posts, [])

    def test_lost_dispatch_without_visible_run_never_reposts(self):
        gh = MockGitHub()
        gh.lost, gh.entries = True, []
        original = gh.api

        def read(path, *flags, **kwargs):
            try:
                return original(path, *flags, **kwargs)
            finally:
                gh.entries = []

        gh.api = read
        with self.assertRaisesRegex(scheduler.Unverified, "Dispatch outcome unverified"):
            gh.schedule()
        self.assertEqual(len(gh.posts), 1)


if __name__ == "__main__":
    unittest.main()
