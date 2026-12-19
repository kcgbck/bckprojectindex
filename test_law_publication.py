"""Exercise the publication ref against a real isolated bare Git remote."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import law_publication as publication
from law_release_package import digest, encoded, file_record


class AssetPathTests(unittest.TestCase):
    def test_upcoming_law_path_allows_an_optional_eight_digit_effective_date(self):
        for path in ("laws_upcoming/law/000047/123.json", "laws_upcoming/law/000047/123-20261223.json"):
            with self.subTest(path=path):
                self.assertIsNotNone(publication.ASSET_PATH.fullmatch(path))

    def test_upcoming_law_path_rejects_invalid_dates_and_locations(self):
        for path in ("laws_upcoming/law/000047/123-2026122.json",
                     "laws_upcoming/law/000047/123-20261223x.json",
                     "laws_upcoming/law/000047/../123-20261223.json",
                     "laws_upcoming/admrul/000047/123-20261223.json",
                     "other/law/000047/123-20261223.json"):
            with self.subTest(path=path):
                self.assertIsNone(publication.ASSET_PATH.fullmatch(path))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(self.remote)], check=True)
        self.client = self.checkout("writer")
        publication.git(self.client, "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "--allow-empty", "-qm", "Unrelated main")
        publication.git(self.client, "push", "origin", "HEAD:refs/heads/main")
        self.main = self.git_remote("rev-parse", "refs/heads/main")

    def checkout(self, name):
        path = self.root / name
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(path)], check=True)
        publication.git(path, "remote", "add", "origin", str(self.remote))
        return path

    def git_remote(self, *args):
        return publication.git(self.remote, *args)

    def send(self, label, current, client=None, state=None):
        with TemporaryDirectory(dir=self.root) as location:
            scratch = Path(location)
            payload = scratch / "public"
            (payload / "laws_txt").mkdir(parents=True)
            body = payload / "laws_txt/수중레저 안전관리규정.txt"
            body.write_bytes((label + "\r\n").encode("utf-8"))
            manifest = {"schema_version": publication.SCHEMA, "snapshot_id": digest(label.encode()),
                        "files": {body.relative_to(payload).as_posix(): file_record(body)}}
            if state:
                manifest.update(semantic_sha256=state["semantic_sha256"], captured_at=state["checked_at"])
                (payload / "run-status.json").write_bytes(encoded(state))
                manifest["files"]["run-status.json"] = file_record(payload / "run-status.json")
            (payload / "manifest.json").write_bytes(encoded(manifest))
            return publication.publish(client or self.client, payload, manifest, current, scratch)

    def read_snapshot(self, commit, expected_label):
        pointer = json.loads(self.git_remote("show", f"{commit}:latest.json"))
        raw_manifest = self.git_remote("show", f"{commit}:manifest.json")
        self.assertEqual(pointer["manifest_sha256"], digest(raw_manifest))
        manifest = json.loads(raw_manifest)
        self.assertEqual(pointer["snapshot_id"], manifest["snapshot_id"])
        self.assertEqual(pointer["snapshot_id"], digest(expected_label.encode()))
        for name, item in manifest["files"].items():
            raw = self.git_remote("show", f"{commit}:{name}")
            self.assertEqual(item, {"bytes": len(raw), "sha256": digest(raw)})
            self.assertEqual(raw, (expected_label + "\r\n").encode("utf-8"))
        self.assertEqual(self.git_remote("rev-parse", "refs/heads/main"), self.main)
        return pointer

    def test_rejected_push_preserves_previous_snapshot_and_retry_promotes(self):
        initial = self.send("previous", "empty")
        denied = self.remote / "hooks" / "pre-receive"
        denied.write_bytes(b"#!/bin/sh\nexit 1\n")
        denied.chmod(0o755)
        with self.assertRaises(subprocess.CalledProcessError):
            self.send("next", initial["commit"])
        self.assertEqual(publication.remote_commit(self.client), initial["commit"])
        self.read_snapshot(initial["commit"], "previous")

        denied.unlink()
        published = self.send("next", initial["commit"], self.checkout("new-run"))
        self.assertEqual(published["result"], "PUBLISHED")
        self.assertEqual(publication.remote_commit(self.client), published["commit"])
        pointer = self.read_snapshot(published["commit"], "next")
        self.assertEqual(pointer["previous_commit"], initial["commit"])
        self.assertEqual(pointer["previous_snapshot_id"], initial["snapshot_id"])
        self.read_snapshot(initial["commit"], "previous")

    def test_publish_cli_rejects_manifest_hash_mismatch_preserving_remote(self):
        initial = self.send("previous", "empty")
        before = self.git_remote("show", f"{initial['commit']}:latest.json")
        with TemporaryDirectory(dir=self.root) as location:
            payload = Path(location) / "public"
            payload.mkdir()
            (payload / "manifest.json").write_bytes(b"{}")
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-B", str(Path(publication.__file__)), "publish",
                 "--repository", str(self.client), "--package", str(payload),
                 "--expected-current", initial["commit"], "--expected-base", "a" * 40,
                 "--expected-batch", "b" * 64, "--expected-manifest", "c" * 64],
                capture_output=True,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("공개 매니페스트 해시 불일치", result.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(publication.remote_commit(self.client), initial["commit"])
        self.assertEqual(self.git_remote("show", f"{initial['commit']}:latest.json"), before)
        self.read_snapshot(initial["commit"], "previous")

    def test_retry_after_lost_acknowledgment_uses_same_commit(self):
        initial = self.send("previous", "empty")
        original_git = publication.git

        def lose_ack(repo, *args, **kwargs):
            received = original_git(repo, *args, **kwargs)
            if args[0] == "push":
                raise subprocess.CalledProcessError(1, "push response lost")
            return received

        with patch.object(publication, "git", side_effect=lose_ack):
            with self.assertRaises(subprocess.CalledProcessError):
                self.send("next", initial["commit"])
        remote_head = publication.remote_commit(self.client)
        self.read_snapshot(remote_head, "next")
        retry = self.send("next", initial["commit"], self.checkout("retry"))
        self.assertEqual((retry["result"], retry["commit"]), ("ALREADY_CURRENT", remote_head))

    def test_unmodified_semantic_content_writes_only_status(self):
        checked = {"semantic_sha256": digest(b"same data"), "checked_at": "2026-12-12T23:00:00+09:00"}
        latest = self.send("previous collection", "empty", state=checked)
        next_check = checked | {"checked_at": "2026-12-13T23:00:00+09:00"}
        current = self.send("new capture of same data", latest["commit"], state=next_check)
        self.assertEqual(current["result"], "VERIFIED_UNCHANGED")
        self.assertEqual(current["snapshot_id"], latest["snapshot_id"])
        files = self.git_remote("diff-tree", "--no-commit-id", "--name-only", "-r", latest["commit"], current["commit"])
        self.assertEqual(files.decode().splitlines(), ["status.json"])
        self.assertEqual(json.loads(self.git_remote("show", current["commit"] + ":status.json")), next_check)

    def test_two_writers_cannot_replace_same_parent(self):
        initial = self.send("previous", "empty")
        clients = {name: self.checkout(name) for name in ("writer-one", "writer-two")}

        def race(name):
            try:
                return self.send(name, initial["commit"], clients[name])
            except (ValueError, subprocess.CalledProcessError):
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = dict(zip(clients, workers.map(race, clients)))
        winners = [(name, item) for name, item in results.items() if item]
        self.assertEqual(len(winners), 1)
        name, commit = winners[0]
        self.assertEqual(publication.remote_commit(self.client), commit["commit"])
        self.read_snapshot(commit["commit"], name)
        self.read_snapshot(initial["commit"], "previous")
        with self.assertRaisesRegex(ValueError, "최신 발행 커밋"):
            self.send("stale", initial["commit"])


if __name__ == "__main__":
    unittest.main()
