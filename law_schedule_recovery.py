"""Reconcile GitHub scheduler runs with their exact published V2 snapshots."""
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlencode

CODE_BRANCH = "codex/law-v2-publication"
DATA_BRANCH = "codex/law-v2-published"
WORKFLOW = "actions/workflows/update.yml"
PHASE = "publish-live-v2"
CHECK = "Verify the public files before artifact upload"
UPLOAD = "Upload the verified public artifact"
PUBLISH = "Publish the verified snapshot and pointer together"
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
READ_ERRORS = (OSError, subprocess.SubprocessError, ValueError)


class Unverified(RuntimeError):
    """The result cannot be safely acted on."""


def require(condition, message):
    if not condition:
        raise Unverified(message)


def head(api, branch):
    result = api(f"git/ref/heads/{branch}")
    commit = result.get("object", {}).get("sha", "")
    require(result.get("ref") == f"refs/heads/{branch}" and COMMIT.fullmatch(commit),
            f"Invalid branch metadata: {branch}")
    return commit


def contents(api, filename, commit):
    item = api(f"contents/{filename}?ref={commit}")
    require(item.get("encoding") == "base64", f"Unexpected encoding: {filename}")
    return base64.b64decode("".join(item["content"].split()), validate=True)


def pointer_at(api, commit):
    pointer = json.loads(contents(api, "latest.json", commit))
    raw = contents(api, "manifest.json", commit)
    manifest = json.loads(raw)
    require(pointer.get("schema_version") == manifest.get("schema_version") == 1
            and pointer.get("snapshot_id") == manifest.get("snapshot_id")
            and DIGEST.fullmatch(pointer.get("snapshot_id", ""))
            and pointer.get("manifest_sha256") == sha256(raw).hexdigest()
            and COMMIT.fullmatch(manifest.get("base_commit", "")),
            f"Unverified pointer or manifest at {commit}")
    return pointer, manifest


def pages(api, endpoint, key):
    batches = api(endpoint, "--paginate", "--slurp")
    require(isinstance(batches, list) and batches, "Empty or invalid pagination response")
    rows = [item for page in batches for item in page[key]]
    total = batches[0]["total_count"]
    require(total <= 1000 and len(rows) == total
            and len({row["id"] for row in rows}) == total, "Incomplete or unstable GitHub search")
    return rows


@dataclass(frozen=True)
class Batch:
    day: str
    audit: str
    code: str

    @property
    def title(self):
        return f"V2 validation / {PHASE} / {self.audit}"

    def check(self, run, run_id):
        expected = {"id": run_id, "head_branch": CODE_BRANCH, "head_sha": self.code,
                    "event": "workflow_dispatch", "path": ".github/workflows/update.yml",
                    "display_title": self.title}
        missing = []
        for field, value in expected.items():
            observed = run.get(field)
            if observed in (None, ""):
                missing.append(field)
            else:
                require(observed == value, f"Run {run_id} approval mismatch: {field}")
        require(not run.get("created_at") or
                datetime.fromisoformat(run["created_at"]).date().isoformat() >= self.day,
                f"Run {run_id} approval mismatch: created_at")
        if not run.get("created_at"):
            missing.append("created_at")
        return missing

    def find(self, api):
        query = urlencode({"branch": CODE_BRANCH, "event": "workflow_dispatch",
                           "created": f">={self.day}T00:00:00Z", "per_page": 100})
        runs = pages(api, f"{WORKFLOW}/runs?{query}", "workflow_runs")
        matches = [run for run in runs if run.get("display_title") == self.title]
        require(len(matches) <= 1, f"Ambiguous runs for {self.audit}")
        # A just-created run can appear in the list before its title is available.
        require(matches or all(run.get("display_title") for run in runs),
                f"Run title is still unavailable for {self.audit}")
        return matches[0]["id"] if matches else None


def poll(read, pause, reason, attempts=12):
    for attempt in range(attempts):
        try:
            result = read()
            if result is not None:
                return result
        except READ_ERRORS:
            if attempt == attempts - 1:
                raise Unverified(reason) from None
        if attempt < attempts - 1:
            pause(5)
    raise Unverified(reason)


def approved_run(api, batch, run_id, pause):
    missing = []

    def read():
        run = api(f"actions/runs/{run_id}")
        missing[:] = batch.check(run, run_id)
        for field in ("status", "run_attempt"):
            if not run.get(field):
                missing.append(field)
        if run.get("status") == "completed" and not run.get("conclusion"):
            missing.append("conclusion")
        return None if missing else run

    try:
        return poll(read, pause, f"Run {run_id} approval metadata unavailable")
    except Unverified as error:
        if missing and str(error).endswith("metadata unavailable"):
            raise Unverified(f"Run {run_id} missing approval fields: {', '.join(missing)}") from None
        raise


def step(job, name):
    return next((item for item in job.get("steps", []) if item.get("name") == name), {})


def jobs_for(api, run):
    run_id, attempt = run["id"], run["run_attempt"]
    require(type(attempt) is int and attempt > 0, f"Invalid attempt for {run_id}")
    rows = pages(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100", "jobs")
    jobs = {}
    for row in rows:
        require(row.get("run_id") == run_id and row.get("head_sha") == run["head_sha"]
                and row["name"] not in jobs, f"Unverified jobs for run {run_id}")
        jobs[row["name"]] = row
    return jobs


def publish_log(log):
    # The approved publisher writes these environment values and the push result
    # in its own publish step. User-controlled console output is not consulted.
    log = re.sub(r"\x1b\[[0-9;]*m", "", log)
    text = "\n".join(line.partition(" ")[2] for line in log.splitlines())
    fields = {}
    for name, pattern in (("CURRENT", COMMIT), ("BASE", COMMIT), ("BATCH", DIGEST), ("MANIFEST", DIGEST)):
        values = re.findall(rf"^  EXPECTED_{name}: ({pattern.pattern})\s*$", text, re.M)
        require(len(values) == 1, f"Missing or duplicate publish evidence: EXPECTED_{name}")
        fields[name.lower()] = values[0]
    pushes = re.findall(rf"^ +[0-9a-f]+\.\.[0-9a-f]+ +({COMMIT.pattern}) -> {re.escape(DATA_BRANCH)}\s*$", text, re.M)
    require(len(pushes) <= 1, "Multiple data updates in a single publish step")
    return fields, pushes[0] if pushes else fields["current"]


def verify_result(api, raw, verify_payload, batch, run):
    jobs = jobs_for(api, run)
    prepared, publisher = jobs.get("prepare-publication-artifact", {}), jobs.get("publish-v2", {})
    publish_step = step(publisher, PUBLISH)
    require(prepared.get("conclusion") == publisher.get("conclusion") == "success"
            and all(step(prepared, name).get("conclusion") == "success" for name in (CHECK, UPLOAD))
            and publish_step.get("conclusion") == "success", "Missing verified publication steps")
    fields, commit = publish_log(raw(f"actions/jobs/{publisher['id']}/steps/{publish_step['number']}/logs"))
    pointer, manifest = pointer_at(api, commit)
    previous, _ = pointer_at(api, fields["current"])
    require(pointer["manifest_sha256"] == fields["manifest"] and manifest["base_commit"] == fields["base"]
            and manifest.get("batch_sha256") == fields["batch"]
            and manifest.get("collection_commit") == batch.code
            and manifest.get("coverage", {}).get("laws") == 178
            and sum(re.fullmatch(r"laws_consolidated/[^/]+\.txt", name) is not None
                    for name in manifest.get("files", {})) == 11,
            f"Publication proof mismatch for run {run['id']}")
    if commit != fields["current"]:
        parents = api(f"git/commits/{commit}").get("parents", [])
        require([parent["sha"] for parent in parents] == [fields["current"]]
                and pointer.get("previous_commit") == fields["current"]
                and pointer.get("previous_snapshot_id") == previous["snapshot_id"],
                "Publication predecessor mismatch")
    elif pointer != previous:
        raise Unverified("Identical snapshot proof mismatch")
    verify_payload(batch.code, commit, fields)
    return {"audit_id": batch.audit, "child_id": run["id"], "commit": commit,
            "snapshot_id": pointer["snapshot_id"], "manifest_sha256": fields["manifest"],
            "result": "ALREADY_CURRENT" if commit == fields["current"] else "PUBLISHED"}


def track(api, raw, verify_payload, batch, run_id, pause, clock):
    deadline = clock() + 63 * 60
    while clock() < deadline:
        run = approved_run(api, batch, run_id, pause)
        if run["status"] == "completed":
            if run["conclusion"] == "success":
                return run, verify_result(api, raw, verify_payload, batch, run)
            return run, None
        pause(30)
    raise Unverified(f"Run {run_id} still pending at the observation deadline")


def dispatch(api, batch, pause):
    require(head(api, CODE_BRANCH) == batch.code, "Approved source branch moved")
    current = head(api, DATA_BRANCH)
    pointer, manifest = pointer_at(api, current)
    require(head(api, CODE_BRANCH) == batch.code, "Approved source branch moved before dispatch")
    request = {"ref": CODE_BRANCH, "return_run_details": True, "inputs": {
        "phase": PHASE, "audit_id": batch.audit, "publication_base": manifest["base_commit"],
        "publication_previous": current, "publication_previous_manifest": pointer["manifest_sha256"],
    }}
    try:
        response = api(f"{WORKFLOW}/dispatches", "--method", "POST", "--input", "-",
                       payload=json.dumps(request).encode())
    except READ_ERRORS:
        response = {}
    run_id = response.get("workflow_run_id")
    if type(run_id) is int and run_id > 0:
        return run_id
    return poll(lambda: batch.find(api), pause, f"Dispatch outcome unverified for {batch.audit}")


def run_scheduler(api, raw, verify_payload, parent_id, event, code, *, pause=sleep, clock=monotonic):
    require(COMMIT.fullmatch(code), "Invalid approved source SHA")
    parent = api(f"actions/runs/{parent_id}")
    require(parent.get("event") == event and parent.get("head_branch") == "main"
            and event in ("schedule", "workflow_dispatch"), "Unexpected scheduler run")
    created = datetime.fromisoformat(parent["created_at"]).astimezone(timezone.utc)
    day = (created - timedelta(hours=14) if event == "schedule" else created).date().isoformat()
    audit = f"cloud-kst-{day}" if event == "schedule" else f"cloud-check-{parent_id}"
    batch, retry = Batch(day, audit, code), Batch(day, f"{audit}-retry", code)
    run_id = batch.find(api)
    if run_id is None and event == "schedule":
        # Recover an already-existing retry even if the first run disappeared.
        retry_id = retry.find(api)
        if retry_id is not None:
            batch, run_id = retry, retry_id
    if run_id is None:
        run_id = dispatch(api, batch, pause)
    run, proof = track(api, raw, verify_payload, batch, run_id, pause, clock)
    if proof is not None:
        return proof
    if event == "schedule" and batch != retry:
        retry_id = retry.find(api)
        if retry_id is None and run["conclusion"] == "timed_out":
            # A timeout can be retried only while publication demonstrably never ran.
            publisher = jobs_for(api, run).get("publish-v2", {})
            if publisher.get("conclusion") == "skipped" and not publisher.get("steps"):
                retry_id = dispatch(api, retry, pause)
        if retry_id is not None:
            run, proof = track(api, raw, verify_payload, retry, retry_id, pause, clock)
            if proof is not None:
                return proof
    raise Unverified(f"Run {run['id']} concluded {run['conclusion']}; verified publication unavailable")


def raw_api(path, *flags, payload=None):
    return subprocess.run(
        ["gh", "api", "--hostname", "github.com", "-H", "X-GitHub-Api-Version: 2026-03-10",
         f"repos/{os.environ['GH_REPO']}/{path}", *flags],
        input=payload, capture_output=True, check=True, timeout=45,
    ).stdout


def json_api(path, *flags, payload=None):
    raw = raw_api(path, *flags, payload=payload)
    return json.loads(raw) if raw else {}


def verify_payload(code, commit, fields):
    """Run the approved verifier on the committed bytes, including every file hash."""
    pinned_sources = ("law_publication.py", "law_release_package.py", "collect_law_attachments.py")
    with TemporaryDirectory(prefix="law-schedule-verify-") as folder:
        root = Path(folder)
        repo, package = root / "git", root / "published"
        endpoint = f"https://github.com/{os.environ['GH_REPO']}.git"

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=120).stdout

        repo.mkdir()
        package.mkdir()
        try:
            git("init", "--quiet")
            git("fetch", "--quiet", "--no-tags", "--depth=1", endpoint, code, commit)
            require(git("rev-parse", f"{code}^{{commit}}").decode().strip() == code
                    and git("rev-parse", f"{commit}^{{commit}}").decode().strip() == commit,
                    "Downloaded commit differs from requested SHA")
            for filename in pinned_sources:
                (root / filename).write_bytes(git("show", f"{code}:{filename}"))
            archive = root / "published.tar"
            git("archive", "-o", str(archive), commit)
            with tarfile.open(archive) as snapshot:
                snapshot.extractall(package, filter="data")
            runner = "from pathlib import Path; from law_publication import verify_public; import sys; verify_public(Path(sys.argv[1]), *sys.argv[2:], published=True)"
            subprocess.run(
                [sys.executable, "-B", "-c", runner, str(package), fields["base"], fields["batch"], fields["manifest"]],
                cwd=root, capture_output=True, check=True, timeout=120,
            )
        except (tarfile.TarError, *READ_ERRORS) as error:
            raise Unverified("Committed public package failed approved verification") from error


def main():
    try:
        proof = run_scheduler(
            json_api, lambda path: raw_api(path).decode("utf-8"), verify_payload,
            os.environ["SCHEDULER_RUN_ID"], os.environ["SCHEDULER_EVENT"], os.environ["V2_CODE"],
        )
    except (Unverified, KeyError, TypeError, *READ_ERRORS) as error:
        raise SystemExit(f"V2 publication unverified: {error}") from None
    print("CLOUD_V2_RESULT " + json.dumps(proof), flush=True)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print(f"V2 publication {proof['audit_id']} · run {proof['child_id']} · "
              f"{proof['result']} at {proof['commit']}", file=summary)


if __name__ == "__main__":
    main()
