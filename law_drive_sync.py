"""Verify a GitHub publication before auditing or updating its NotebookLM copies."""
import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess

from law_drive_api import Drive, DriveError, FOLDER, id_path
from law_release_package import BUNDLE_MAX, COMMIT, SHA256, encoded, file_record, read_json


POLICY = Path(__file__).resolve().parent / "config/law_drive_sync.json"
BUNDLE_PATH = re.compile(r"laws_consolidated/([^/\\]+\.txt)")
CHECKPOINT_MAX = 128 * 1024
TEXT_MIME = "text/plain"
JSON_MIME = "application/json"
WRITE_STATUSES = {"SYNCED", "VERIFIED_UNCHANGED", "RESTORED"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def checked(condition, category):
    if not condition:
        raise DriveError(category)


def size(item):
    value = str(item.get("size", ""))
    checked(value.isascii() and value.isdecimal(), "DRIVE_SIZE_UNAVAILABLE")
    return int(value)


def by_name(rows, name, empty=False):
    present = [row for row in rows if row["name"] == name]
    checked(len(present) == 1 or (empty and not present), "DRIVE_PATH_AMBIGUOUS")
    return present[0] if present else None


def scoped_folder(drive, parent, folder, name):
    value = by_name(drive.children(parent), name)
    checked(value["id"] == folder and value["mimeType"] == FOLDER and not value.get("trashed"),
            "UNAPPROVED_DRIVE_FOLDER")
    return id_path(folder)


def snapshot(folder, commit):
    checked(COMMIT.fullmatch(commit), "INVALID_SOURCE_COMMIT")
    checked(not any((folder / name).is_symlink() for name in ("manifest.json", "latest.json", "laws_consolidated")),
            "INVALID_SOURCE_POINTER")
    raw_manifest = (folder / "manifest.json").read_bytes()
    digest = sha256(raw_manifest).hexdigest()
    manifest = json.loads(raw_manifest)
    pointer = read_json(folder / "latest.json")
    snapshot_id = manifest["snapshot_id"]
    checked(pointer["schema_version"] == manifest["schema_version"] == 1 and
            pointer["manifest_sha256"] == digest and pointer["snapshot_id"] == snapshot_id and
            SHA256.fullmatch(snapshot_id), "INVALID_SOURCE_POINTER")
    bundles = {}
    for name, proof in manifest["files"].items():
        if not name.startswith("laws_consolidated/"):
            continue
        match = BUNDLE_PATH.fullmatch(name)
        checked(match and proof["bytes"] <= BUNDLE_MAX, "INVALID_BUNDLE_PATH")
        txt = folder / name
        checked(not txt.is_symlink() and file_record(txt) == proof and proof["bytes"] > 0, "INVALID_BUNDLE_HASH")
        raw = txt.read_bytes()
        checked(b"\x00" not in raw and raw.decode("utf-8").strip(), "INVALID_BUNDLE_TEXT")
        bundles[match[1]] = proof
    checked(bundles and len({name.casefold() for name in bundles}) == len(bundles), "BUNDLE_NAME_CONFLICT")
    actual = {p.name for p in (folder / "laws_consolidated").iterdir()}
    checked(actual == set(bundles), "BUNDLE_LIST_MISMATCH")
    return {"target_commit": commit, "snapshot_id": snapshot_id, "manifest_sha256": digest}, bundles


def available_space(quota):
    checked("limit" in quota and "usage" in quota, "QUOTA_UNAVAILABLE")
    return max(0, int(quota["limit"]) - int(quota["usage"]))


def audit(drive, policy, root):
    project = by_name(drive.children(root), policy["project_path"])
    checked(project["mimeType"] == FOLDER, "DRIVE_PATH_AMBIGUOUS")
    quota = drive.quota()
    paths = {}
    for name in (policy["legacy_folder"], policy["notebook_folder"]):
        directory = by_name(drive.children(project["id"]), name, empty=True)
        if directory is None:
            continue
        checked(directory["mimeType"] == FOLDER, "DRIVE_PATH_AMBIGUOUS")
        entries = list(drive.children(directory["id"]))
        trashed = list(drive.children(directory["id"], trash=True))
        blobs = [row for row in entries if "size" in row]
        by_hash = Counter(row.get("sha256Checksum") for row in blobs if row.get("sha256Checksum"))
        by_label = Counter(row["name"] for row in entries)
        pinned = []
        file_id = directory["id"]
        revision_errors = 0
        for row in blobs:
            try:
                pinned.extend(int(item["size"]) for item in drive.revisions(row["id"])
                              if item.get("keepForever") and "size" in item)
            except DriveError:
                revision_errors += 1
        paths[name] = {
            "folder_id": file_id, "files": len(entries), "blob_bytes": sum(map(size, blobs)),
            "duplicate_names": sum(count - 1 for count in by_label.values()),
            "duplicate_hashes": sum(count - 1 for count in by_hash.values()),
            "same_content_candidate_bytes": sum(size(next(row for row in blobs if row.get("sha256Checksum") == digest))
                                                * (count - 1) for digest, count in by_hash.items() if count > 1),
            "visible_project_trash_bytes": sum(size(row) for row in trashed if "size" in row),
            "versions_pinned_bytes": sum(pinned), "revision_errors": revision_errors,
            "backup_or_temp_count": sum(bool(re.search(r"(?i)backup|\.bak$|\.tmp$|백업|임시", row["name"]))
                                        for row in entries),
        }
    return {"state": "AUDITED", "at": utc_now(), "project_id": project["id"], "folders": paths,
            "usage_bytes": int(quota["usage"]), "quota_bytes": int(quota["limit"]) if "limit" in quota else None,
            "trash_bytes": int(quota["usageInDriveTrash"]) if "usageInDriveTrash" in quota else None}


def sync(drive, folder, target, proofs, destination, state_id, project, policy, still_latest, restore_anchor=None):
    drive.private_state(state_id, project)
    previous = json.loads(drive.read(state_id, CHECKPOINT_MAX))
    checked(isinstance(previous, dict), "DRIVE_CHECKPOINT_CONFLICT")
    if previous:
        checked(previous.get("destination") == destination, "DRIVE_CHECKPOINT_CONFLICT")
    if restore_anchor:
        former = previous.get("previous_success") or {}
        checked(previous.get("state") in {"PARTIAL", "RETRY_PENDING"} and
                (previous.get("target_commit") == restore_anchor or previous.get("restore_anchor") == restore_anchor)
                and all(former.get(field) == value for field, value in target.items()), "DRIVE_RESTORE_NOT_PROVEN")
    assert_latest = lambda: checked(still_latest(target["target_commit"]), "STALE_SOURCE_COMMIT")
    assert_latest()

    entries = list(drive.children(destination))
    counts = Counter(row["name"].casefold() for row in entries)
    checked(max(counts.values(), default=0) <= 1, "DRIVE_DUPLICATE_NAMES")
    files = {row["name"]: row for row in entries}
    checked(not any(name.casefold().endswith(".txt") and name not in proofs for name in files),
            "DRIVE_STALE_TXT_PRESENT")
    prior_plan = previous.get("plan", {}) if previous.get("target_commit") == target["target_commit"] else {}
    plan = {}
    for name, proof in proofs.items():
        old = files.get(name)
        old_id = old["id"] if old else None
        if name in prior_plan:
            checked((old is not None and prior_plan[name]["id"] == old_id) or
                    (old is None and prior_plan[name]["created"]), "DRIVE_FILE_ID_CHANGED")
        if old:
            checked(old.get("mimeType") == TEXT_MIME and old.get("capabilities", {}).get("canDownload"),
                    "DRIVE_UNEDITABLE_TXT")
            old_hash = old.get("sha256Checksum") or sha256(drive.read(old_id, BUNDLE_MAX)).hexdigest()
        else:
            old_hash = None
        needs_update = old_hash != proof["sha256"]
        if old and needs_update:
            checked(old["capabilities"].get("canEdit"), "DRIVE_UNEDITABLE_TXT")
        plan[name] = {"id": old_id or prior_plan.get(name, {}).get("id"),
                      "created": prior_plan.get(name, {}).get("created", not old),
                      "before_sha256": prior_plan.get(name, {}).get("before_sha256", old_hash),
                      "after_sha256": proof["sha256"], "done": not needs_update}
    project_bytes = sum(size(row) for row in entries if "size" in row)
    retained_bytes = sum(size(row) for name, row in files.items() if name not in proofs and "size" in row)
    candidate_bytes = sum(proof["bytes"] for proof in proofs.values())
    checked(retained_bytes + candidate_bytes + CHECKPOINT_MAX <= policy["active_bytes"], "PROJECT_QUOTA_BLOCKED")
    changing = [name for name, item in plan.items() if not item["done"]]
    transfer_bytes = sum(proofs[name]["bytes"] for name in changing)
    remaining = available_space(drive.quota())
    checked(remaining >= transfer_bytes + CHECKPOINT_MAX, "QUOTA_BLOCKED")
    state = target | {"state": "RETRY_PENDING", "destination": destination, "attempted_at": utc_now(),
                      "previous_success": previous.get("last_success") or previous.get("previous_success"),
                      "plan": plan, "files": len(proofs), "changed_files": len(changing),
                      "unchanged_files": len(proofs) - len(changing), "uploaded_files": 0, "failed_files": 0,
                      "uploaded_bytes": 0, "project_use_before": project_bytes, "quota_free_before": remaining,
                      "retry": True}
    if restore_anchor:
        state["restore_anchor"] = restore_anchor
    for name in changing:
        if plan[name]["id"] is None:
            plan[name]["id"] = drive.reserve()
    def checkpoint():
        assert_latest()
        raw = encoded(state)
        checked(len(raw) <= CHECKPOINT_MAX, "DRIVE_CHECKPOINT_TOO_LARGE")
        updated = drive.update(state_id, raw, JSON_MIME)
        checked(updated["id"] == state_id and drive.read(state_id, CHECKPOINT_MAX) == raw,
                "DRIVE_CHECKPOINT_MISMATCH")

    checkpoint()
    for name in changing:
        entry = plan[name]
        try:
            assert_latest()
            entry["started"] = True
            checkpoint()
            data = (folder / "laws_consolidated" / name).read_bytes()
            checked(sha256(data).hexdigest() == entry["after_sha256"], "INVALID_BUNDLE_HASH")
            item_id = entry["id"]
            current = by_name(drive.children(destination), name, empty=True)
            checked((current is not None and current["id"] == item_id) or
                    (current is None and entry["created"]), "DRIVE_FILE_ID_CHANGED")
            if current:
                result = drive.update(item_id, data, TEXT_MIME)
            else:
                result = drive.create(item_id, destination, name, data, TEXT_MIME)
            checked(result["id"] == item_id and sha256(drive.read(item_id, len(data))).hexdigest() == entry["after_sha256"],
                    "DRIVE_READBACK_MISMATCH")
            entry["done"] = True
            state["uploaded_files"] += 1
            state["uploaded_bytes"] += len(data)
            checkpoint()
        except DriveError as exc:
            state.update(state="PARTIAL", failed_files=1, last_error=exc.category)
            # This is private state. A failed checkpoint leaves the pre-write intent for the next run.
            try:
                checkpoint()
            except DriveError:
                pass
            return state

    try:
        final = list(drive.children(destination))
        checked({row["name"] for row in final if row["name"].casefold().endswith(".txt")} == set(proofs),
                "DRIVE_STALE_TXT_PRESENT")
        for name, entry in plan.items():
            remote = by_name(final, name)
            checked(remote["id"] == entry["id"] and size(remote) == proofs[name]["bytes"], "DRIVE_FILE_ID_CHANGED")
            final_hash = remote.get("sha256Checksum") or sha256(drive.read(remote["id"], BUNDLE_MAX)).hexdigest()
            checked(final_hash == entry["after_sha256"], "DRIVE_READBACK_MISMATCH")
        complete = "RESTORED" if restore_anchor else "SYNCED" if changing else "VERIFIED_UNCHANGED"
        state.update(state=complete, retry=False,
                     last_success=target | {"at": utc_now()})
        checkpoint()
    except DriveError as exc:
        state.pop("last_success", None)
        state.update(state="PARTIAL", retry=True, last_error=exc.category)
    return state


def origin_head(repo, ref):
    result = subprocess.run(["git", "-C", str(repo), "ls-remote", "--refs", "origin", ref],
                            capture_output=True, text=True, check=True, timeout=30)
    commit, resolved = result.stdout.strip().split("\t")
    checked(COMMIT.fullmatch(commit) and resolved == ref, "INVALID_DATA_BRANCH")
    return commit


def verify_restore_anchor(repo, anchor, commit):
    checked(COMMIT.fullmatch(anchor) and anchor != commit, "INVALID_RESTORE_ANCHOR")
    def read(name):
        return subprocess.check_output(["git", "-C", str(repo), "show", f"{anchor}:{name}"],
                                       stderr=subprocess.PIPE, timeout=30)
    latest = json.loads(read("latest.json"))
    raw = read("manifest.json")
    manifest = json.loads(raw)
    checked(latest.get("previous_commit") == commit and latest.get("snapshot_id") == manifest["snapshot_id"]
            and latest.get("manifest_sha256") == sha256(raw).hexdigest(), "DRIVE_RESTORE_NOT_PROVEN")


def public_status(status):
    fields = ("state", "last_error", "stage", "http_status", "target_commit", "snapshot_id", "manifest_sha256", "attempted_at",
              "files", "changed_files", "unchanged_files", "uploaded_files", "failed_files", "uploaded_bytes", "retry")
    safe = {key: status[key] for key in fields if key in status}
    if status["state"] == "AUDITED":
        safe["inventory"] = {name: {key: value for key, value in item.items() if key != "folder_id"}
                             for name, item in status["folders"].items()}
        safe["quota_status"] = ("UNAVAILABLE" if status["quota_bytes"] is None else
                                "FULL" if status["usage_bytes"] >= status["quota_bytes"] else "AVAILABLE")
    return safe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("audit", "sync", "restore"))
    parser.add_argument("--rclone-config", type=Path, required=True)
    parser.add_argument("--folder", type=Path)
    parser.add_argument("--commit")
    parser.add_argument("--restore-anchor")
    parser.add_argument("--source-ref", choices=("refs/heads/codex/law-v2-published",
                                                 "refs/heads/codex/law-v22-t25-data"))
    parser.add_argument("--project-id")
    parser.add_argument("--destination-id")
    parser.add_argument("--state-id")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    policy = read_json(POLICY)
    try:
        if args.mode != "audit":
            checked(args.folder and args.commit and args.source_ref and args.destination_id and args.project_id and args.state_id,
                    "SYNC_DISABLED")
            checkout = subprocess.check_output(["git", "-C", str(args.folder), "rev-parse", "HEAD"], text=True).strip()
            checked(checkout == args.commit, "INVALID_SOURCE_COMMIT")
            changes = subprocess.check_output(["git", "-C", str(args.folder), "status", "--porcelain",
                                               "--untracked-files=all", "--", "manifest.json", "latest.json",
                                               "laws_consolidated"])
            checked(not changes, "INVALID_SOURCE_CHECKOUT")
            if args.mode == "restore":
                checked(args.restore_anchor, "INVALID_RESTORE_ANCHOR")
                verify_restore_anchor(args.folder, args.restore_anchor, args.commit)
            else:
                checked(args.restore_anchor is None, "INVALID_RESTORE_ANCHOR")
            head = lambda commit: origin_head(args.folder, args.source_ref) == (args.restore_anchor or commit)
            checked(head(args.commit), "STALE_SOURCE_COMMIT")
            target, proofs = snapshot(args.folder, args.commit)
        drive = Drive(args.rclone_config)
        if args.mode == "audit":
            status = audit(drive, policy, drive.root)
        else:
            drive.verify_write_session()
            path = policy["test_project_path"] if args.source_ref.endswith("t25-data") else policy["project_path"]
            project = scoped_folder(drive, drive.root, args.project_id, path)
            destination = scoped_folder(drive, project, args.destination_id, policy["notebook_folder"])
            status = sync(drive, args.folder, target, proofs, destination, id_path(args.state_id), project, policy, head,
                          args.restore_anchor)
    except (DriveError, KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
        detail = exc.category if isinstance(exc, DriveError) else "VERIFICATION_FAILED"
        state = {"PROJECT_QUOTA_BLOCKED": "QUOTA_BLOCKED", "SYNC_DISABLED": "DISABLED",
                 "DRIVE_STALE_TXT_PRESENT": "STALE_FILES_REVIEW"}.get(detail, detail)
        if state not in {"QUOTA_BLOCKED", "AUTH_REQUIRED", "RETRY_PENDING", "DISABLED", "STALE_FILES_REVIEW"}:
            state = "FAILED"
        status = {"state": state, "last_error": detail}
        if isinstance(exc, DriveError):
            status.update(stage=exc.stage, http_status=exc.http)
    if args.report:
        # Caller must supply a restricted path. Nothing sensitive is printed or uploaded.
        with open(args.report, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            file.write(encoded(status))
    print(json.dumps(public_status(status), ensure_ascii=False))
    return 0 if status["state"] in WRITE_STATUSES | {"AUDITED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
