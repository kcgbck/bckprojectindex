"""Run the production scheduler heredoc with a fake GitHub API and clock."""

import base64
from datetime import datetime, timedelta
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs


WORKFLOW_FILE = Path(__file__).parent / ".github/workflows/update.yml"
PREFIX, HEREDOC = WORKFLOW_FILE.read_text(encoding="utf-8").split("python3 - <<'PYTHON'\n", 1)
SOURCE = "\n" * (PREFIX.count("\n") + 1) + textwrap.dedent(HEREDOC).split("\nPYTHON\n", 1)[0]
SCRIPT = compile(SOURCE, str(WORKFLOW_FILE), "exec")
REPO = "kcgbck/bckprojectindex"
CODE = "6d5fc139fd6b66242d2a4090f95d1c7c67784fe9"
BRANCH = "codex/law-v2-publication"
DATA_BRANCH = "codex/law-v2-published"
DATA_HEAD = "b" * 40
BASE = "c" * 40
WORKFLOW = "actions/workflows/update.yml"
PARENT_ID = "123"
WORKFLOW_ID = 987
AUDIT = "cloud-kst-2026-12-16"
TITLE = "V2 validation / publish-live-v2 / "


class FakeGitHub:
    def __init__(self):
        self.now = 0
        self.calls = []
        self.posts = []
        self.children = {}
        self.created_filters = []
        self.event = "schedule"
        self.created_at = "2026-12-15T15:10:00+00:00"
        self.metadata_delay = 0
        self.list_delay = 0
        self.pointer_delay = 0
        self.placeholder = False
        self.lost_receipt = False
        self.finish_at = 240
        self.bad_child_sha = False
        self.corrupt_pointer = False

    def add_child(self, audit, conclusion="success"):
        child_id = 456 + len(self.children)
        self.children[child_id] = (audit, conclusion, self.created_at)
        return child_id

    def child(self, child_id):
        audit, conclusion, created_at = self.children[child_id]
        return {"id": child_id, "workflow_id": WORKFLOW_ID, "path": ".github/workflows/update.yml",
                "display_title": TITLE + audit, "head_branch": BRANCH, "created_at": created_at,
                "head_sha": "f" * 40 if self.bad_child_sha else CODE, "event": "workflow_dispatch",
                "status": "completed" if self.now >= self.finish_at else "in_progress",
                "conclusion": conclusion if self.now >= self.finish_at else None}

    def sleep(self, seconds):
        self.now += seconds

    def run(self, command, *, input, **kwargs):
        assert command[:4] == ["gh", "api", "--hostname", "github.com"]
        target = command[6].removeprefix(f"repos/{REPO}/")
        route, _, query = target.partition("?")
        self.calls.append((self.now, route))
        if route == f"actions/runs/{PARENT_ID}":
            payload = {"event": self.event, "head_branch": "main", "workflow_id": WORKFLOW_ID,
                       "created_at": self.created_at}
        elif route == f"{WORKFLOW}/runs":
            filters = parse_qs(query)
            assert filters["branch"] == [BRANCH] and filters["event"] == ["workflow_dispatch"]
            self.created_filters.append(filters["created"][0])
            runs = []
            for child_id in self.children:
                run = self.child(child_id)
                if datetime.fromisoformat(run["created_at"]) < datetime.fromisoformat(filters["created"][0][2:]):
                    continue
                if self.now >= self.list_delay:
                    runs.append(run)
                elif self.placeholder:
                    runs.append(run | {"display_title": "Verify V2 stage 2 without production publication"})
            payload = [{"workflow_runs": runs}]
        elif route == f"{WORKFLOW}/dispatches":
            assert command[-4:] == ["--method", "POST", "--input", "-"]
            request = json.loads(input)
            self.posts.append(request)
            child_id = self.add_child(request["inputs"]["audit_id"])
            if self.lost_receipt:
                raise subprocess.TimeoutExpired(command, 30)
            payload = {"workflow_run_id": child_id}
        elif route.startswith("actions/runs/"):
            payload = self.child(int(route.rsplit("/", 1)[1]))
            if self.now < self.metadata_delay:
                payload.update(display_title="Update Laws Data", head_sha=None)
        elif route in {f"git/ref/heads/{BRANCH}", f"git/ref/heads/{DATA_BRANCH}"}:
            ref = route.removeprefix("git/ref/heads/")
            payload = {"ref": f"refs/heads/{ref}", "object": {"sha": CODE if ref == BRANCH else DATA_HEAD}}
        elif route in {"contents/latest.json", "contents/manifest.json"}:
            assert query == f"ref={DATA_HEAD}"
            if route == "contents/manifest.json":
                self.now += self.pointer_delay
                raw = self.manifest()
            else:
                digest = "0" * 64 if self.corrupt_pointer else sha256(self.manifest()).hexdigest()
                raw = json.dumps({"schema_version": 1, "snapshot_id": "0" * 64,
                                  "manifest_sha256": digest}).encode()
            payload = {"encoding": "base64", "content": base64.b64encode(raw).decode()}
        else:
            raise AssertionError(target)
        return SimpleNamespace(stdout=json.dumps(payload).encode())

    def manifest(self):
        return json.dumps({"schema_version": 1, "snapshot_id": "0" * 64, "base_commit": BASE}).encode()


class SchedulerDispatchTests(unittest.TestCase):
    def invoke(self, github, cron="10 15 * * *", *, attempt="1", error=None):
        env = {"GH_REPO": REPO, "SCHEDULER_RUN_ID": PARENT_ID, "SCHEDULER_EVENT": github.event,
               "SCHEDULER_CRON": cron, "V2_CODE": CODE, "GITHUB_STEP_SUMMARY": "summary.md",
               "GITHUB_RUN_ATTEMPT": attempt}
        output = io.StringIO()
        summary = io.StringIO()

        def open_summary(path, mode, *, encoding):
            self.assertEqual((path, mode, encoding), (Path("summary.md"), "a", "utf-8"))
            return nullcontext(summary)

        with (patch.dict("os.environ", env, clear=True), patch("subprocess.run", github.run),
              patch("time.monotonic", lambda: github.now), patch("time.sleep", github.sleep),
              patch.object(Path, "open", open_summary), redirect_stdout(output)):
            if error:
                with self.assertRaisesRegex(SystemExit, error):
                    exec(SCRIPT, {})
            else:
                exec(SCRIPT, {})
        return output.getvalue(), summary.getvalue()

    def test_rechecks_initial_metadata_and_preserves_dispatch_inputs(self):
        github = FakeGitHub()
        github.metadata_delay = 155
        output, summary = self.invoke(github)
        self.assertEqual(github.posts, [{"ref": BRANCH, "return_run_details": True, "inputs": {
            "phase": "publish-live-v2", "audit_id": AUDIT, "publication_base": BASE,
            "publication_previous": DATA_HEAD, "publication_previous_manifest": sha256(github.manifest()).hexdigest(),
        }}])
        details = [when for when, route in github.calls if route == "actions/runs/456"]
        self.assertGreater(len([when for when in details if when < 155]), 1)
        self.assertIn('"child_id": 456', output)
        self.assertIn(f"success · {AUDIT}", summary)

    def test_metadata_mismatch_expires_after_grace_without_success(self):
        for attribute, value in (("metadata_delay", 181), ("bad_child_sha", True)):
            with self.subTest(attribute=attribute):
                github = FakeGitHub()
                setattr(github, attribute, value)
                _, summary = self.invoke(github, error="does not match the approved V2 publication")
                self.assertEqual(github.now, 180)
                self.assertEqual(len(github.posts), 1)
                self.assertEqual(summary, "")

    def test_lost_response_follows_run_when_the_list_is_delayed(self):
        github = FakeGitHub()
        github.lost_receipt = True
        github.list_delay = 250
        github.metadata_delay = 275
        output, summary = self.invoke(github)
        self.assertEqual(len(github.posts), 1)
        self.assertIn("Dispatch response unavailable", output)
        self.assertIn(f"success · {AUDIT}", summary)

    def test_unconfirmed_dispatch_times_out_without_another_post(self):
        github = FakeGitHub()
        github.lost_receipt = True
        github.list_delay = 4000
        _, summary = self.invoke(github, error="Dispatch outcome unconfirmed")
        self.assertEqual(github.now, 63 * 60)
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(summary, "")

    def test_recovery_waits_for_existing_placeholder(self):
        github = FakeGitHub()
        github.add_child(AUDIT)
        github.created_at = "2026-12-15T15:45:05+00:00"
        github.placeholder = True
        github.list_delay = 85
        github.metadata_delay = 120
        output, summary = self.invoke(github, "45 15 * * *")
        self.assertEqual(github.posts, [])
        self.assertIn('"disposition": "existing"', output)
        self.assertIn(f"success · {AUDIT}", summary)

    def test_completed_placeholder_does_not_allow_a_post(self):
        github = FakeGitHub()
        github.finish_at = 0
        github.add_child(AUDIT)
        github.placeholder = True
        github.list_delay = 181
        _, summary = self.invoke(github, error="GitHub run history is still incomplete")
        self.assertEqual(github.now, 180)
        self.assertEqual(github.posts, [])
        self.assertEqual(summary, "")

    def test_dispatch_rechecks_list_after_validating_publication_pointer(self):
        github = FakeGitHub()
        github.add_child(AUDIT)
        github.list_delay = 10
        github.pointer_delay = 10
        output, summary = self.invoke(github)
        self.assertEqual(github.posts, [])
        self.assertIn('"child_id": 456', output)
        self.assertIn('"disposition": "existing"', output)
        self.assertIn(f"success · {AUDIT}", summary)

    def test_child_that_does_not_finish_keeps_the_63_minute_budget(self):
        github = FakeGitHub()
        github.finish_at = 4000
        _, summary = self.invoke(github, error="Timed out while waiting")
        self.assertEqual(github.now, 63 * 60)
        self.assertEqual(len(github.posts), 1)
        self.assertEqual(summary, "")

    def test_dates_for_delayed_runs_and_cron_boundaries(self):
        for cron, created, day in (
            ("10 15 * * *", "2026-12-17T15:09:59Z", "2026-12-17"),
            ("10 15 * * *", "2026-12-17T15:10:00Z", "2026-12-18"),
            ("10 15 * * *", "2026-12-17T19:10:00Z", "2026-12-18"),
            ("10 15 * * *", "2026-12-18T12:10:00Z", "2026-12-18"),
            ("45 15 * * *", "2026-12-17T15:44:59Z", "2026-12-17"),
            ("45 15 * * *", "2026-12-17T15:45:00Z", "2026-12-18"),
            ("45 15 * * *", "2026-12-17T19:45:00Z", "2026-12-18"),
            ("45 15 * * *", "2026-12-18T12:45:00Z", "2026-12-18"),
        ):
            with self.subTest(cron=cron, created=created):
                github = FakeGitHub()
                github.created_at = created
                self.invoke(github, cron)
                self.assertEqual([post["inputs"]["audit_id"] for post in github.posts], [f"cloud-kst-{day}"])
                previous = (datetime.fromisoformat(day) - timedelta(days=1)).date().isoformat()
                self.assertEqual(set(github.created_filters), {f">={previous}T15:00:00Z"})

    def test_manual_workflow_keeps_parent_run_audit(self):
        github = FakeGitHub()
        github.event = "workflow_dispatch"
        _, summary = self.invoke(github, "")
        self.assertEqual([post["inputs"]["audit_id"] for post in github.posts], [f"cloud-check-{PARENT_ID}"])
        self.assertIn(f"success · cloud-check-{PARENT_ID}", summary)

    def test_successful_first_run_is_reused_by_recovery(self):
        github = FakeGitHub()
        self.invoke(github)
        github.created_at = "2026-12-15T15:45:05Z"
        output, summary = self.invoke(github, "45 15 * * *")
        self.assertEqual([post["inputs"]["audit_id"] for post in github.posts], [AUDIT])
        self.assertIn('"child_id": 456', output)
        self.assertIn('"disposition": "existing"', output)
        self.assertIn(f"success · {AUDIT}", summary)

    def test_failure_dispatches_and_reuses_one_retry(self):
        github = FakeGitHub()
        github.now = github.finish_at
        github.add_child(AUDIT, "failure")
        github.created_at = "2026-12-15T15:45:05Z"
        _, summary = self.invoke(github, "45 15 * * *")
        retry_audit = AUDIT + "-retry"
        self.assertIn(f"success · {retry_audit}", summary)
        github.children[457] = (retry_audit, "failure", github.children[457][2])
        output, summary = self.invoke(github, "45 15 * * *", attempt="2", error="concluded failure")
        self.assertEqual([post["inputs"]["audit_id"] for post in github.posts], [retry_audit])
        self.assertIn('"child_id": 457', output)
        self.assertIn(f"failure · {retry_audit}", summary)

    def test_rerun_with_no_visible_dispatch_cannot_post(self):
        github = FakeGitHub()
        self.invoke(github, attempt="2", error="may only follow an existing V2 dispatch")
        self.assertEqual(github.posts, [])

    def test_wrong_sha_on_failed_existing_run_cannot_trigger_retry(self):
        github = FakeGitHub()
        github.now = github.finish_at
        github.add_child(AUDIT, "failure")
        github.bad_child_sha = True
        self.invoke(github, error="does not match the approved V2 publication")
        self.assertEqual(github.posts, [])

    def test_invalid_previous_pointer_prevents_dispatch(self):
        github = FakeGitHub()
        github.corrupt_pointer = True
        _, summary = self.invoke(github, error="previous V2 snapshot failed verification")
        self.assertEqual(github.posts, [])
        self.assertEqual(summary, "")
