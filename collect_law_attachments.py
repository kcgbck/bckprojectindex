"""Collect a bounded sample from the stage 3 inventory into a local SQLite store."""

import argparse
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
import hashlib
from http.client import HTTPException, IncompleteRead
import io
import json
from pathlib import Path
import re
import sqlite3
import struct
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
import zipfile

MIB = 1024 * 1024
FILE_LIMIT = 24 * MIB
BATCH_LIMIT = 128 * MIB
IMAGE_FORMATS = {"BMP", "GIF", "PNG", "JPEG"}
OFFICIAL_HOSTS = {"law.go.kr", "www.law.go.kr"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS batch (id INTEGER PRIMARY KEY CHECK (id=1), plan_sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS blobs (sha TEXT PRIMARY KEY, format TEXT NOT NULL, payload BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS items (
    seq TEXT PRIMARY KEY, url TEXT NOT NULL, expected TEXT NOT NULL, refs TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING', sha TEXT REFERENCES blobs(sha),
    detail TEXT, received INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS revisions (
    seq TEXT NOT NULL REFERENCES items(seq), sha TEXT NOT NULL REFERENCES blobs(sha),
    PRIMARY KEY (seq, sha)
);
"""


def official_sequence(url):
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    if (
        parts.scheme != "https" or parts.netloc not in OFFICIAL_HOSTS
        or parts.path not in ("/flDownload.do", "/LSW/flDownload.do") or parts.fragment
        or set(query) != {"flSeq"} or len(query["flSeq"]) != 1
        or not re.fullmatch(r"[0-9]+", query["flSeq"][0])
    ):
        raise ValueError("공식 첨부 주소 형식 불일치")
    return query["flSeq"][0]


class OfficialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        official_sequence(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def safe_hwpx_members(archive):
    seen = set()
    total = 0
    for member in archive.infolist():
        name = member.filename.rstrip("/")
        case = name.casefold()
        mode = (member.external_attr >> 16) & 0o170000
        if (not name or case in seen or "\\" in name or ":" in name or
                any(part in ("", ".", "..") for part in name.split("/")) or
                mode not in ((0, 0o040000) if member.is_dir() else (0, 0o100000)) or member.flag_bits & 1):
            return False
        seen.add(case)
        total += member.file_size
        if total > 128 * MIB or len(seen) > 4096:
            return False
    return True


def detect_format(body):
    if body.startswith(b"%PDF-") and body.rstrip().endswith(b"%%EOF"):
        return "PDF"
    if body.startswith(bytes.fromhex("d0cf11e0a1b11ae1")) and len(body) >= 512:
        if "FileHeader".encode("utf-16le") in body and b"HWP Document File" in body:
            return "HWP"
    if body.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                mime = archive.getinfo("mimetype")
                if (safe_hwpx_members(archive) and mime.file_size <= 128 and archive.read(mime) in
                    (b"application/hwp+zip", b"application/vnd.hancom.hwpx")
                    and archive.getinfo("Contents/content.hpf").file_size > 0):
                    return "HWPX"
        except (KeyError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
            pass
    if body.startswith((b"GIF87a", b"GIF89a")) and len(body) >= 14 and body.endswith(b";"):
        return "GIF"
    if body.startswith(b"\x89PNG\r\n\x1a\n") and body.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"):
        return "PNG"
    if body.startswith(b"\xff\xd8\xff") and body.endswith(b"\xff\xd9"):
        return "JPEG"
    if body.startswith(b"BM") and len(body) >= 26:
        size, pixels, dib_size = struct.unpack_from("<I4xII", body, 2)
        if size == len(body) and 14 + dib_size <= pixels < size:
            if dib_size == 12:
                width, height, planes, bits = struct.unpack_from("<HHHH", body, 18)
            elif dib_size >= 40:
                width, height, planes, bits = struct.unpack_from("<iiHH", body, 18)
            else:
                return None
            if width > 0 and height != 0 and planes == 1 and bits in (1, 4, 8, 16, 24, 32):
                return "BMP"
    return None


def select_candidates(inventory, limit):
    removed = {tuple(row) for row in inventory["worktree_reference_removed"]}
    links = [r for r in inventory["baseline_references"] if tuple(r) not in removed]
    links.extend(inventory["worktree_reference_added"])
    candidates = {}
    groups = defaultdict(list)

    def add(url, group, expected, ref):
        if not url:
            return
        seq = official_sequence(url)
        if seq not in candidates:
            candidates[seq] = {"seq": seq, "url": url, "expected": sorted(expected), "refs": []}
            groups[group].append(seq)
        if candidates[seq]["expected"] != sorted(expected):
            raise ValueError("동일 다운로드 번호에 호환되지 않는 형식 정보")
        candidates[seq]["refs"].append(ref)

    for key, version, title, pointer, field, kind, annex, name, _, url in links:
        extension = Path(name or "").suffix.lower()[1:].upper()
        if field == "별표서식PDF파일링크":
            expected = {"PDF"}
        elif field == "별표서식이미지파일링크":
            expected = {"IMAGE"}
        elif extension in {"HWP", "HWPX", "PDF"}:
            expected = {extension}
        else:
            expected = {"HWP", "HWPX"}
        add(url, field, expected, [key, version, title, pointer, field, kind, annex])

    for key, version, title, pointer, ordinal, section, _, _, url, _, _ in inventory["worktree_inline_images"]:
        add(url, "인라인 이미지", {"IMAGE"}, [key, version, title, pointer, section, ordinal])

    selected = dict.fromkeys(official_sequence(s[1]) for s in inventory["samples"] if s[1])
    selected = {seq: candidates[seq] for seq in selected if seq in candidates}
    spread = lambda seq: hashlib.sha256(seq.encode("ascii")).digest()
    queues = [iter(sorted(seqs, key=spread)) for seqs in groups.values()]
    while len(selected) < min(limit, len(candidates)):
        for queue in queues:
            next_seq = next((seq for seq in queue if seq not in selected), None)
            if next_seq is not None and len(selected) < limit:
                selected[next_seq] = candidates[next_seq]
    return list(selected.values())[:limit]


@dataclass
class Transfer:
    status: str
    payload: bytes | None
    received: int
    requests: int
    detail: str = ""


def download(url, limit, *, opener=None, attempts=2):
    official_sequence(url)
    opener = opener or build_opener(OfficialRedirect())
    received = 0
    for attempt in range(1, attempts + 1):
        count = 0
        deadline = time.monotonic() + 35
        transient = False
        delay = 1
        try:
            with opener.open(url, timeout=12) as response:
                official_sequence(response.geturl())
                if response.status != 200:
                    return Transfer("DOWNLOAD_FAILED", None, received, attempt, str(response.status))
                header = response.headers.get("Content-Length", "")
                if header.isdecimal() and int(header) > limit - received:
                    return Transfer("SIZE_LIMIT", None, received, attempt)
                buffer = bytearray()
                while received + count < limit:
                    chunk = response.read(min(65536, limit - received - count))
                    if not chunk:
                        break
                    count += len(chunk)
                    buffer.extend(chunk)
                    if time.monotonic() > deadline:
                        raise TimeoutError()
                if header.isdecimal() and int(header) != count:
                    return Transfer("DOWNLOAD_FAILED", None, received + count, attempt, "short response")
                if not header.isdecimal() and received + count == limit:
                    return Transfer("SIZE_LIMIT", None, received + count, attempt)
                return Transfer("RECEIVED", bytes(buffer), received + count, attempt)
        except HTTPError as error:
            code = error.code
            retry_after = error.headers.get("Retry-After", "")
            error.close()
            if code in (404, 410):
                return Transfer("NOT_FOUND", None, received, attempt, str(code))
            transient = code in (408, 429, 500, 502, 503, 504)
            if code == 429 and retry_after:
                transient = retry_after.isdecimal() and int(retry_after) <= 10
                if transient:
                    delay = max(1, int(retry_after))
            detail = str(code)
        except ValueError:
            return Transfer("UNRESOLVED", None, received + count, attempt, "redirect or URL")
        except (URLError, OSError, HTTPException) as error:
            transient = True
            detail = type(error).__name__
            if isinstance(error, URLError) and isinstance(error.reason, BaseException):
                detail += "/" + type(error.reason).__name__
            if isinstance(error, IncompleteRead):
                count += len(error.partial)
        received += count
        if not transient or attempt == attempts or received >= limit:
            return Transfer("DOWNLOAD_FAILED", None, received, attempt, detail)
        time.sleep(delay)


def initialize(db, candidates):
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    plan = json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(plan.encode()).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT plan_sha FROM batch").fetchone()
        if row and row[0] != digest:
            raise ValueError("수집 목록이 기존 상태와 다릅니다. 새 데이터베이스를 지정하세요.")
        db.execute("INSERT OR IGNORE INTO batch VALUES (1, ?)", (digest,))
        db.executemany("INSERT OR IGNORE INTO items (seq,url,expected,refs) VALUES (?,?,?,?)", [
            (r["seq"], r["url"], json.dumps(r["expected"]), json.dumps(r["refs"], ensure_ascii=False))
            for r in candidates
        ])


def collect(db, candidates, recheck=False, fetch=download, emit=print):
    reused = downloaded = changed = duplicates = 0
    for item in candidates:
        seq = item["seq"]
        with db:
            db.execute("BEGIN IMMEDIATE")
            previous, old_sha = db.execute("SELECT status,sha FROM items WHERE seq=?", (seq,)).fetchone()
            if previous == "COLLECTED" and not recheck:
                reused += 1
                continue
            remaining = BATCH_LIMIT - db.execute("SELECT COALESCE(SUM(received),0) FROM items").fetchone()[0]
            if remaining <= 0:
                break
            result = fetch(item["url"], min(FILE_LIMIT, remaining))
            status, sha = result.status, None
            if result.payload is not None:
                file_format = detect_format(result.payload)
                expected = IMAGE_FORMATS if item["expected"] == ["IMAGE"] else item["expected"]
                status = "COLLECTED" if file_format in expected else "INVALID_FILE"
                if status == "COLLECTED":
                    sha = hashlib.sha256(result.payload).hexdigest()
                    insert = db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?,?)", (sha, file_format, result.payload))
                    duplicates += insert.rowcount == 0 and sha != old_sha
                    changed += old_sha is not None and old_sha != sha
                    db.execute("INSERT OR IGNORE INTO revisions VALUES (?,?)", (seq, sha))
            db.execute(
                "UPDATE items SET status=?, sha=COALESCE(?,sha), detail=?, received=received+?, requests=requests+? WHERE seq=?",
                (status, sha, result.detail, result.received, result.requests, seq),
            )
        downloaded += 1
        emit({"seq": seq, "status": status, "attempted_this_run": downloaded})
    counts = dict(db.execute("SELECT status, COUNT(*) FROM items GROUP BY status"))
    stored, stored_bytes = db.execute("SELECT COUNT(*), COALESCE(SUM(length(payload)),0) FROM blobs").fetchone()
    requests, received = db.execute("SELECT COALESCE(SUM(requests),0), COALESCE(SUM(received),0) FROM items").fetchone()
    return {"counts": counts, "reused": reused, "attempted_this_run": downloaded,
            "changed_this_run": changed, "deduplicated_this_run": duplicates,
            "unique_stored": stored, "stored_bytes": stored_bytes, "received_bytes": received, "requests": requests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=100, choices=range(1, 101), metavar="1-100")
    parser.add_argument("--recheck", action="store_true", help="완료된 URL도 다시 확인하고 변경 해시를 이력에 보존")
    args = parser.parse_args()
    candidates = select_candidates(json.loads(args.inventory.read_bytes()), args.limit)
    if not candidates:
        parser.error("공식 주소가 있는 수집 후보가 없습니다.")
    args.database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(args.database)) as db:
        initialize(db, candidates)
        stats = collect(db, candidates, args.recheck, emit=lambda row: print(json.dumps(row), flush=True))
    print(json.dumps(stats), flush=True)
    return 0 if stats["counts"] == {"COLLECTED": len(candidates)} else 1


if __name__ == "__main__":
    raise SystemExit(main())
