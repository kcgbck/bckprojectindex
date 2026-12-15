"""Exercise the actual inline scheduler against a delayed GitHub API."""
import base64
from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch


CANDIDATE = Path(__file__).with_name("verification") / "law-v22-main-update.yml"
SCRIPT = textwrap.dedent(CANDIDATE.read_text(encoding="utf-8").split("python3 - <<'PYTHON'\n", 1)[1])
CODE = "a" * 40
PREVIOUS = "b" * 40
PUBLISHED = "c" * 40
WORKFLOW = "actions/workflows/update.yml"
BRANCH = "codex/law-v2-publication"
DATA = "codex/law-v2-published"
PARENT = "123"
CHILD = 456
WORKFLOW_ID = 255148911
TITLE = "V2 validation / publish-live-v2 / "
AUDIT = "cloud-kst-2026-12-16"


class FakeGitHub:
    def __init__(self, *, list_delay=200, metadata_delay=200, finish_at=260):
        self.now = 0
        self.calls = []
        self.posts = []
        self.list_delay = list_delay
        self.metadata_delay = metadata_delay
        self.finish_at = finish_at
        self.job_delay = finish_at + 10
        self.created_at = "2026-12-16T14:02:00+00:00"
        self.child_exists = False
        self.lost_receipt = False
        self.conclusion = "success"
        self.published_step = "success"
        self.child_sha = CODE
        self.first_read_fails = False
        self.corrupt_pointer = False
        self.placeholder_before_list = False
        self.list_audit = AUDIT

    def sleep(self, seconds):
        self.now += seconds

    def run(self, command, *, input, **kwargs):
        target = command[6].removeprefix("repos/kcgbck/bckprojectindex/")
        if target.startswith("repos/"):
            raise AssertionError(target)
        route, _, query = target.partition("?")
        self.calls.append(route)
        if route == f"{WORKFLOW}/dispatches":
            self.posts.append(json.loads(input))
            assert command[-4:] == ["--method", "POST", "--input", "-"]
            assert self.posts[-1]["inputs"]["publication_previous"] == PREVIOUS
            assert self.posts[-1]["inputs"]["audit_id"] == self.list_audit
            self.child_exists = True
            if self.lost_receipt:
                raise subprocess.TimeoutExpired(command, 30)
            payload = {"workflow_run_id": CHILD}
        elif route == f"{WORKFLOW}/runs":
            runs = []
            if self.child_exists and self.now >= self.list_delay:
                runs.append(self.child())
            elif self.child_exists and self.placeholder_before_list:
                runs.append(self.child() | {"display_title": "Update Laws Data", "status": "queued"})
            payload = [{"workflow_runs": runs}]
        elif route == f"actions/runs/{PARENT}":
            payload = {"event": "schedule", "head_branch": "main",
                       "workflow_id": WORKFLOW_ID, "created_at": self.created_at}
        elif route == f"actions/runs/{CHILD}":
            assert self.child_exists
            if self.first_read_fails:
                self.first_read_fails = False
                raise subprocess.CalledProcessError(1, command)
            payload = self.child()
            if self.now < self.metadata_delay:
                payload.update(display_title="Update Laws Data", head_sha=None, head_branch=None)
        elif route == f"actions/runs/{CHILD}/attempts/1/jobs":
            jobs = [] if self.now < self.job_delay else [{
                "name": "publish-v2", "run_id": CHILD, "head_sha": CODE,
                "status": "completed", "conclusion": "success", "steps": [
                    {"name": "Publish the verified snapshot and pointer together", "conclusion": self.published_step}
                ],
            }]
            payload = [{"jobs": jobs}]
        elif route == f"git/ref/heads/{BRANCH}":
            payload = {"ref": f"refs/heads/{BRANCH}", "object": {"sha": CODE}}
        elif route == f"git/ref/heads/{DATA}":
            published = self.child_exists and self.now >= self.finish_at and self.conclusion == "success"
            payload = {"ref": f"refs/heads/{DATA}", "object": {"sha": PUBLISHED if published else PREVIOUS}}
        elif route in {"contents/latest.json", "contents/manifest.json"}:
            commit = query.removeprefix("ref=")
            manifest = {"schema_version": 1, "snapshot_id": "0" * 24 + commit, "base_commit": "d" * 40}
            manifest_bytes = json.dumps(manifest).encode()
            digest = "0" * 64 if self.corrupt_pointer and commit == PUBLISHED else sha256(manifest_bytes).hexdigest()
            pointer = {"schema_version": 1, "snapshot_id": manifest["snapshot_id"], "manifest_sha256": digest}
            raw = manifest_bytes if route == "contents/manifest.json" else json.dumps(pointer).encode()
            payload = {"encoding": "base64", "content": base64.b64encode(raw).decode()}
        else:
            raise AssertionError(route)
        return SimpleNamespace(stdout=json.dumps(payload).encode())

    def child(self):
        done = self.now >= self.finish_at
        return {"id": CHILD, "workflow_id": WORKFLOW_ID, "path": ".github/workflows/update.yml",
                "display_title": TITLE + self.list_audit, "head_sha": self.child_sha, "head_branch": BRANCH,
                "event": "workflow_dispatch", "run_attempt": 1, "status": "completed" if done else "in_progress",
                "conclusion": self.conclusion if done else None}


class SchedulerDispatchTests(unittest.TestCase):
    def invoke(self, github, cron="0 14 * * *", *, attempt="1", error=None):
        with TemporaryDirectory() as folder:
            summary = Path(folder) / "summary"
            env = {"GH_REPO": "kcgbck/bckprojectindex", "SCHEDULER_RUN_ID": PARENT,
                   "SCHEDULER_EVENT": "schedule", "SCHEDULER_CRON": cron, "V2_CODE": CODE,
                   "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_RUN_ATTEMPT": attempt}
            output = io.StringIO()
            with (patch.dict("os.environ", env, clear=True), patch("subprocess.run", github.run),
                  patch("time.monotonic", lambda: github.now), patch("time.sleep", github.sleep),
                  redirect_stdout(output)):
                script = compile(SCRIPT.removesuffix("PYTHON\n"), str(CANDIDATE), "exec")
                if error:
                    with self.assertRaisesRegex(SystemExit, error):
                        exec(script, {})
                else:
                    exec(script, {})
            return output.getvalue(), summary.read_text(encoding="utf-8") if summary.exists() else ""

    def test_dispatch_once_and_wait_for_verified_publication_after_metadata_delay(self):
        github = FakeGitHub()
        github.first_read_fails = True
        output, summary = self.invoke(github)
        self.assertEqual(len(github.posts), 1)
        self.assertGreater(github.calls.count(f"actions/runs/{CHILD}"), 3)
        self.assertIn('"child_id": 456', output)
        self.assertIn("success", summary)
        self.assertIn(PUBLISHED, summary)
        self.assertGreaterEqual(github.now, github.job_delay)

    def test_unacknowledged_post_finds_the_late_audit_without_sending_again(self):
        github = FakeGitHub(list_delay=150, metadata_delay=175)
        github.lost_receipt = True
        output, summary = self.invoke(github)
        self.assertEqual(len(github.posts), 1)
        self.assertIn("Dispatch response unavailable", output)
        self.assertIn(PUBLISHED, summary)

    def test_unconfirmed_dispatch_expires_without_sending_again(self):
        github = FakeGitHub(list_delay=10_000)
        github.lost_receipt = True
        _, summary = self.invoke(github, error="Dispatch outcome unconfirmed")
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(github.now, 110 * 60)
        self.assertEqual(summary, "")

    def test_recovery_schedule_waits_on_an_existing_run_with_a_placeholder_title(self):
        github = FakeGitHub(list_delay=75, metadata_delay=130)
        github.child_exists = True
        github.placeholder_before_list = True
        github.created_at = "2026-12-16T14:35:30+00:00"
        output, summary = self.invoke(github, "35 14 * * *")
        self.assertEqual(github.posts, [])
        self.assertIn('"disposition": "existing"', output)
        self.assertIn(PUBLISHED, summary)

    def test_wrong_sha_never_reports_success_or_redispatches(self):
        github = FakeGitHub(metadata_delay=0)
        github.child_sha = "9" * 40
        _, summary = self.invoke(github, error="Could not verify the workflow")
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(summary, "")
        self.assertNotIn(f"actions/runs/{CHILD}/attempts/1/jobs", github.calls)

    def test_skipped_publish_step_does_not_count_as_publication(self):
        github = FakeGitHub(metadata_delay=0)
        github.published_step = "skipped"
        _, summary = self.invoke(github, error="did not complete the V2 publication step")
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(summary, "")

    def test_verified_child_failure_is_reported_with_the_previous_pointer(self):
        github = FakeGitHub(metadata_delay=0)
        github.conclusion = "failure"
        _, summary = self.invoke(github, error="concluded failure")
        self.assertEqual(len(github.posts), 1)
        self.assertIn(PREVIOUS, summary)

    def test_rerun_with_no_dispatch_proof_cannot_post(self):
        github = FakeGitHub()
        self.invoke(github, attempt="2", error="may only follow an existing V2 dispatch")
        self.assertEqual(github.posts, [])

    def test_published_pointer_is_verified_before_success(self):
        github = FakeGitHub(metadata_delay=0)
        github.corrupt_pointer = True
        _, summary = self.invoke(github, error="snapshot pointer failed verification")
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(summary, "")
