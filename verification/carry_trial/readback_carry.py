"""Read and verify the one-shot GitHub runner receipt and both persistent refs."""

import argparse
from base64 import b64decode
from collections import Counter
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import quote, urlencode


REPO = "kcgbck/bckprojectindex"
AUDIT = "cloud-scheduler-carry-2026-12-19"
BRANCH = "codex/law-v22-batch-recovery"
LEDGER = "codex/law-scheduler-carry-ledger-r2"
DATA = "codex/law-scheduler-live-49658198683-data"
PREVIOUS = "2e23bd9a86ebdce69d5ba05f5aa4bb7ba7239c1d"
UTC_START = "2026-12-18T22:10:00Z"
PREVIOUS_DAY = "2026-12-16"
TRIAL_DAY = "2026-12-19"


def gh(*args):
    return subprocess.run(["gh", *args], check=True, capture_output=True, timeout=120).stdout


def api(path, *args):
    return json.loads(gh("api", f"repos/{REPO}/{path}", *args))


def head(branch):
    return api("branches/" + quote(branch, safe=""))["commit"]["sha"]


def file_at(name, ref):
    file = api("contents/" + name + "?" + urlencode({"ref": ref}))
    assert file["encoding"] == "base64"
    return b64decode(file["content"])


def run_status(code):
    query = urlencode({"branch": BRANCH, "head_sha": code, "event": "workflow_dispatch",
                       "created": ">=" + UTC_START, "per_page": 100})
    pages = api("actions/workflows/255148911/runs?" + query, "--paginate", "--slurp")
    start = datetime.fromisoformat(UTC_START)
    runs = [run for page in pages for run in page["workflow_runs"]
            if run["display_title"] == "V2 validation / publish-live-v2 / " + AUDIT
            and datetime.fromisoformat(run["created_at"]) >= start]
    assert len(runs) <= 1, "More than one isolated live run"
    if not runs:
        return {"state": "not-dispatched"}
    run, = runs
    assert run["head_sha"] == code and run["head_branch"] == BRANCH and run["run_attempt"] == 1
    assert run["path"] == ".github/workflows/update.yml"
    return {"state": run["status"], "conclusion": run["conclusion"], "id": run["id"], "url": run["html_url"]}


def verify_ledger(receipt, historical, state):
    proof = receipt["attachment_carry"]
    assert state["grant"] is None and state["phase"] == "carry-checked"
    history = state["receipts"]
    assert history and len({entry["run"] for entry in history}) == len(history)
    for i, entry in enumerate(history):
        expected = {
            "run": entry["run"], "previous": PREVIOUS, "inherited": proof["inherited_ledger"],
        }
        if i > 0:
            expected["replaces_failed_run"] = history[i - 1]["run"]
        if i == len(history) - 1:
            expected["run"] = receipt["run"]
            expected["carry"] = {key: value for key, value in proof.items() if key != "ledger_commit"}
        assert entry == expected
    # The latest checkpoint keeps requests from its day and the previous day.
    # The measured 12/16 charges are preserved in the inherited checkpoint.
    historical_charges = Counter(row[0] for row in historical["requests"])
    charges = Counter(row[0] for row in state["rows"]["requests"])
    wire = {row[2] for row in state["rows"]["requests"] if row[0] == TRIAL_DAY}
    earlier = {row[0]: row for row in historical["work"]}
    later = {row[0]: row for row in state["rows"]["work"]}
    waiting = {seq for seq, row in earlier.items() if row[3] == "PENDING"}
    done = {seq for seq, row in earlier.items() if row[3] == "DONE"}
    assert len(waiting) == proof["carry_inherited"] == 401 and len(done) == proof["prior_completed"] == 73
    assert waiting <= later.keys() and done.isdisjoint(wire) and proof["prior_completed_rerequested"] == 0
    assert len(waiting & wire) == proof["carry_attempted"]
    assert all(later[seq][3] == "DONE" and later[seq][6] == earlier[seq][6] for seq in done)
    assert historical_charges == {PREVIOUS_DAY: 96}
    assert 0 < charges[TRIAL_DAY] == receipt["budget"]["run_requests"] == receipt["budget"]["requests"] <= 96
    assert charges == {TRIAL_DAY: receipt["budget"]["run_requests"]}
    assert historical_charges + charges == proof["requests_by_kst_date"]


def verify(result, output, code):
    run_id = result["id"]
    assert result["conclusion"] == "success"
    artifact = output / f"actions-{run_id}"
    if not artifact.exists():
        gh("run", "download", str(run_id), "--repo", REPO, "--name", "isolated-scheduler-live-proof",
           "--dir", str(artifact))
    receipt = json.loads((artifact / "receipt.json").read_bytes())
    assert receipt["run"] == run_id and receipt["ref"] == DATA and receipt["previous"] == PREVIOUS
    assert receipt["sources"] == 178 and receipt["notebooklm"] == 11
    for name, digest in receipt["zip_hashes"].items():
        assert Path(name).name == name and sha256((artifact / "archives" / name).read_bytes()).hexdigest() == digest
    proof = receipt["attachment_carry"]
    historical = json.loads(file_at("ledger.json", proof["inherited_ledger"]))["rows"]
    ledger_commit = head(LEDGER)
    assert ledger_commit == proof["ledger_commit"]
    raw = file_at("ledger.json", ledger_commit)
    meta = json.loads(file_at("manifest.json", ledger_commit))
    assert sha256(raw).hexdigest() == meta["sha256"] and meta["stream"] == PREVIOUS
    verify_ledger(receipt, historical, json.loads(raw))
    commit = head(DATA)
    assert receipt["commit"] == commit
    previous = json.loads(file_at("latest.json", PREVIOUS))
    latest = json.loads(file_at("latest.json", commit))
    manifest = file_at("manifest.json", commit)
    assert latest["previous_commit"] == PREVIOUS and latest["previous_snapshot_id"] == previous["snapshot_id"]
    assert latest["manifest_sha256"] == receipt["manifest_sha256"] == sha256(manifest).hexdigest()
    assert json.loads(manifest)["collection_commit"] == code
    return result | {"verified": True, "receipt": receipt}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("code")
    parser.add_argument("output", type=Path)
    parser.add_argument("--status-only", action="store_true")
    args = parser.parse_args()
    assert re.fullmatch("[0-9a-f]{40}", args.code)
    pending = run_status(args.code)
    if args.status_only or pending["state"] != "completed" or pending.get("conclusion") != "success":
        print(json.dumps(pending, sort_keys=True))
        return
    report = verify(pending, args.output, args.code)
    (args.output / "github-carry-result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    main()
