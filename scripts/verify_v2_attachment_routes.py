"""Verify the complete priority-one through priority-three attachment routes in Actions."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from hashlib import sha256
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, build_opener, urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import collect_law_attachments as collector
import law_release_package as release
from law_table_sources import SCHEMA as TABLE_CACHE_SCHEMA

PACE = Lock()
NEXT_REQUEST = 0.0


def official_url(value):
    source = urlsplit(value)
    assert source.netloc in ("", "law.go.kr", "www.law.go.kr"), value
    url = urlunsplit(("https", "www.law.go.kr", source.path, source.query, source.fragment))
    collector.official_sequence(url)
    return url


class Images(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.images = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attributes):
        if tag == "img":
            self.images.append(dict(attributes))


def inventory_for(laws):
    references, images = [], []
    fields = {"별표서식파일링크", "별표서식PDF파일링크", "별표서식이미지파일링크", "첨부파일링크"}
    sections = {"조문": "본문", "조문내용": "본문", "부칙": "부칙", "개정문": "개정문", "제개정이유": "제개정이유"}

    def walk(node, path):
        if isinstance(node, dict):
            for field, value in node.items():
                pointer = path + (field,)
                if field in fields:
                    values = value if isinstance(value, list) else [value]
                    for index, link in enumerate(values):
                        if link and link.strip():
                            place = pointer + ((str(index),) if isinstance(value, list) else ())
                            references.append((*owner, "/" + "/".join(place), field,
                                               node.get("별표구분"), node.get("별표키"), None, link, official_url(link)))
                else:
                    walk(value, pointer)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, path + (str(index),))
        elif isinstance(node, str) and "<img" in node.lower() and len(path) > 1 and path[1] in sections:
            section = sections[path[1]]
            for index, attrs in enumerate(Images(node).images):
                if attrs.get("src"):
                    url = official_url(attrs["src"])
                elif (image_id := attrs.get("id", "")).isascii() and image_id.isdecimal():
                    # Stage 3 verified the official viewer paths for ID-only images in this batch.
                    prefix = "" if owner[0].startswith("admrul:") and section != "본문" else "/LSW"
                    url = official_url(f"{prefix}/flDownload.do?flSeq={image_id}")
                else:
                    raise ValueError(f"Unresolved inline image: {owner[0]} {path}")
                images.append((*owner, "/" + "/".join(path), index, section, attrs.get("id"), attrs.get("src"),
                               url, None, None))

    for law in laws:
        owner = (law["source_key"], law["source_version"], law["title"])
        walk(law["raw_data"], ())
    return {"baseline_references": references, "worktree_reference_added": [],
            "worktree_reference_removed": [], "worktree_inline_images": images}


def rate_limit():
    global NEXT_REQUEST
    with PACE:
        sleep(max(0.0, NEXT_REQUEST - monotonic()))
        NEXT_REQUEST = monotonic() + 0.08


def official_bytes(expected):
    url, checksum, size, fmt = expected
    rate_limit()
    transfer = collector.download(url, collector.FILE_LIMIT)
    if transfer.status == "RECEIVED":
        raw = transfer.payload
    else:
        # Large official PDFs can need a longer response window on a hosted runner.
        rate_limit()
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with build_opener(collector.OfficialRedirect()).open(request, timeout=65) as response:
            assert response.status == 200 and collector.official_sequence(response.geturl()) == collector.official_sequence(url)
            raw = response.read(size + 1)
    assert len(raw) == size and sha256(raw).hexdigest() == checksum and collector.detect_format(raw) == fmt, url
    return raw


def verify_direct(rows):
    def get_one(expected):
        official_bytes(expected[:4])
        return expected[4]

    with ThreadPoolExecutor(max_workers=8) as pool:
        return Counter(pool.map(get_one, rows.values()))


def prepare_cache(root):
    stage6 = root / "law-v2-stage6/official.sqlite3"
    pilot = root / "law-v2-stage4-pilot/pilot.sqlite3"
    for file, schema in ((stage6, TABLE_CACHE_SCHEMA), (pilot, collector.SCHEMA)):
        file.parent.mkdir(parents=True)
        with closing(sqlite3.connect(file)) as db:
            db.executescript(schema)
    return stage6


def populate_pdfs(database, targets):
    catalog = []
    with closing(sqlite3.connect(database)) as db, ThreadPoolExecutor(max_workers=8) as pool:
        pending = {pool.submit(official_bytes, [*target, "PDF"]): seq for seq, target in targets.items()}
        for i, future in enumerate(as_completed(pending), 1):
            seq = pending[future]
            url, checksum, size = targets[seq]
            db.execute("INSERT OR IGNORE INTO blobs VALUES (?,?)", (checksum, future.result()))
            db.execute("INSERT INTO files VALUES (?,?,'pdf','COLLECTED','','PDF',?,?,?,1)",
                       (seq, url, checksum, size, size))
            catalog.append({"sources": [{"url": url, "kind": "pdf", "status": "COLLECTED",
                                         "format": "PDF", "sha": checksum, "size": size}]})
            if i % 200 == 0:
                print(f"Verified official PDFs: {i}/{len(targets)}", flush=True)
        db.commit()
    return catalog


def verify_release(index, released):
    assert len(released) == 76
    release_links = {seq: index[seq]["release"] for seq in released}
    assets = release.read_json(ROOT / "config/law_attachment_releases.json")["assets"]
    with urlopen(assets["zip_url"], timeout=45) as response:
        raw = response.read(3 * 1024 * 1024)
    with urlopen(assets["sha256_url"], timeout=30) as response:
        checksum = response.read(512).decode("ascii").split()
    name = Path(urlsplit(assets["zip_url"]).path).name
    assert checksum == [assets["zip_sha256"], name]
    assert sha256(raw).hexdigest() == assets["zip_sha256"]
    with ZipFile(BytesIO(raw)) as archive:
        records = {row["attachment_id"]: row for row in json.loads(archive.read("sources.json"))}
        assert archive.testzip() is None and records.keys() == release_links.keys()
        for seq, link in release_links.items():
            record = records[seq]
            assert record["official_url"] == index[seq]["url"]
            assert link == assets | {"member": record["zip_member"], "member_sha256": record["sha256"],
                                     "member_bytes": record["bytes"]}
            member = archive.read(link["member"])
            assert sha256(member).hexdigest() == link["member_sha256"] and len(member) == link["member_bytes"]
    return assets["zip_sha256"]


def main(output):
    fixture = release.read_json(ROOT / "scripts/priority3-action-pins.json")
    images, targets, direct = fixture["image_pdf_ids"], fixture["verified_pdfs"], fixture["direct"]
    released = set(fixture["released_ids"])
    scope = {*images, *direct, *released}
    assert (len(images), len(targets), len(direct), len(released), len(scope)) == (3886, 2258, 264, 76, 4226)
    assert set(images.values()) == targets.keys() and scope.isdisjoint(targets)
    laws = release.read_json(ROOT / "laws_data.json")["data"]
    assert len(laws) == 167
    inventory = inventory_for(laws)
    refs, _ = release.file_refs(inventory, [])
    assert len(refs) == 9014 and scope | targets.keys() <= refs.keys()
    for seq, data in direct.items():
        assert refs[seq]["url"] == data[0]
    for seq, data in targets.items():
        assert refs[seq]["url"] == data[0]
    retained = scope | targets.keys()
    inventory["baseline_references"] = [
        r for r in inventory["baseline_references"] if collector.official_sequence(r[-1]) in retained
    ]
    inventory["worktree_inline_images"] = [
        r for r in inventory["worktree_inline_images"] if collector.official_sequence(r[8]) in retained
    ]

    output.mkdir(parents=True)
    cache_dir = output.parent / "cache"
    cache = prepare_cache(cache_dir)
    with ThreadPoolExecutor(max_workers=1) as pool:
        direct_check = pool.submit(verify_direct, direct)
        catalog = populate_pdfs(cache, targets)
        checked_direct = direct_check.result()
    assert checked_direct == {"P1": 11, "P2": 44, "HISTORY_IMAGE": 165, "REASONS_FILE": 44}
    index = release.package_attachments(output.parent, inventory, catalog, cache_dir, 128 << 20, {})
    assert index.keys() == retained
    for seq in scope:
        item = index[seq]
        assert item["status"] == "REFERENCE_ONLY" and item["url"] == refs[seq]["url"]
        assert ("release" in item) == (seq in released)
        assert ("alternative_pdf" in item) == (seq in images)
        if seq in images:
            pdf = images[seq]
            assert item["alternative_pdf"] == {"attachment_id": pdf, "url": targets[pdf][0]}
    for seq, (url, digest, size) in targets.items():
        item = index[seq]
        assert (item["url"], item["sha256"], item["bytes"], item["format"]) == (url, digest, size, "PDF")
    scope_digest = sha256(release.encoded({seq: index[seq] for seq in scope})).hexdigest()
    assert scope_digest == fixture["scope_sha256"]
    archive_digest = verify_release(index, released)
    output_index = release.encoded(index)
    (output / "attachments.json").write_bytes(output_index)
    report = {"source_commit": fixture["source_commit"], "source_attachment_ids": len(refs),
              "scope_ids": len(scope), "missing": 0, "pdf_alternatives": len(images), "pdf_targets": len(targets),
              "history_and_reasons": checked_direct["HISTORY_IMAGE"] + checked_direct["REASONS_FILE"],
              "official_urls_retrieved": len(targets) + sum(checked_direct.values()),
              "official_by_type": dict(checked_direct), "release_members": len(released),
              "release_zip_sha256": archive_digest, "scope_sha256": scope_digest,
              "artifact_index_ids": len(index), "attachments_sha256": sha256(output_index).hexdigest()}
    (output / "report.json").write_bytes(release.encoded(report))
    print("V2_PRIORITY3_LOOKUP " + json.dumps(report), flush=True)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"## V2 attachment route verification\n\n"
                f"- Existing attachment IDs resolved: {len(scope)}\n"
                f"- Images with a verified official substitute: {len(images)} ({len(targets)} PDF URLs)\n"
                f"- Original change-history and rationale URLs: {report['history_and_reasons']}\n"
                f"- Official URLs retrieved: {report['official_urls_retrieved']}\n"
                f"- Published Release members checked: {len(released)}\n"
            )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
