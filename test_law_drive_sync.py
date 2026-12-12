"""Exercise interruption and recovery without contacting the Google Drive account."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from law_drive_api import Drive, DriveError, FOLDER
from law_drive_sync import audit, public_status, snapshot, sync
from law_release_package import encoded, file_record


COMMIT = "a" * 40
PREVIOUS = "b" * 40
DESTINATION = "managed-notebook"
PRIVATE = "private-status"
PROJECT = "managed-project"
POLICY = {"active_bytes": 128 * 1024 * 1024, "project_path": "lawproject_txt",
          "legacy_folder": "laws_txt", "notebook_folder": "laws_consolidated"}


class FakeDrive:
    def __init__(self):
        self.files = {}
        self.bytes = {PRIVATE: encoded({"destination": DESTINATION, "last_success": {"target_commit": PREVIOUS}})}
        self.limit = 50 * 1024 * 1024
        self.uploads = []
        self.next_id = 0
        self.break_after_create = False
        self.fail_first_write = None

    def quota(self):
        return {"limit": str(self.limit), "usage": "0", "usageInDriveTrash": "0"}

    def private_state(self, identifier, project):
        if identifier != PRIVATE or project != PROJECT:
            raise DriveError("PRIVATE_CHECKPOINT_REQUIRED")

    def children(self, parent, *, trash=False):
        return [row.copy() for row in self.files.values() if row["parents"] == [parent] and
                row.get("trashed", False) == trash]

    def revisions(self, identifier):
        return [{"size": "10", "keepForever": True}]

    def reserve(self):
        self.next_id += 1
        return "reserved-" + str(self.next_id)

    def read(self, identifier, limit):
        data = self.bytes[identifier]
        if len(data) > limit:
            raise DriveError("REMOTE_SIZE_MISMATCH")
        return data

    def add(self, identifier, parent, name, data, mime="text/plain"):
        self.files[identifier] = {"id": identifier, "parents": [parent], "name": name, "mimeType": mime,
                                  "capabilities": {"canEdit": True, "canDownload": True},
                                  "size": str(len(data)), "sha256Checksum": sha256(data).hexdigest()}
        self.bytes[identifier] = data
        return self.files[identifier].copy()

    def create(self, identifier, parent, name, data, mime):
        if identifier in self.files:
            raise DriveError("RETRY_PENDING", 409)
        self.uploads.append(("create", identifier))
        row = self.add(identifier, parent, name, data, mime)
        if self.break_after_create:
            self.break_after_create = False
            raise DriveError("RETRY_PENDING")
        return row

    def update(self, identifier, data, mime):
        if identifier == PRIVATE:
            self.bytes[identifier] = data
            return {"id": identifier}
        if self.fail_first_write == identifier:
            self.fail_first_write = None
            raise DriveError("RETRY_PENDING")
        self.uploads.append(("update", identifier))
        row = self.files[identifier]
        return self.add(identifier, row["parents"][0], row["name"], data, mime)


class DriveSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        (self.folder / "laws_consolidated").mkdir()
        self.data = {"05 안전.txt": "현재 기준\n".encode(), "11 형사.txt": "제1조\n".encode()}
        manifest = {"snapshot_id": "7" * 64, "schema_version": 1, "files": {}}
        for name, data in self.data.items():
            path = self.folder / "laws_consolidated" / name
            path.write_bytes(data)
            manifest["files"][f"laws_consolidated/{name}"] = file_record(path)
        raw = encoded(manifest)
        (self.folder / "manifest.json").write_bytes(raw)
        (self.folder / "latest.json").write_bytes(encoded(
            {"schema_version": 1, "snapshot_id": "7" * 64, "manifest_sha256": sha256(raw).hexdigest()}))
        self.drive = FakeDrive()
        self.drive.add("existing", DESTINATION, "05 안전.txt", "이전 기준\n".encode())

    def synchronize(self, latest=COMMIT):
        target, files = snapshot(self.folder, COMMIT)
        return sync(self.drive, self.folder, target, files, DESTINATION, PRIVATE, PROJECT, POLICY,
                    lambda candidate: candidate == latest)

    def test_only_changed_content_is_uploaded_and_file_ids_survive_response_loss(self):
        self.drive.break_after_create = True
        result = self.synchronize()
        self.assertEqual(result["state"], "PARTIAL")
        self.assertEqual(result["previous_success"]["target_commit"], PREVIOUS)
        self.assertNotIn("last_success", json.loads(self.drive.bytes[PRIVATE]))
        self.assertEqual(self.drive.uploads, [("update", "existing"), ("create", "reserved-1")])
        resumed = self.synchronize()
        self.assertEqual(resumed["state"], "VERIFIED_UNCHANGED")
        self.assertEqual((resumed["uploaded_files"], resumed["uploaded_bytes"]), (0, 0))
        self.assertEqual(resumed["plan"]["05 안전.txt"]["id"], "existing")
        self.assertEqual(resumed["plan"]["11 형사.txt"]["id"], "reserved-1")
        self.assertEqual(resumed["last_success"]["target_commit"], COMMIT)
        self.assertEqual(len(self.drive.uploads), 2)
        safe = public_status(resumed)
        self.assertFalse({"quota_free_before", "plan", "destination", "previous_success"} & safe.keys())

    def test_partial_failure_does_not_promote_success_and_retry_writes_remaining_only(self):
        self.drive.add("second", DESTINATION, "11 형사.txt", b"previous")
        self.drive.fail_first_write = "second"
        result = self.synchronize()
        self.assertEqual(result["state"], "PARTIAL")
        self.assertEqual(self.drive.bytes["second"], b"previous")
        self.assertEqual(self.drive.uploads, [("update", "existing")])
        resumed = self.synchronize()
        self.assertEqual(resumed["state"], "SYNCED")
        self.assertEqual(resumed["plan"]["11 형사.txt"]["id"], "second")
        self.assertEqual(self.drive.uploads, [("update", "existing"), ("update", "second")])

    def test_proven_prior_snapshot_can_restore_partial_copy_without_reassigning_ids(self):
        target, files = snapshot(self.folder, PREVIOUS)
        self.drive.add("second", DESTINATION, "11 형사.txt", self.data["11 형사.txt"])
        self.drive.bytes[PRIVATE] = encoded({"destination": DESTINATION, "target_commit": COMMIT,
                                            "state": "PARTIAL", "previous_success": target | {"at": "test"}})
        with self.assertRaisesRegex(DriveError, "DRIVE_RESTORE_NOT_PROVEN"):
            sync(self.drive, self.folder, target, files, DESTINATION, PRIVATE, PROJECT, POLICY,
                 lambda _candidate: True, "c" * 40)
        restored = sync(self.drive, self.folder, target, files, DESTINATION, PRIVATE, PROJECT, POLICY,
                        lambda _candidate: True, COMMIT)
        self.assertEqual(restored["state"], "RESTORED")
        self.assertEqual(restored["last_success"]["target_commit"], PREVIOUS)
        self.assertEqual(self.drive.uploads, [("update", "existing")])
        self.assertEqual(self.drive.bytes["existing"], self.data["05 안전.txt"])

    def test_quota_duplicate_and_stale_commit_leave_all_existing_files_unchanged(self):
        before = self.drive.bytes.copy()
        self.drive.limit = 1
        with self.assertRaisesRegex(DriveError, "QUOTA_BLOCKED"):
            self.synchronize()
        self.assertEqual(self.drive.bytes, before)
        with self.assertRaisesRegex(DriveError, "STALE_SOURCE_COMMIT"):
            self.synchronize(latest=PREVIOUS)
        self.assertEqual(self.drive.bytes, before)
        self.drive.add("duplicate", DESTINATION, "05 안전.txt", b"other")
        with self.assertRaisesRegex(DriveError, "DRIVE_DUPLICATE_NAMES"):
            self.synchronize()
        self.assertEqual(self.drive.uploads, [])

    def test_pinned_sha_and_file_bytes_are_checked_before_drive_writes(self):
        (self.folder / "laws_consolidated/05 안전.txt").write_bytes(b"invalid content")
        with self.assertRaisesRegex(DriveError, "INVALID_BUNDLE_HASH"):
            self.synchronize()
        self.assertEqual(self.drive.uploads, [])
        (self.folder / "latest.json").write_bytes(encoded(
            {"schema_version": 1, "snapshot_id": "7" * 64, "manifest_sha256": "c" * 64}))
        with self.assertRaisesRegex(DriveError, "INVALID_SOURCE_POINTER"):
            self.synchronize()
        self.assertEqual(self.drive.uploads, [])

    def test_read_only_audit_redacts_ids_and_account_quota(self):
        self.drive.add("project", "root", "lawproject_txt", b"", FOLDER)
        self.drive.add(DESTINATION, "project", "laws_consolidated", b"", FOLDER)
        self.drive.add("second", DESTINATION, "copy.txt", self.drive.bytes["existing"])
        self.drive.add("backup", DESTINATION, "notes.bak", b"evidence")
        del self.drive.files["backup"]["sha256Checksum"]
        inventory = audit(self.drive, POLICY, "root")
        self.assertEqual(inventory["folders"]["laws_consolidated"]["duplicate_hashes"], 1)
        self.assertEqual(inventory["folders"]["laws_consolidated"]["versions_pinned_bytes"], 30)
        self.assertEqual(inventory["folders"]["laws_consolidated"]["backup_or_temp_count"], 1)
        serialized = json.dumps(public_status(inventory))
        self.assertNotIn(DESTINATION, serialized)
        self.assertNotIn("quota_bytes", serialized)
        self.assertNotIn("project_id", serialized)
        self.assertEqual(self.drive.uploads, [])

    def test_drive_mutates_only_the_requested_id_and_blocks_shared_checkpoint(self):
        drive = Drive.__new__(Drive)
        drive.call = Mock(return_value={"id": "sample"})
        self.assertEqual(drive.update("sample", b"test", "text/plain"), {"id": "sample"})
        args, kwargs = drive.call.call_args
        self.assertEqual((args[0], kwargs["method"]), ("/upload/drive/v3/files/sample", "PATCH"))
        self.assertEqual(args[1]["keepRevisionForever"], "false")
        drive.metadata = Mock(return_value={"id": PRIVATE, "name": "drive-sync-status.json", "parents": [PROJECT],
                                           "mimeType": "application/json", "capabilities": {"canEdit": True}})
        drive.call.return_value = {"permissions": [{"type": "user", "role": "owner"}, {"type": "anyone", "role": "reader"}]}
        with self.assertRaisesRegex(DriveError, "PRIVATE_CHECKPOINT_REQUIRED"):
            drive.private_state(PRIVATE, PROJECT)
        drive.call.return_value = {"permissions": [{"type": "user", "role": "owner"}]}
        drive.private_state(PRIVATE, PROJECT)
        with self.assertRaisesRegex(DriveError, "PRIVATE_CHECKPOINT_REQUIRED"):
            drive.private_state(PRIVATE, "different-project")


if __name__ == "__main__":
    unittest.main()
