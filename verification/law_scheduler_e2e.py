"""Exercise the scheduler with real GitHub calls and a pinned isolated publication."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from time import monotonic
from urllib.parse import urlencode

from law_publication import git, previous_pointer, remote_commit, verify_public
from law_release_package import COMMIT, file_record, read_json, require
from law_t25_live import unpack


REPO = "kcgbck/bckprojectindex"
BRANCH = "codex/law-v22-batch-recovery"
WORKFLOW = "actions/workflows/update.yml"
PARENT_PATH = ".github/workflows/verify-law-scheduler-dispatch.yml"
PHASE = "publish-live-v2"
AUDIT_PREFIX = "cloud-scheduler-e2e-"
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


def checked_parent(parent_id, code):
    require(re.fullmatch(r"[1-9][0-9]*", parent_id), "Invalid scheduler trial ID")
    parent = api(f"actions/runs/{parent_id}")
    require(parent["id"] == int(parent_id) and parent["path"] == PARENT_PATH and parent["head_sha"] == code
            and parent["head_branch"] == BRANCH and parent["event"] == "push" and parent["run_attempt"] == 1,
            "Unexpected scheduler trial parent")
    return f"codex/law-scheduler-e2e-{parent_id}-data"


def candidate_script(data_branch, workflow_id):
    raw = (Path(__file__).with_name("law-v22-main-update.yml")).read_text(encoding="utf-8")
    source = textwrap.dedent(raw.split("python3 - <<'PYTHON'\n", 1)[1]).removesuffix("PYTHON\n")
    replacements = {
        'branch = "codex/law-v2-publication"': f'branch = "{BRANCH}"',
        'data_branch = "codex/law-v2-published"': f'data_branch = "{data_branch}"',
        'parent["head_branch"] == "main"': 'parent["head_branch"] == branch',
        'parent["workflow_id"]': str(workflow_id),
        '"cloud-check-{parent_id}"': f'"{AUDIT_PREFIX}{{parent_id}}"',
        'job.get("name") == "publish-v2"': 'job.get("name") == "publish-scheduler-fixture"',
        "result = subprocess.run(command,": "result = trial_transport(command,",
    }
    for old, new in replacements.items():
        require(source.count(old) == 1, f"Scheduler trial wiring changed: {old}")
        source = source.replace(old, new)
    return compile(source, "law-v22-main-update.yml", "exec")


def parent_trial(parent_id, code):
    data_branch = checked_parent(parent_id, code)
    audit = AUDIT_PREFIX + parent_id
    workflow = api(WORKFLOW)
    require(workflow["path"] == ".github/workflows/update.yml" and workflow["state"] == "active"
            and type(workflow["id"]) is int, "Unexpected child workflow")
    script = candidate_script(data_branch, workflow["id"])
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
    commit, _, digest = scope["verified_pointer"]()
    parents = api(f"git/commits/{commit}")["parents"]
    require(commit == FIXTURE and digest == FIXTURE_MANIFEST and [parent["sha"] for parent in parents] == [SEED],
            "Isolated pointer lacks a single verified successor")
    result = {"parent": int(parent_id), "child": dispatched_child, "audit": audit, "posts": posts,
              "delayed_reads": delayed, "delay_seconds": DELAY_SECONDS, "accepted_reads": visible,
              "ref": data_branch, "commit": commit, "previous": SEED, "manifest_sha256": digest}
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("parent", "publish"))
    mode = parser.parse_args().mode
    code = os.environ["GITHUB_SHA"]
    require(os.environ["GITHUB_REPOSITORY"] == REPO and os.environ["GITHUB_REF"] == f"refs/heads/{BRANCH}"
            and os.environ["GITHUB_RUN_ATTEMPT"] == "1" and COMMIT.fullmatch(code)
            and git(Path.cwd(), "rev-parse", "HEAD").decode().strip() == code, "Unapproved scheduler trial")
    require(os.environ["GITHUB_EVENT_NAME"] == ("push" if mode == "parent" else "workflow_dispatch"),
            "Unexpected scheduler trial trigger")
    if mode == "parent":
        parent_trial(os.environ["GITHUB_RUN_ID"], code)
    else:
        publish_fixture(code)


if __name__ == "__main__":
    main()
