"""Exercise oversized NotebookLM input, confidential output and freshness boundaries."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from law_publication_checks import report_age, verify_no_secret
from law_publication_state import stable_attachments
from law_release_package import BUNDLE_MAX, bundle_members, encoded


class OperationsTests(unittest.TestCase):
    def test_oversized_source_round_trips_once_and_missing_fragment_blocks(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            shutil.copyfile(Path(__file__).with_name("build_consolidated_txt.js"), folder / "build_consolidated_txt.js")
            (folder / "laws_txt").mkdir()
            (folder / "config").mkdir()
            titles = ("큰 시험법", "일반 시험법")
            (folder / "config/law_registry.json").write_bytes(encoded([{"name": title, "no": n + 1}
                                                                       for n, title in enumerate(titles)]))
            sizes = ("가😀" * 970_000, "small text")
            originals = folder / "originals.zip"
            with ZipFile(originals, "w") as archive:
                for title, text in zip(titles, sizes, strict=True):
                    data = json.dumps({"원문": text}, ensure_ascii=False, indent=2).encode("utf-8")
                    name = f"laws_txt/{title}.txt"
                    (folder / name).write_bytes(data)
                    archive.writestr(name, data)
            subprocess.run(["node", str(folder / "build_consolidated_txt.js")], check=True, capture_output=True)
            files = {path.name: path.read_bytes() for path in (folder / "laws_consolidated").glob("*.txt")}
            self.assertTrue(all(len(body) <= BUNDLE_MAX for body in files.values()))
            with ZipFile(originals) as archive:
                verified = bundle_members(archive, files, set(titles))
                self.assertEqual({group["laws"][0]["title"] for group in verified.values()}, set(titles))
                selected = next(name for name, bundle in verified.items() if "fragment" in bundle["laws"][0])
                with self.assertRaisesRegex(ValueError, "분할 누락"):
                    bundle_members(archive, {name: value for name, value in files.items() if name != selected}, set(titles))

    def test_publication_prohibits_literal_and_url_encoded_credentials(self):
        key = "synthetic-secret+identifier@example.test"
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / "source.json"
            path.write_text('"public example"', encoding="utf-8")
            verify_no_secret(folder, key)
            for data in (key, "synthetic-secret%2Bidentifier%40example.test"):
                path.write_text(data, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "Confidential value") as caught:
                    verify_no_secret(folder, key)
                self.assertNotIn(key, str(caught.exception))

    def test_repeat_observation_of_known_bytes_does_not_change_content_identity(self):
        url = "https://www.law.go.kr/LSW/flDownload.do?flSeq=1"
        row = {"url": url, "kind": "pdf", "owners": [], "delivery": "OFFICIAL_LINK"}
        catalog = [{"sources": [{"status": "COLLECTED", "url": url, "sha": "a" * 64, "size": 10, "format": "PDF"}]}]
        proof = {"status": "COLLECTED", "sha256": "a" * 64, "observed_at": "2026-12-12T23:00:00+09:00"}
        initial = stable_attachments({"1": row}, catalog)
        self.assertEqual(initial, stable_attachments({"1": row | {"verification": proof}}, catalog))
        for diff in ({"sha256": "b" * 64}, {"status": "DOWNLOAD_FAILED"}):
            renewed = stable_attachments({"1": row | {"verification": proof | diff}}, catalog)
            self.assertNotEqual(initial, renewed)

    def test_freshness_uses_latest_unchanged_run(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "manifest.json").write_bytes(encoded({"captured_at": "2026-12-01T23:00:00+09:00"}))
            now = datetime(2026, 12, 12, 16, tzinfo=timezone.utc)
            self.assertTrue(report_age(folder, now).startswith("::warning::"))
            (folder / "status.json").write_bytes(encoded({"checked_at": "2026-12-12T23:00:00+09:00"}))
            self.assertIn("(2.0 hours ago)", report_age(folder, now))


if __name__ == "__main__":
    unittest.main()
