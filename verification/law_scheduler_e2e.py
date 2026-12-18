"""Exercise the scheduler with real GitHub calls and a pinned isolated publication."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from time import monotonic, sleep
from urllib.parse import urlencode

from verification import law_attachment_carry as carry
from law_attachment_daily import SLOT_LIMIT
from law_live_publication import prepare_live
from law_publication import SCHEDULER_LIVE_DATA_REF, git, previous_pointer, publish, remote_commit, verify_public
from law_publication_checks import verify_no_secret
from law_release_package import COMMIT, encoded, file_record, read_json, require
from law_t25_live import collect, unpack


REPO = "kcgbck/bckprojectindex"
BRANCH = "codex/law-v22-batch-recovery"
WORKFLOW = "actions/workflows/update.yml"
PARENT_PATH = ".github/workflows/verify-law-scheduler-dispatch.yml"
PHASE = "publish-live-v2"
AUDIT_PREFIX = "cloud-scheduler-e2e-"
LIVE_AUDIT_PREFIX = "cloud-scheduler-live-"
LIVE_MARKER = "[scheduler-live-collect]"
DELAY_SECONDS = 20
SEED = "9430ed122230bbc5c1f1a3af53617771ef2ff2f7"
FIXTURE = "6e64a04f5060cc4be7151ff20df44115ea7dfdce"
SEED_MANIFEST = "8a89ab3706d519b6ce33b7e1784e83125a6825aa8fdf9a1330f939a48175552e"
FIXTURE_MANIFEST = "70dc84741768c3bc761c6ba99c40b02a307dc4ebdc82733e19f7a9d1f6569520"


def api(path, *flags, payload=None):
    command = ["gh", "api", "--hostname", "github.com", "-H", "X-GitHub-Api-Version: 2026-03-10",
               f"repos/{REPO}/{path}", *flags]
    result = subprocess.run(command, input=payload, capture_output=True, check=True, timeout=30)
    return json.loads(result.stdout) if result.stdout else {}


def checked_parent(parent_id, code, *, live=False):
    require(re.fullmatch(r"[1-9][0-9]*", parent_id), "Invalid scheduler trial ID")
    parent = api(f"actions/runs/{parent_id}")
    require(parent["id"] == int(parent_id) and parent["path"] == PARENT_PATH and parent["head_sha"] == code
            and parent["head_branch"] == BRANCH and parent["event"] == "push" and parent["run_attempt"] == 1,
            "Unexpected scheduler trial parent")
    if live:
        require(LIVE_MARKER in parent["head_commit"]["message"], "Parent did not authorize live collection")
        return f"codex/law-scheduler-live-{parent_id}-data"
    return f"codex/law-scheduler-e2e-{parent_id}-data"


def candidate_script(data_branch, workflow_id, *, live=False):
    raw = (Path(__file__).with_name("law-v22-main-update.yml")).read_text(encoding="utf-8")
    source = textwrap.dedent(raw.split("python3 - <<'PYTHON'\n", 1)[1]).removesuffix("PYTHON\n")
    replacements = {
        'branch = "codex/law-v2-publication"': f'branch = "{BRANCH}"',
        'data_branch = "codex/law-v2-published"': f'data_branch = "{data_branch}"',
        'parent["head_branch"] == "main"': 'parent["head_branch"] == branch',
        'parent["workflow_id"]': str(workflow_id),
        '"cloud-check-{parent_id}"': f'"{LIVE_AUDIT_PREFIX if live else AUDIT_PREFIX}{{parent_id}}"',
        'job.get("name") == "publish-v2"':
            'job.get("name") == "publish-scheduler-live"' if live else 'job.get("name") == "publish-scheduler-fixture"',
        "result = subprocess.run(command,": "result = trial_transport(command,",
    }
    for old, new in replacements.items():
        require(source.count(old) == 1, f"Scheduler trial wiring changed: {old}")
        source = source.replace(old, new)
    return compile(source, "law-v22-main-update.yml", "exec")


def parent_trial(parent_id, code, *, live=False):
    data_branch = checked_parent(parent_id, code, live=live)
    audit = (LIVE_AUDIT_PREFIX if live else AUDIT_PREFIX) + parent_id
    workflow = api(WORKFLOW)
    require(workflow["path"] == ".github/workflows/update.yml" and workflow["state"] == "active"
            and type(workflow["id"]) is int, "Unexpected child workflow")
    script = candidate_script(data_branch, workflow["id"], live=live)
    seed = api("git/refs", "--method", "POST", "--input", "-", payload=json.dumps({
        "ref": f"refs/heads/{data_branch}", "sha": SEED,
    }).encode())
    require(seed["ref"] == f"refs/heads/{data_branch}" and seed["object"]["sha"] == SEED,
            "Isolated predecessor was not created")
    os.environ.update(GH_REPO=REPO, SCHEDULER_RUN_ID=parent_id, SCHEDULER_EVENT="push", V2_CODE=code)
    posts, delayed, visible = 0, 0, 0
    dispatched_child = None
    metadata_after = None

    def trial_transport(command, **kwargs):
        nonlocal posts, delayed, visible, dispatched_child, metadata_after
        route = command[6].removeprefix(f"repos/{REPO}/")
        if "--method" in command:
            request = json.loads(kwargs["input"])
            require(posts == 0 and route == f"{WORKFLOW}/dispatches" and command[-4:] ==
                    ["--method", "POST", "--input", "-"] and request["ref"] == BRANCH
                    and request["inputs"]["phase"] == PHASE and request["inputs"]["audit_id"] == audit
                    and request["inputs"]["publication_previous"] == SEED
                    and request["inputs"]["publication_previous_manifest"] == SEED_MANIFEST,
                    "Unexpected or duplicate live dispatch")
            posts += 1
            result = subprocess.run(command, **kwargs)
            dispatched_child = json.loads(result.stdout)["workflow_run_id"]
            metadata_after = monotonic() + DELAY_SECONDS
            print(f"TRIAL_POST {posts} real child {dispatched_child}", flush=True)
            return result
        result = subprocess.run(command, **kwargs)
        if dispatched_child is not None and route == f"actions/runs/{dispatched_child}":
            if monotonic() < metadata_after:
                delayed += 1
                print(f"TRIAL_LOOKUP {dispatched_child}: delayed live response {delayed}", flush=True)
                # Withhold the authentic response long enough to exercise the parent's timeout handling.
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            visible += 1
        return result

    # Keep counters in the transport closure so the candidate executes its own dispatch and polling code.
    scope = {"trial_transport": trial_transport}
    exec(script, scope)
    query = urlencode({"branch": BRANCH, "event": "workflow_dispatch", "head_sha": code, "per_page": 100})
    pages = api(f"{WORKFLOW}/runs?{query}", "--paginate", "--slurp")
    matches = [row["id"] for page in pages for row in page["workflow_runs"]
               if row.get("display_title") == f"V2 validation / {PHASE} / {audit}"]
    require(posts == 1 and delayed >= 2 and visible > 0 and matches == [scope["child_id"]] == [dispatched_child],
            "Live dispatch or delayed metadata proof was incomplete")
    commit, manifest, digest = scope["verified_pointer"]()
    parents = api(f"git/commits/{commit}")["parents"]
    require(commit != SEED and [parent["sha"] for parent in parents] == [SEED]
            and json.loads(scope["content"]("latest.json", commit))["previous_commit"] == SEED,
            "Isolated pointer lacks a single verified successor")
    if live:
        require(manifest["collection_commit"] == code and manifest["coverage"]["laws"] == 178,
                "Latest pointer did not identify the live batch")
    else:
        require(commit == FIXTURE and digest == FIXTURE_MANIFEST, "The pinned fixture was not published")
    result = {"parent": int(parent_id), "child": dispatched_child, "audit": audit, "posts": posts,
              "delayed_reads": delayed, "delay_seconds": DELAY_SECONDS, "accepted_reads": visible,
              "ref": data_branch, "commit": commit, "previous": SEED, "manifest_sha256": digest,
              "mode": "live" if live else "fixture"}
    print("SCHEDULER_E2E " + json.dumps(result, sort_keys=True), flush=True)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
        print("SCHEDULER_E2E " + json.dumps(result, sort_keys=True), file=summary)


def publish_fixture(code):
    audit = os.environ["TRIAL_AUDIT"]
    require(audit.startswith(AUDIT_PREFIX), "Unexpected isolated trial audit")
    ref = "refs/heads/" + checked_parent(audit.removeprefix(AUDIT_PREFIX), code)
    repo = Path.cwd()
    require(os.environ["TRIAL_PREVIOUS"] == SEED and os.environ["TRIAL_MANIFEST"] == SEED_MANIFEST
            and remote_commit(repo, ref) == SEED, "Unexpected isolated predecessor")
    with TemporaryDirectory() as folder:
        for commit, manifest_sha in ((SEED, SEED_MANIFEST), (FIXTURE, FIXTURE_MANIFEST)):
            snapshot = Path(folder) / commit
            unpack(repo, commit, snapshot)
            meta = read_json(snapshot / "manifest.json")
            verified = verify_public(snapshot, meta["base_commit"], file_record(snapshot / "laws_data.json")["sha256"],
                                     manifest_sha, published=True)
            require(verified["coverage"]["laws"] == 178, "Fixture coverage changed")
            if commit == FIXTURE:
                require(read_json(snapshot / "latest.json")["previous_commit"] == SEED
                        and len(list((snapshot / "laws_consolidated").glob("*.txt"))) == 11,
                        "Fixture predecessor or NotebookLM collection changed")
    require(DEPLOY_TARGET.fullmatch(ref) and remote_commit(repo, ref) == SEED, "Publication target drifted")
    # unpack() fetches each fixture at depth one, so Git cannot yet see the fast-forward relationship.
    git(repo, "fetch", "--no-tags", "--depth=2", "origin", FIXTURE)
    require(git(repo, "rev-parse", f"{FIXTURE}^").decode().strip() == SEED
            and remote_commit(repo, ref) == SEED, "Unverified fast-forward for the isolated fixture")
    git(repo, "push", "--no-follow-tags", "origin", f"{FIXTURE}:{ref}")
    pointer = previous_pointer(repo, FIXTURE, ref)
    require(remote_commit(repo, ref) == FIXTURE and pointer["manifest_sha256"] == FIXTURE_MANIFEST
            and previous_pointer(repo, SEED, ref)["manifest_sha256"] == SEED_MANIFEST,
            "Fixture publication could not be verified")


DEPLOY_TARGET = re.compile(r"refs/heads/codex/law-scheduler-e2e-[1-9][0-9]*-data")


def carry_run_status(run):
    row = api(f"actions/runs/{run}")
    require(row.get("path") == ".github/workflows/update.yml" and row.get("head_branch") == BRANCH
            and row.get("event") == "workflow_dispatch" and row.get("run_attempt") == 1
            and row.get("display_title") == f"V2 validation / {PHASE} / {carry.AUDIT}",
            "Unexpected previous attachment trial")
    return row


def wait_for_law_service():
    # This runs inside the 35-minute attachment window, before ~20 minutes of collection.
    deadline = monotonic() + 10 * 60
    # Use the same verified TLS handshake as the P04 connectivity diagnostic.
    probe = ["openssl", "s_client", "-brief", "-verify_return_error",
             "-connect", "www.law.go.kr:443", "-servername", "www.law.go.kr"]
    while (remaining := deadline - monotonic()) > 0:
        try:
            result = subprocess.run(probe, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=min(15, remaining))
            if result.returncode == 0 and monotonic() <= deadline:
                return
        except subprocess.TimeoutExpired:
            pass
        sleep(max(0, min(3 * 60, deadline - monotonic())))
    raise ValueError("Law service did not recover within 10 minutes before attachment collection")


def publish_collected(code):
    audit = os.environ["TRIAL_AUDIT"]
    require(audit == carry.AUDIT and os.environ["TRIAL_CODE"] == code,
            "Unexpected isolated attachment continuation trial")
    ref, predecessor, prior_manifest = carry.DATA_REF, carry.PREVIOUS, carry.PREVIOUS_MANIFEST
    repo = Path.cwd()
    require(SCHEDULER_LIVE_DATA_REF.fullmatch(ref) and os.environ["TRIAL_PREVIOUS"] == predecessor
            and os.environ["TRIAL_MANIFEST"] == prior_manifest and remote_commit(repo, ref) == predecessor,
            "Unexpected live collection predecessor")
    secret = os.environ.get("LAW_API_KEY")
    require(secret, "Missing law service credential")
    workspace = Path(os.environ["RUNNER_TEMP"]) / "scheduler-collection"
    workspace.mkdir()
    previous, batch, future, candidate, archives, scratch = (
        workspace / part for part in ("previous", "batch", "future.json", "candidate", "archives", "publish"))
    unpack(repo, predecessor, previous)
    base = read_json(previous / "manifest.json")["base_commit"]
    require(os.environ["TRIAL_BASE"] == base, "The scheduler selected a different baseline")
    verify_public(previous, base, file_record(previous / "laws_data.json")["sha256"],
                  prior_manifest, published=True)
    with carry.resumed_ledger(repo, previous, os.environ["GITHUB_RUN_ID"],
                             lookup_run=carry_run_status) as (daily, state, evidence):
        wait_for_law_service()
        collect(batch, future)
        carry.require_unchanged_completed(previous, batch, evidence[3])
        report = prepare_live(batch, previous, candidate, code, predecessor, base, prior_manifest,
                              hwp_tools=Path(os.environ["RUNNER_TEMP"]) / "hwp-tools", future_input=future,
                              release_directory=Path(os.environ["RUNNER_TEMP"]) / "releases",
                              daily=daily, source_package=archives)
        budget = daily.report()
        proof_carry = carry.carry_result(daily, state, evidence, candidate)
    proof_carry["ledger_commit"] = state.commit
    live = report["live"]
    require(live["source_count"] == live["fetched_count"] == live["notebooklm_source_count"] == 178
            and live["notebooklm_count"] == 11 and budget["requests"] <= SLOT_LIMIT, "Live coverage or budget mismatch")
    hashes = {name: file_record(archives / name)["sha256"] for name in live["hashes"]}
    require(hashes == live["hashes"], "Collected ZIP or manifest hash mismatch")
    verify_no_secret(candidate, secret)
    verify_no_secret(archives, secret)
    verified = verify_public(candidate, base, report["batch_sha256"], report["manifest_sha256"])
    require(verified["coverage"]["laws"] == 178
            and len(list((candidate / "laws_consolidated").glob("*.txt"))) == 11, "Incomplete publication candidate")
    scratch.mkdir()
    receipt = publish(repo, candidate, verified, predecessor, scratch, target=ref)
    commit = receipt["commit"]
    pointer = previous_pointer(repo, commit, ref)
    require(receipt["result"] == "PUBLISHED" and remote_commit(repo, ref) == commit
            and pointer["previous_commit"] == predecessor and pointer["manifest_sha256"] == report["manifest_sha256"]
            and previous_pointer(repo, predecessor, ref)["manifest_sha256"] == prior_manifest,
            "Live publication did not preserve its predecessor or update latest")
    proof = {"audit": audit, "run": int(os.environ["GITHUB_RUN_ID"]), "ref": ref.removeprefix("refs/heads/"),
             "previous": predecessor, "commit": commit, "manifest_sha256": pointer["manifest_sha256"],
             "batch_sha256": report["batch_sha256"], "zip_hashes": hashes,
             "sources": live["fetched_count"], "notebooklm": live["notebooklm_count"], "budget": budget,
             "attachment_carry": proof_carry}
    (workspace / "receipt.json").write_bytes(encoded(proof))
    print("SCHEDULER_COLLECTED " + json.dumps(proof, sort_keys=True), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("parent", "publish", "collect"))
    mode = parser.parse_args().mode
    code = os.environ["GITHUB_SHA"]
    require(os.environ["GITHUB_REPOSITORY"] == REPO and os.environ["GITHUB_REF"] == f"refs/heads/{BRANCH}"
            and os.environ["GITHUB_RUN_ATTEMPT"] == "1" and COMMIT.fullmatch(code)
            and git(Path.cwd(), "rev-parse", "HEAD").decode().strip() == code, "Unapproved scheduler trial")
    require(os.environ["GITHUB_EVENT_NAME"] == ("push" if mode == "parent" else "workflow_dispatch"),
            "Unexpected scheduler trial trigger")
    if mode == "parent":
        parent_trial(os.environ["GITHUB_RUN_ID"], code, live=os.environ.get("TRIAL_KIND") == "live")
    elif mode == "publish":
        publish_fixture(code)
    else:
        publish_collected(code)


if __name__ == "__main__":
    main()
