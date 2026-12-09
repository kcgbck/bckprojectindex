"""Resolve the fixed V2 annex inventory and cache official PDF and office files locally."""
import hashlib
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import threading
import time

from collect_law_attachments import FILE_LIMIT, detect_format, download, official_sequence

FIELDS = {
    "별표서식파일링크": "office",
    "별표서식PDF파일링크": "pdf",
    "별표서식이미지파일링크": "image",
}
EXPECTED = {"office": {"HWP", "HWPX"}, "pdf": {"PDF"}}
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    seq TEXT PRIMARY KEY, url TEXT NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL, format TEXT,
    sha TEXT, size INTEGER NOT NULL, received INTEGER NOT NULL, requests INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs (sha TEXT PRIMARY KEY, content BLOB NOT NULL);
"""


def load_annexes(batch_path, inventory_path):
    batch = batch_path.read_bytes()
    inventory = json.loads(inventory_path.read_bytes())
    if hashlib.sha256(batch).hexdigest() != inventory["worktree_json_sha256"]:
        raise ValueError("3단계 조사와 고정 배치의 SHA-256이 다릅니다.")
    sources = {(s["source_key"], s["source_version"]): s for s in json.loads(batch)["data"]}
    if len(sources) != inventory["worktree_source_count"]:
        raise ValueError("고정 배치 법령 수 불일치")
    deleted = {tuple(x) for x in inventory["worktree_reference_removed"]}
    refs = [x for x in inventory["baseline_references"] if tuple(x) not in deleted]
    refs.extend(inventory["worktree_reference_added"])
    files = defaultdict(lambda: defaultdict(list))
    for source, version, _, pointer, field, kind, key, name, raw_url, url in refs:
        if field in FIELDS:
            if url:
                official_sequence(url)
            files[source, version, kind, key, pointer.split("/" + field, 1)[0]][FIELDS[field]].append(
                {"url": url, "name": name, "raw_url": raw_url}
            )
    removed = {tuple(x[:5]) for x in inventory["worktree_annex_removed"]}
    rows = [x for x in inventory["baseline_annex_entries"] if tuple(x[:5]) not in removed]
    rows.extend(inventory["worktree_annex_added"])
    annexes = []
    for source, version, kind, key, pointer, *_ in rows:
        law = sources[source, version]
        value = law["raw_data"]
        for step in pointer.strip("/").split("/"):
            if isinstance(value, list):
                value = value[int(step)]
            elif isinstance(value, dict):
                value = value[step] if step in value else value if step == "0" else value[step]
            else:
                raise ValueError("조사 목록의 JSON 위치가 고정 배치에 없습니다.")
        annexes.append({"source_key": source, "source_version": version, "effective_date": law["effective_date"],
                        "law": law["title"], "kind": kind, "annex_key": key, "pointer": pointer,
                        "name": value.get("별표제목") or value.get("별표제목문자열") or f"{kind} {key}",
                        "inline": value.get("별표내용"),
                        "files": dict(files[source, version, kind, key, pointer])})
    if len({(r["source_key"], r["source_version"], r["kind"], r["annex_key"]) for r in annexes}) != len(annexes):
        raise ValueError("별표 식별키 중복")
    return sorted(annexes, key=lambda a: (a["kind"] != "별표", a["source_key"], a["annex_key"], a["kind"]))


def targets(annexes):
    return dict.fromkeys(
        (kind, ref["url"])
        for annex in annexes
        for kind in ("pdf", "office")
        for ref in annex["files"].get(kind, [])
        if ref["url"]
    )


def cache_file(db, kind, url, payload, status, detail, received=0, requests=0):
    fmt = detect_format(payload) if payload else None
    if payload is not None and fmt not in EXPECTED[kind]:
        status, detail, payload = "INVALID_FILE", fmt or "signature", None
    digest = hashlib.sha256(payload).hexdigest() if payload else None
    with db:
        if digest:
            db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (digest, payload))
        db.execute("""INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(seq) DO UPDATE SET status=excluded.status,detail=excluded.detail,
                   format=excluded.format,sha=excluded.sha,size=excluded.size,
                   received=files.received+excluded.received, requests=files.requests+excluded.requests""",
                   (official_sequence(url), url, kind, status, detail, fmt, digest,
                    len(payload) if payload else 0, received, requests))


def seed_cache(db, plan, stage4, stage5):
    by_seq = {official_sequence(url): (kind, url) for kind, url in plan}
    present = {r[0] for r in db.execute("SELECT seq FROM files WHERE status='COLLECTED'")}
    if stage4 and stage4.exists():
        with sqlite3.connect(stage4) as previous:
            for seq, sha, payload in previous.execute(
                """SELECT i.seq,i.sha,b.payload FROM items i JOIN blobs b ON b.sha=i.sha WHERE i.status='COLLECTED'"""
            ):
                if seq in by_seq and seq not in present:
                    if hashlib.sha256(payload).hexdigest() != sha:
                        raise ValueError("4단계 보존 원본 해시 불일치")
                    cache_file(db, *by_seq[seq], payload, "COLLECTED", "stage4")
    if stage5:
        packets = json.loads((stage5 / "source-packets.json").read_bytes())
        for packet in packets:
            for source in packet["files"].values():
                seq = official_sequence(source["url"])
                if seq not in by_seq:
                    continue
                payload = (stage5 / Path(source["file"]).name).read_bytes()
                if hashlib.sha256(payload).hexdigest() != source["sha256"]:
                    raise ValueError("5단계 보존 원본 해시 불일치")
                cache_file(db, *by_seq[seq], payload, "COLLECTED", "stage5")


def collect(db_path, plan, stage4=None, stage5=None, retry=False, workers=8):
    lock = threading.Lock()
    next_slot = time.monotonic()

    def receive(item):
        nonlocal next_slot
        with lock:
            slot = next_slot = max(time.monotonic(), next_slot + 0.10)
        time.sleep(max(0, slot - time.monotonic()))
        kind, url = item
        return kind, url, download(url, FILE_LIMIT)

    with sqlite3.connect(db_path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        seed_cache(db, plan, stage4, stage5)
        known = dict(db.execute("SELECT seq,status FROM files"))
        todo = [(kind, url) for kind, url in plan
                if official_sequence(url) not in known or (
                    retry and known[official_sequence(url)] in {"DOWNLOAD_FAILED", "NOT_FOUND", "INVALID_FILE"}
                )]
        print(f"official files {len(plan)}, fetch {len(todo)}", flush=True)
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for start in range(0, len(todo), workers * 5):
                for kind, url, result in pool.map(receive, todo[start:start + workers * 5]):
                    cache_file(db, kind, url, result.payload, "COLLECTED" if result.payload else result.status,
                               result.detail, result.received, result.requests)
                    done += 1
                print(f"files {done}/{len(todo)}", flush=True)
        print(list(db.execute("SELECT status,count(*),sum(size),sum(received) FROM files GROUP BY status")), flush=True)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--batch", type=Path, required=True)
    p.add_argument("--inventory", type=Path, required=True)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--stage4", type=Path)
    p.add_argument("--stage5", type=Path)
    p.add_argument("--retry", action="store_true")
    p.add_argument("--workers", type=int, choices=range(1, 13), default=8)
    args = p.parse_args()
    collect(args.cache, targets(load_annexes(args.batch, args.inventory)), args.stage4, args.stage5,
            args.retry, args.workers)
