"""Check the V2 attachment routes against recorded evidence and sample live URLs."""
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import collect_law_attachments as collector
import law_release_package as release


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


def verify_official_sample(expected):
    group, seq, url, checksum, size, fmt = expected
    transfer = collector.download(url, collector.FILE_LIMIT)
    if transfer.status == "RECEIVED":
        raw = transfer.payload
    else:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with build_opener(collector.OfficialRedirect()).open(request, timeout=30) as response:
            assert response.status == 200 and collector.official_sequence(response.geturl()) == seq
            raw = response.read(size + 1)
    assert len(raw) == size and sha256(raw).hexdigest() == checksum and collector.detect_format(raw) == fmt, url
    return {"group": group, "attachment_id": seq, "url": url, "http_status": 200,
            "sha256": checksum, "bytes": size, "format": fmt}


def live_samples(index, targets, direct):
    groups = defaultdict(list)
    for seq, (url, checksum, size) in targets.items():
        for kind in {owner["kind"] for owner in index[seq]["owners"]}:
            group = f"PDF:{kind}"
            groups[group].append((group, seq, url, checksum, size, "PDF"))
    for seq, (url, checksum, size, fmt, category) in direct.items():
        group = f"{category}:{fmt}" if category in ("HISTORY_IMAGE", "REASONS_FILE") else category
        groups[group].append((group, seq, url, checksum, size, fmt))
    assert groups.keys() == {"PDF:별표", "PDF:서식", "PDF:부록", "PDF:별도", "P1", "P2",
                             "HISTORY_IMAGE:GIF", "HISTORY_IMAGE:BMP",
                             "REASONS_FILE:PDF", "REASONS_FILE:HWP", "REASONS_FILE:HWPX"}
    chosen = [min(groups[group], key=lambda item: (item[4], item[1])) for group in sorted(groups)]
    assert len({item[2] for item in chosen}) == 11
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(verify_official_sample, chosen))


def verify_release_checksum(assets):
    with urlopen(assets["sha256_url"], timeout=30) as response:
        assert response.status == 200
        checksum = response.read(512).decode("ascii").split()
    name = Path(urlsplit(assets["zip_url"]).path).name
    assert checksum == [assets["zip_sha256"], name]
    return {"url": assets["sha256_url"], "http_status": 200, "zip_sha256": checksum[0]}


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
    recorded = {**targets, **direct}
    for seq, (url, checksum, size, *_) in recorded.items():
        assert refs[seq]["url"] == url and collector.official_sequence(url) == seq
        assert release.SHA256.fullmatch(checksum) and 0 < size <= collector.FILE_LIMIT
    checked_direct = Counter(row[-1] for row in direct.values())
    assert checked_direct == {"P1": 11, "P2": 44, "HISTORY_IMAGE": 165, "REASONS_FILE": 44}
    # These are the pinned metadata of previously verified PDFs. The verification index
    # carries their original URLs and hashes, with no cached binary package on the runner.
    index = {seq: item | {"status": "REFERENCE_ONLY"} for seq, item in refs.items()}
    for seq, (_, checksum, size) in targets.items():
        assert refs[seq]["kind"] == "pdf"
        index[seq].update(status="COLLECTED", format="PDF", sha256=checksum, bytes=size)
    alternatives = release.pdf_alternatives(index)
    releases = release.read_json(ROOT / "config/law_attachment_releases.json")
    for seq in scope:
        item = index[seq]
        assert item["status"] == "REFERENCE_ONLY" and item["url"] == refs[seq]["url"]
        if link := release.release_link(releases, seq, item):
            item["release"] = link
        if alternative := alternatives.get(seq):
            item["alternative_pdf"] = alternative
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
    sample_results = live_samples(index, targets, direct)
    checksum_result = verify_release_checksum(releases["assets"])
    retained = scope | targets.keys()
    output_index = release.encoded({seq: index[seq] for seq in retained})
    output.mkdir(parents=True)
    (output / "attachments.json").write_bytes(output_index)
    report = {"source_commit": fixture["source_commit"], "source_attachment_ids": len(refs),
              "scope_ids": len(scope), "missing": 0, "pdf_alternatives": len(images), "pdf_targets": len(targets),
              "history_and_reasons": checked_direct["HISTORY_IMAGE"] + checked_direct["REASONS_FILE"],
              "official_urls_checked_against_records": len(recorded), "live_official_urls": len(sample_results),
              "official_by_type": dict(checked_direct), "recorded_release_members": len(released),
              "live_samples": sample_results, "live_release_checksum": checksum_result, "scope_sha256": scope_digest,
              "artifact_index_ids": len(retained), "attachments_sha256": sha256(output_index).hexdigest()}
    (output / "report.json").write_bytes(release.encoded(report))
    print("V2_PRIORITY3_LOOKUP " + json.dumps({k: v for k, v in report.items() if k != "live_samples"}), flush=True)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as summary:
            summary.write(
                f"## V2 attachment route verification\n\n"
                f"- Existing attachment IDs resolved: {len(scope)}\n"
                f"- Images with a verified official substitute: {len(images)} ({len(targets)} PDF URLs)\n"
                f"- Original change-history and rationale URLs: {report['history_and_reasons']}\n"
                f"- Official URLs matched to recorded evidence: {len(recorded)}\n"
                f"- Representative official URLs retrieved: {len(sample_results)}\n"
                f"- Recorded Release member links: {len(released)} (checksum URL verified live)\n"
            )


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
