"""Offline checks for attachment validation, version history and resume."""

from contextlib import closing
from io import BytesIO
import hashlib
import sqlite3
import struct
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from zipfile import ZipFile

import collect_law_attachments as collector


PDF = b"%PDF-1.7\nfixture one\n%%EOF\n"
NEW_PDF = b"%PDF-1.7\nfixture two\n%%EOF\n"


def candidate(seq):
    return {"seq": str(seq), "url": f"https://www.law.go.kr/LSW/flDownload.do?flSeq={seq}",
            "expected": ["PDF"], "refs": [["law:123456", "test-version", str(seq), "/field"]]}


def received(payload):
    return collector.Transfer("RECEIVED", payload, len(payload), 1)


class AttachmentsTest(unittest.TestCase):
    def test_signatures_reject_html_truncation_wrong_zip(self):
        self.assertEqual(collector.detect_format(PDF), "PDF")
        for body in (b"<html>Not Found</html>", PDF[:-8], b"PK\x03\x04bad", b"GIF89a123"):
            self.assertIsNone(collector.detect_format(body))
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("mimetype", "application/hwp+zip")
            archive.writestr("Contents/content.hpf", "<package/>")
        self.assertEqual(collector.detect_format(output.getvalue()), "HWPX")

    def test_refuses_nonofficial_redirect_before_following(self):
        handler = collector.OfficialRedirect()
        for url in ("http://law.go.kr/flDownload.do?flSeq=1",
                    "https://example.org/flDownload.do?flSeq=1",
                    "https://law.go.kr/flDownload.do?flSeq=1&flSeq=2"):
            with self.assertRaises(ValueError):
                handler.redirect_request(None, None, 302, "", {}, url)

    def test_windows_bitmap_is_detected_by_contents(self):
        pixels = b"\x00\x00\xff\x00"
        bitmap = struct.pack("<2sI4xI", b"BM", 58, 54)
        bitmap += struct.pack("<IiiHHIIiiII", 40, 1, 1, 1, 24, 0, 4, 0, 0, 0, 0)
        bitmap += pixels
        image = candidate(1)
        image["expected"] = ["IMAGE"]
        with closing(sqlite3.connect(":memory:")) as db:
            collector.initialize(db, [image])
            stats = collector.collect(db, [image], fetch=lambda *_: received(bitmap), emit=lambda _: None)
            self.assertEqual(stats["counts"], {"COLLECTED": 1})
            self.assertEqual(db.execute("SELECT format FROM blobs").fetchone(), ("BMP",))
            self.assertIsNone(collector.detect_format(bitmap[:-1]))

    def test_missing_file_response(self):
        with patch.object(collector, "build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                candidate(1)["url"], 404, "missing", {}, BytesIO(b"")
            )
            result = collector.download(candidate(1)["url"], 128)
            self.assertEqual((result.status, result.requests, result.received), ("NOT_FOUND", 1, 0))

    def test_content_dedup_corruption_resume_and_recheck(self):
        candidates = [candidate(seq) for seq in (1, 2, 3)]
        with closing(sqlite3.connect(":memory:")) as db:
            collector.initialize(db, candidates)
            first = dict(zip((r["url"] for r in candidates), (PDF, PDF, b"<html>error</html>")))
            stats = collector.collect(db, candidates, fetch=lambda url, _: received(first[url]), emit=lambda _: None)
            self.assertEqual(stats["counts"], {"COLLECTED": 2, "INVALID_FILE": 1})
            self.assertEqual(stats["unique_stored"], 1)
            self.assertEqual(stats["deduplicated_this_run"], 1)
            called = []
            def fetch(url, _):
                called.append(url)
                return received(NEW_PDF)
            resumed = collector.collect(db, candidates, fetch=fetch, emit=lambda _: None)
            self.assertEqual(called, [candidates[2]["url"]])
            self.assertEqual(resumed["reused"], 2)
            self.assertEqual(resumed["counts"], {"COLLECTED": 3})
            rerun = collector.collect(db, candidates, recheck=True, fetch=fetch, emit=lambda _: None)
            self.assertEqual(rerun["changed_this_run"], 2)
            self.assertEqual(rerun["unique_stored"], 2)
            versions = dict(db.execute("SELECT sha,payload FROM blobs"))
            original = hashlib.sha256(PDF).hexdigest()
            current = hashlib.sha256(NEW_PDF).hexdigest()
            self.assertEqual(versions, {original: PDF, current: NEW_PDF})
            self.assertEqual(set(db.execute("SELECT sha FROM revisions WHERE seq='1'")), {(original,), (current,)})
            with self.assertRaises(ValueError):
                collector.initialize(db, candidates[:1])


if __name__ == "__main__":
    unittest.main()
