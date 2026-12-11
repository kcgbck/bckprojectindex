"""Read every retained change after a consumer's pinned Git commit."""
import argparse
import json
from pathlib import Path

from law_publication import git
from law_release_package import COMMIT, digest, encoded, require
from law_version_events import digest as event_digest, integrated_events


def read_history(repository, cursor, head):
    require(COMMIT.fullmatch(cursor) and COMMIT.fullmatch(head), "Pin the cursor and head to full Git SHAs")
    commits = git(repository, "rev-list", "--first-parent", "--reverse", f"{cursor}..{head}").decode().splitlines()
    initial = json.loads(git(repository, "show", f"{cursor}:latest.json"))
    parent, seen_snapshots, seen_events, batches = cursor, {initial["snapshot_id"]}, set(), []
    for commit in commits:
        ancestry = git(repository, "show", "-s", "--format=%P", commit).decode().strip().split()
        require(ancestry == [parent], "Cursor is not on the retained first-parent chain. Fetch the missing history.")
        pointer = json.loads(git(repository, "show", f"{commit}:latest.json"))
        manifest_bytes = git(repository, "show", f"{commit}:manifest.json")
        manifest = json.loads(manifest_bytes)
        identifier = manifest["snapshot_id"]
        require(pointer["manifest_sha256"] == digest(manifest_bytes) and pointer["snapshot_id"] == identifier,
                "Snapshot pointer or manifest hash mismatch")
        files = manifest["files"]

        def record(path):
            raw = git(repository, "show", f"{commit}:{path}")
            require(files[path] == {"bytes": len(raw), "sha256": digest(raw)}, f"Untrusted event record: {path}")
            return json.loads(raw)

        if identifier not in seen_snapshots:
            if "events.json" in files:
                envelope = record("events.json")
                require(envelope["schema_version"] == 1 and envelope["from_commit"] == parent
                        and envelope["to_batch_sha256"] == manifest["batch_sha256"], "Event envelope mismatch")
            else:
                changes = record("change-events.json")["comparisons"]
                historical = [row for comparison in changes if comparison["purpose"] == "LIVE_PUBLICATION"
                              for row in comparison["events"]]
                if "revision-impact.json" in files:
                    impact = record("revision-impact.json")
                    historical += impact["verification"].get("same_url_changes", [])
                envelope = integrated_events(historical, parent, manifest["batch_sha256"], manifest.get("captured_at"))
            events = []
            for item in envelope["events"]:
                token = item["event_id"]
                require(token == event_digest({key: val for key, val in item.items() if key != "event_id"}),
                        "Change event ID mismatch")
                if token not in seen_events:
                    events.append(item | {"to_snapshot_id": identifier})
                    seen_events.add(token)
            batches.append({"commit": commit, "snapshot_id": identifier, "events": events})
            seen_snapshots.add(identifier)
        parent = commit
    require(parent == head, "Cursor is ahead of the pinned head")
    return {"schema_version": 1, "cursor": head, "batches": batches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", type=Path, default=Path.cwd())
    parser.add_argument("--cursor", required=True)
    parser.add_argument("--head", required=True)
    cli = parser.parse_args()
    print(encoded(read_history(cli.repository, cli.cursor, cli.head)).decode(), end="")
