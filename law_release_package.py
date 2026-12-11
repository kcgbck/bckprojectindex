"""Build, verify and promote an isolated V2 validation release."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from collect_law_attachments import detect_format, official_sequence

SCHEMA = "2.0"
ROOT = Path(__file__).resolve().parent
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
SECTION = re.compile(
    r"(?m)^={80}\n【법령명】 (.+?) \(No\. (\d+)\)\n【분류】 ([^\n]+)\n={80}\n\n"
)
BUNDLE_MAX = int(6.4 * 1024 * 1024)  # Match the existing NotebookLM split rule.
RESERVED = re.compile(r"(?i)^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def read_json(path):
    return json.loads(path.read_bytes())


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def stream_record(stream):
    checksum = hashlib.sha256()
    size = 0
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(block)
        size += len(block)
    return {"sha256": checksum.hexdigest(), "bytes": size}


def file_record(path):
    with path.open("rb") as stream:
        return stream_record(stream)


def safe_member(name):
    posix = PurePosixPath(name)
    require(bool(name) and name == posix.as_posix() and not posix.is_absolute()
            and all(part not in (".", "..") and not part.endswith((".", " "))
                    and not RESERVED.match(part) and not re.search(r'[:\\<>?"*|\x00-\x1f]', part)
                    for part in posix.parts), f"지원하지 않는 패키지 파일명 {name!r}")
    return name


class Archive:
    def __init__(self, folder, name):
        self.path = folder / name
        self.members = {}
        self.file = ZipFile(self.path, "x", compression=ZIP_DEFLATED, compresslevel=2)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.file.close()

    def add(self, name, data):
        safe_member(name)
        require(name not in self.members, f"ZIP에 같은 이름이 두 번 나타남: {name}")
        meta = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
        meta.external_attr = 0o100644 << 16
        self.file.writestr(meta, data, compress_type=ZIP_DEFLATED, compresslevel=2)
        self.members[name] = {"sha256": digest(data), "bytes": len(data)}

    def add_file(self, name, path):
        self.add(name, path.read_bytes())

    def record(self):
        return file_record(self.path) | {"members": self.members}


def bundle_members(release_dir, sources, expected_titles=None):
    result = {}
    seen = set()
    fragments = {}

    def check_original(title, value):
        if release_dir is not None:
            plain = json.loads(release_dir.read("laws_txt/" + title + ".txt"))
            require(value == plain, f"NotebookLM 개별 TXT 본문 불일치: {title}")
    for name, raw in sorted(sources.items()):
        source = raw.decode("utf-8")
        matches = list(SECTION.finditer(source))
        require(name.endswith(".txt") and matches and matches[0].start() == 0, f"NotebookLM 헤더 오류: {name}")
        require(0 < len(raw) <= BUNDLE_MAX and len(source.split()) < 500_000, f"NotebookLM 용량 초과: {name}")
        law_entries = []
        for idx, match in enumerate(matches):
            title, number, category = match.groups()
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(source)
            content = source[match.end():end]
            entry = {"title": title, "number": int(number), "category": category}
            piece = re.match(r"【원천 분할】 (\d+)/(\d+)\n", content)
            require(title not in seen, f"NotebookLM 법령 중복: {title}")
            if piece:
                part, total = map(int, piece.groups())
                require(len(matches) == 1 and 2 <= total <= 1024 and 1 <= part <= total,
                        f"NotebookLM 분할 정보 오류: {title}")
                signature = (entry["number"], category, total)
                prior, pieces = fragments.setdefault(title, (signature, {}))
                require(prior == signature and part not in pieces, f"NotebookLM 분할 중복 또는 버전 불일치: {title}")
                pieces[part] = content[piece.end():]
                entry.update(fragment=part, fragment_total=total)
            else:
                require(title not in fragments, f"NotebookLM 분할 및 전체 법령 중복: {title}")
                check_original(title, json.loads(content.strip()))
                seen.add(title)
            law_entries.append(entry)
        result[name] = {"bytes": len(raw), "whitespace_words": len(source.split()),
                        "sha256": digest(raw), "laws": law_entries}
    for title, ((_, _, total), pieces) in fragments.items():
        require(set(pieces) == set(range(1, total + 1)), f"NotebookLM 분할 누락: {title}")
        check_original(title, json.loads("".join(pieces[i] for i in range(1, total + 1)).strip()))
        seen.add(title)
    require(result and (expected_titles is None or seen == expected_titles), "NotebookLM 통합본 법령 구성 불일치")
    return result


def split_layout(bundles):
    return {name: data["laws"] for name, data in bundles.items()}


def build_notebook(batch, temp):
    for check in ("validate_batch_publication.cjs", "validate_laws.js"):
        subprocess.run(["node", str(ROOT / check), str(batch)], check=True)
    shutil.copy2(ROOT / "build_consolidated_txt.js", temp)
    (temp / "config").mkdir()
    shutil.copy2(ROOT / "config/law_registry.json", temp / "config")
    shutil.copytree(batch / "laws_txt", temp / "laws_txt")
    subprocess.run(["node", str(temp / "build_consolidated_txt.js")], check=True)
    return {p.name: p.read_bytes() for p in (temp / "laws_consolidated").glob("*.txt")}


def appendices_key(row):
    return row["source_key"], row["source_version"], row["kind"], row["annex_key"]


def read_evidence(evidence_root, batch_json):
    docs = evidence_root / "docs"
    state = evidence_root / ".agent-state"
    inventory_path = docs / "law_source_v2_stage3_inventory.json"
    versions_path = docs / "law_source_v2_stage7_manifest.json"
    events_path = docs / "law_source_v2_stage7_events.json"
    tables_dir = state / "law-v2-stage6/verified"
    version_info, inventory, events = map(read_json, (versions_path, inventory_path, events_path))
    table_summary = read_json(tables_dir / "summary.json")
    require(batch_json == inventory["worktree_json_sha256"] == version_info["snapshot_sha256"]
            == table_summary["batch_sha256"] == events["comparisons"][-1]["after_sha256"],
            "원천·첨부 조사·표 결과·버전 보고서 배치 SHA 불일치")
    return inventory, version_info, tables_dir, inventory_path, versions_path, events_path


def file_refs(inventory, catalog):
    # Official file numbers join the lookup inventory, table evidence and immutable cached bytes.
    removed = {tuple(r) for r in inventory["worktree_reference_removed"]}
    items = [r for r in inventory["baseline_references"] if tuple(r) not in removed]
    items += inventory["worktree_reference_added"]
    refs = {}
    def add(url, label, owner):
        if not url:
            return
        seq = official_sequence(url)
        row = refs.setdefault(seq, {"url": url, "kind": label, "owners": []})
        require(row["kind"] == label, f"공식 첨부 형식 충돌: {seq}")
        if owner not in row["owners"]:
            row["owners"].append(owner)
    for source, version, _, ptr, field, kind, key, _, _, url in items:
        if field == "별표서식PDF파일링크":
            label = "pdf"
        elif field == "별표서식파일링크":
            label = "office"
        elif field == "별표서식이미지파일링크":
            label = "image"
        else:
            label = "other"
        add(url, label, {"source_key": source, "source_version": version, "kind": kind,
                         "annex_key": key, "pointer": ptr})
    for source, version, _, ptr, _, role, _, _, url, _, _ in inventory["worktree_inline_images"]:
        add(url, "image", {"source_key": source, "source_version": version, "kind": role,
                           "annex_key": None, "pointer": ptr})
    source_format = {"pdf": {"PDF"}, "office": {"HWP", "HWPX"}}
    evidence = {}
    for row in catalog:
        for f in row["sources"]:
            seq = official_sequence(f["url"])
            require(seq in refs and f["kind"] == refs[seq]["kind"], f"표와 첨부 목록 불일치: {seq}")
            if f["status"] == "COLLECTED":
                require(f["format"] in source_format[f["kind"]], f"수신 첨부 형식 불일치: {seq}")
                current = {"sha256": f["sha"], "bytes": f["size"], "format": f["format"]}
                require(evidence.setdefault(seq, current) == current, f"같은 첨부에 다른 표 증빙: {seq}")
    return refs, evidence


def release_link(releases, seq, item):
    record = releases["files"].get(seq)
    if record is None or record["official_url"] != item["url"]:
        return None
    owner = (record["source_key"], record["source_version"], record["source_pointer"])
    if not any((row["source_key"], row["source_version"], row["pointer"]) == owner for row in item["owners"]):
        return None
    if "sha256" in item and (item["sha256"], item["bytes"]) != (record["sha256"], record["bytes"]):
        return None
    return releases["assets"] | {"member": record["zip_member"], "member_sha256": record["sha256"],
                                 "member_bytes": record["bytes"]}


def annex_attachment_key(owner):
    annex, _, _ = owner["pointer"].rpartition("/별표서식")
    if annex and owner["annex_key"] is not None:
        return (*appendices_key(owner), annex)
    return None


def pdf_alternatives(attachments):
    pdfs = {}
    for seq, item in attachments.items():
        if item["kind"] == "pdf":
            for owner in item["owners"]:
                key = annex_attachment_key(owner)
                if key is not None:
                    pdfs.setdefault(key, set()).add(seq)

    alternatives = {}
    for seq, item in attachments.items():
        if item["kind"] != "image" or item["status"] != "REFERENCE_ONLY":
            continue
        # Every owner must identify the same unambiguous PDF from the same annex node.
        matches = {tuple(sorted(pdfs.get(annex_attachment_key(owner), ()))) for owner in item["owners"]}
        if len(matches) != 1:
            continue
        candidates, = matches
        if len(candidates) != 1:
            continue
        target, = candidates
        pdf = attachments[target]
        if pdf["status"] == "COLLECTED" and pdf.get("format") == "PDF":
            alternatives[seq] = {"attachment_id": target, "url": pdf["url"]}
    return alternatives


def package_attachments(output, inventory, catalog, cache_dir, max_bytes, packages):
    refs, table_evidence = file_refs(inventory, catalog)
    status = {}
    stage6 = cache_dir / "law-v2-stage6/official.sqlite3"
    stage4 = cache_dir / "law-v2-stage4-pilot/pilot.sqlite3"
    source_kinds = {"PDF": "pdf", "HWP": "hwp", "HWPX": "hwp",
                    "BMP": "images", "GIF": "images", "JPEG": "images", "PNG": "images"}
    with closing(sqlite3.connect(stage6.as_uri() + "?mode=ro", uri=True)) as recent, \
            closing(sqlite3.connect(stage4.as_uri() + "?mode=ro", uri=True)) as pilot:
        newest = {r[0]: r[1:] for r in recent.execute("SELECT seq,sha,size,format FROM files WHERE status='COLLECTED'")}
        prior = {r[0]: r[1:] for r in pilot.execute(
            "SELECT i.seq,i.sha,length(b.payload),b.format FROM items i JOIN blobs b ON b.sha=i.sha WHERE i.status='COLLECTED'"
        )}
        require(set(newest) == set(table_evidence), "표 검증 첨부 4,726개와 캐시 키 불일치")
        for seq, (checksum, size, fmt) in newest.items():
            require(table_evidence[seq] == dict(sha256=checksum, bytes=size, format=fmt), f"표 첨부 해시 불일치: {seq}")
        groups = {}
        for seq in sorted(refs, key=int):
            item = refs[seq]
            observed = newest.get(seq) or prior.get(seq)
            if observed is None:
                status[seq] = item | {"status": "REFERENCE_ONLY"}
                continue
            checksum, size, fmt = observed
            require(fmt in source_kinds, f"지원하지 않는 첨부 종류: {fmt}")
            cached = "stage6" if seq in newest else "stage4"
            status[seq] = item | {"status": "COLLECTED", "sha256": checksum, "bytes": size,
                                  "format": fmt, "evidence": cached}
            groups.setdefault(source_kinds[fmt], []).append(seq)
        for label, seqs in sorted(groups.items()):
            shards = [[]]
            total = 0
            for seq in seqs:
                size = status[seq]["bytes"]
                if shards[-1] and total + size > max_bytes:
                    shards.append([])
                    total = 0
                shards[-1].append(seq)
                total += size
            for index, shard in enumerate(shards, 1):
                name = f"laws-{label}-{index:03d}.zip"
                with Archive(output, name) as archive:
                    for seq in shard:
                        meta = status[seq]
                        conn, column = (recent, "content") if meta["evidence"] == "stage6" else (pilot, "payload")
                        raw, = conn.execute(f"SELECT {column} FROM blobs WHERE sha=?", (meta["sha256"],)).fetchone()
                        require(len(raw) == meta["bytes"] and digest(raw) == meta["sha256"]
                                and detect_format(raw) == meta["format"], f"저장한 원천 바이트 불일치: {seq}")
                        member = f"flSeq/{seq}.{meta['format'].lower()}"
                        archive.add(member, raw)
                        meta.update(package=name, member=member)
                packages[name] = archive.record()
    releases = read_json(ROOT / "config/law_attachment_releases.json")
    for seq, item in status.items():
        link = release_link(releases, seq, item)
        if link is not None:
            item["release"] = link
    for seq, alternative in pdf_alternatives(status).items():
        status[seq]["alternative_pdf"] = alternative
    return status


def manifest_identity(manifest):
    return digest(encoded({k: v for k, v in manifest.items() if k != "snapshot_id"}))


def write_package_metadata(directory, manifest):
    manifest["snapshot_id"] = manifest_identity(manifest)
    (directory / "manifest.json").write_bytes(encoded(manifest))
    rows = {name: info["sha256"] for (name, info) in manifest["packages"].items()}
    rows["manifest.json"] = file_record(directory / "manifest.json")["sha256"]
    (directory / "SHA256SUMS.txt").write_bytes("".join(f"{checksum}  {name}\n" for name, checksum in sorted(rows.items())).encode("ascii"))


def build(batch, evidence_root, output, base_commit, baseline, shard_bytes):
    require(COMMIT.fullmatch(base_commit), "운영 기준 커밋 SHA는 40자리여야 합니다.")
    batch_path = batch / "laws_data.json"
    stamp = file_record(batch_path)["sha256"]
    inventory, versions, table_dir, inv_path, mv_path, ev_path = read_evidence(evidence_root, stamp)
    catalog = read_json(table_dir / "catalog.json")["items"]
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        new_sources = build_notebook(batch, Path(scratch))
    notebook_info = bundle_members(None, new_sources)
    previous = bundle_members(None, {p.name: p.read_bytes() for p in baseline.glob("*.txt")})
    require(split_layout(notebook_info) == split_layout(previous), "기존 NotebookLM 통합본 배치·파일명 변경")
    output.mkdir()
    packages = {}
    with Archive(output, "laws-current.zip") as current:
        current.add_file("laws_data.json", batch_path)
        for text in sorted((batch / "laws_txt").glob("*.txt")):
            current.add_file("laws_txt/" + text.name, text)
    packages[current.path.name] = current.record()
    upcoming = [v for row in versions["sources"] for v in row["versions"] if v["status"] == "UPCOMING"]
    with Archive(output, "laws-upcoming.zip") as future:
        future.add("versions.json", encoded({"coverage": "FIXED_MANIFEST_ONLY", "versions": upcoming}))
    packages[future.path.name] = future.record()
    with Archive(output, "laws-notebooklm.zip") as notebook:
        for name, raw in sorted(new_sources.items()):
            notebook.add(name, raw)
    packages[notebook.path.name] = notebook.record()
    with Archive(output, "laws-tables.zip") as tables:
        for row in catalog:
            if row["status"] == "PASS":
                file = row["outputs"]["json"]
                safe_member(file)
                tables.add_file(file, table_dir / file)
    packages[tables.path.name] = tables.record()
    with Archive(output, "laws-html.zip") as html:
        for file in sorted(p for p in table_dir.rglob("*") if p.is_file()):
            html.add_file(file.relative_to(table_dir).as_posix(), file)
    packages[html.path.name] = html.record()
    attachments = package_attachments(output, inventory, catalog, evidence_root / ".agent-state", shard_bytes, packages)
    with Archive(output, "laws-evidence.zip") as audit:
        audit.add_file("version-manifest.json", mv_path)
        audit.add_file("change-events.json", ev_path)
        audit.add_file("attachment-survey.json", inv_path)
        audit.add("attachments.json", encoded(attachments))
        archived = [v for law in versions["sources"] for v in law["versions"] if v["status"] == "HISTORICAL"]
        for old in archived:
            rel = safe_member(old["archive"])
            require(file_record(batch / rel)["sha256"] == old["archive_file_sha256"], f"과거 원문 해시 불일치: {rel}")
            audit.add_file(rel, batch / rel)
    packages[audit.path.name] = audit.record()
    manifest = {
        "schema_version": SCHEMA, "scope": "LOCAL_VALIDATION", "base_commit": base_commit,
        "batch_sha256": stamp, "as_of_kst": versions["as_of_kst"], "packages": packages,
        "attachment_release_links": sum("release" in item for item in attachments.values()),
        "attachment_pdf_alternatives": sum("alternative_pdf" in item for item in attachments.values()),
        "notebooklm": {"files": notebook_info, "baseline_file_count": len(previous),
                       "baseline_unchanged_files": sum(notebook_info[f]["sha256"] == v["sha256"]
                                                       for f, v in previous.items())},
        "coverage": {"laws": len(versions["sources"]), "annexes": len(catalog), "upcoming": len(upcoming),
                     "table_status": dict(Counter(r["status"] for r in catalog)),
                     "attachment_status": dict(Counter(r["status"] for r in attachments.values())),
                     "attachment_kind_counts": dict(Counter(f"{r['kind']}:{r['status']}" for r in attachments.values()))},
    }
    write_package_metadata(output, manifest)
    return verify(output, expected_base=base_commit)


def inspect_zip(path, declared):
    seen = set()
    with ZipFile(path) as z:
        actual = {}
        for member in z.infolist():
            name = safe_member(member.filename)
            mode = (member.external_attr >> 16) & 0o170000
            require(name.casefold() not in seen and not member.is_dir() and mode in (0, 0o100000),
                    f"ZIP 중복·비일반 파일 엔트리: {name}")
            seen.add(name.casefold())
            want = declared.get(name)
            require(want and member.file_size == want["bytes"], f"ZIP 내부 크기 불일치: {name}")
            with z.open(member) as stream:
                actual[name] = stream_record(stream)
        require(actual == declared, f"ZIP 내부 파일 SHA-256 불일치: {path.name}")


def verify_semantics(folder, manifest):
    paths = ["laws-current.zip", "laws-upcoming.zip", "laws-notebooklm.zip", "laws-evidence.zip",
             "laws-tables.zip", "laws-html.zip"]
    with ZipFile(folder / paths[0]) as source, ZipFile(folder / paths[1]) as upcoming, \
            ZipFile(folder / paths[2]) as notebook, ZipFile(folder / paths[3]) as evidence, \
            ZipFile(folder / paths[4]) as tables, ZipFile(folder / paths[5]) as html:
        raw = source.read("laws_data.json")
        batch = json.loads(raw)["data"]
        registry = {r["id"]: r for r in batch}
        require(len(registry) == len(batch) == manifest["coverage"]["laws"], "본문 스냅샷 법령 수 불일치")
        require(source.namelist() and set(source.namelist()) == {"laws_data.json"} | {
            "laws_txt/" + r["title"] + ".txt" for r in batch}, "호환 TXT 구성 불일치")
        for row in batch:
            require(json.loads(source.read("laws_txt/" + row["title"] + ".txt")) == row["raw_data"],
                    f"배치와 개별 TXT가 다름: {row['title']}")
        notebook_details = bundle_members(source, {f: notebook.read(f) for f in notebook.namelist()},
                                          {row["title"] for row in batch})
        require(notebook_details == manifest["notebooklm"]["files"], "NotebookLM 매니페스트와 실제 통합본 불일치")
        versions = json.loads(evidence.read("version-manifest.json"))
        changes = json.loads(evidence.read("change-events.json"))
        inventory = json.loads(evidence.read("attachment-survey.json"))
        table_summary = json.loads(html.read("summary.json"))
        stamp = digest(raw)
        require(stamp == manifest["batch_sha256"] == versions["snapshot_sha256"]
                == changes["comparisons"][-1]["after_sha256"] == inventory["worktree_json_sha256"]
                == table_summary["batch_sha256"], "패키지 세부 자료의 스냅샷 SHA 불일치")
        require(versions["as_of_kst"] == manifest["as_of_kst"], "스냅샷 기준일 불일치")
        checked = {}
        archived = set()
        for law in versions["sources"]:
            key = law["legacy_id"]
            require(key not in checked and key in registry, f"기존 소비자 키 중복 또는 누락: {key}")
            row = registry[key]
            active = [v for v in law["versions"] if v["status"] == "CURRENT"]
            require(len(active) == 1, f"현행 상태 오류: {key}")
            v = active[0]
            require((v["source_key"], v["version"], v["effective_date"]) ==
                    (row["source_key"], row["source_version"], row["effective_date"]),
                    f"현행 원천 버전 또는 시행일 불일치: {key}")
            checked[key] = row
            for old in law["versions"]:
                if old["status"] == "HISTORICAL":
                    rel = safe_member(old["archive"])
                    archived.add(rel)
                    require(digest(evidence.read(rel)) == old["archive_file_sha256"], f"과거 원천 해시 불일치: {rel}")
        require(checked.keys() == registry.keys(), "이력 자료 법령 수 불일치")
        restrict = {"version-manifest.json", "change-events.json", "attachment-survey.json", "attachments.json"}
        require(set(evidence.namelist()) == restrict | archived, "예상하지 않은 이력 자료가 패키지에 있음")
        expected_upcoming = [v for row in versions["sources"] for v in row["versions"] if v["status"] == "UPCOMING"]
        require(upcoming.namelist() == ["versions.json"]
                and json.loads(upcoming.read("versions.json")) ==
                {"coverage": "FIXED_MANIFEST_ONLY", "versions": expected_upcoming}, "시행 예정 영역 혼입 또는 누락")
        catalog = json.loads(html.read("catalog.json"))["items"]
        dropped = {tuple(r[:5]) for r in inventory["worktree_annex_removed"]}
        annexes = [r for r in inventory["baseline_annex_entries"] if tuple(r[:5]) not in dropped]
        annexes += inventory["worktree_annex_added"]
        observed = {appendices_key(r) for r in catalog}
        require(observed == {tuple(r[:4]) for r in annexes} and len(observed) == len(catalog),
                "별표 조사와 표 카탈로그 일치 실패")
        refs, table_evidence = file_refs(inventory, catalog)
        attachments = json.loads(evidence.read("attachments.json"))
        require(attachments.keys() == refs.keys(), "첨부 조사와 부속 패키지 키 불일치")
        # Earlier snapshots have no release links and remain verifiable.
        releases = (read_json(ROOT / "config/law_attachment_releases.json")
                    if "attachment_release_links" in manifest else None)
        alternatives = pdf_alternatives(attachments) if "attachment_pdf_alternatives" in manifest else {}
        release_count = 0
        actual_originals = set()
        current_versions = {(r["source_key"], r["source_version"]) for r in batch}
        for seq, item in attachments.items():
            require(all((o["source_key"], o["source_version"]) in current_versions for o in item["owners"]),
                    f"첨부 원본의 소속 버전 불일치: {seq}")
            require(all(item[k] == v for k, v in refs[seq].items()), f"공식 원본 연결 불일치: {seq}")
            if item["status"] == "COLLECTED":
                package, name = item["package"], item["member"]
                require(package not in paths and package in manifest["packages"], "첨부 ZIP 이름 불일치")
                meta = manifest["packages"][package]["members"].get(name)
                require(meta == {"sha256": item["sha256"], "bytes": item["bytes"]}, f"첨부 해시·크기 불일치: {seq}")
                require(name == f"flSeq/{seq}.{item['format'].lower()}", f"첨부 엔트리 위치 오류: {seq}")
                actual_originals.add((package, name))
            else:
                require(item["status"] == "REFERENCE_ONLY" and "package" not in item and "sha256" not in item,
                        f"미수신 URL의 원본 발행 표시: {seq}")
            link = release_link(releases, seq, item) if releases is not None else None
            require("release" not in item if link is None else item.get("release") == link,
                    f"검증 릴리스 첨부 링크 불일치: {seq}")
            release_count += link is not None
            alternative = alternatives.get(seq)
            require("alternative_pdf" not in item if alternative is None else item.get("alternative_pdf") == alternative,
                    f"첨부 대체 PDF 링크 불일치: {seq}")
        require(release_count == manifest.get("attachment_release_links", 0), "검증 릴리스 첨부 집계 불일치")
        require(len(alternatives) == manifest.get("attachment_pdf_alternatives", 0), "첨부 대체 PDF 집계 불일치")
        declared_originals = {(pack, name) for pack, info in manifest["packages"].items()
                              if pack not in paths for name in info["members"]}
        require(actual_originals == declared_originals, "출처가 없는 첨부 ZIP 자료")
        require(all(attachments[seq]["status"] == "COLLECTED"
                    and all(attachments[seq][k] == v for k, v in want.items())
                    for seq, want in table_evidence.items()), "표 판정에 사용한 원천 버전 해시 불일치")
        outputs = set()
        html_paths = {"index.html", "catalog.json", "summary.json", "styles.css"}
        for row in catalog:
            if row["status"] != "PASS":
                require("outputs" not in row, "미검증 표의 구조화 파일이 발견됨")
                continue
            entries = row["outputs"]
            require(set(entries) == {"json", "html", "cards"}, "PASS 표의 세 출력 누락")
            name = safe_member(entries["json"])
            obj = tables.read(name)
            extracted = json.loads(obj)
            require(extracted["status"] == "PASS" and appendices_key(extracted) == appendices_key(row)
                    and extracted["sources"] == row["sources"] and obj == html.read(name), "PASS 표의 원천 연결 불일치")
            vm = [v for v in row["sources"] if v["status"] == "COLLECTED"]
            require({v["kind"] for v in vm} >= {"office", "pdf"}, "PASS 표의 독립 원천이 빠짐")
            for encoding, output in entries.items():
                safe_member(output)
                require(output not in html_paths, "다른 표의 출력 경로와 중복됨")
                html_paths.add(output)
                if encoding != "json":
                    require(row["original"]["url"].encode() in html.read(output), "표 HTML의 공식 원본 링크 누락")
            outputs.add(name)
        require(outputs == set(tables.namelist()) and html_paths == set(html.namelist()), "고아 또는 미검증 표 출력")
        actual_coverage = {"laws": len(checked), "annexes": len(catalog), "upcoming": len(expected_upcoming),
                           "table_status": dict(Counter(r["status"] for r in catalog)),
                           "attachment_status": dict(Counter(r["status"] for r in attachments.values())),
                           "attachment_kind_counts": dict(Counter(
                               f"{r['kind']}:{r['status']}" for r in attachments.values()))}
        require(actual_coverage == manifest["coverage"], "패키지 집계와 매니페스트 불일치")
    return actual_coverage


def verify(folder, expected_base=None, expected_batch=None, expected_manifest=None):
    manifest_path = folder / "manifest.json"
    sums_path = folder / "SHA256SUMS.txt"
    require(not manifest_path.is_symlink() and not sums_path.is_symlink(), "매니페스트 또는 해시 목록이 링크입니다.")
    manifest_sha = file_record(manifest_path)["sha256"]
    if expected_manifest is not None:
        require(expected_manifest == manifest_sha, "요청된 매니페스트 해시와 패키지가 다름")
    manifest = read_json(manifest_path)
    require(manifest["schema_version"] == SCHEMA and manifest["scope"] == "LOCAL_VALIDATION",
            "검증 전용 패키지 스키마 또는 범위 불일치")
    require(manifest["snapshot_id"] == manifest_identity(manifest), "스냅샷 ID와 매니페스트 불일치")
    require(COMMIT.fullmatch(manifest["base_commit"]), "기준 커밋 형식 오류")
    require(SHA256.fullmatch(manifest["batch_sha256"]), "배치 해시 형식 오류")
    if expected_base is not None:
        require(expected_base == manifest["base_commit"], "요청된 기준 커밋과 패키지가 다름")
    if expected_batch is not None:
        require(expected_batch == manifest["batch_sha256"], "요청된 배치 해시와 패키지가 다름")
    packages = manifest["packages"]
    listed = set(packages) | {"manifest.json", "SHA256SUMS.txt"}
    require({p.name for p in folder.iterdir()} == listed, "검증용 패키지 디렉터리 파일 누락 또는 추가")
    sums = {name: entry["sha256"] for name, entry in packages.items()} | {"manifest.json": manifest_sha}
    require((folder / "SHA256SUMS.txt").read_text(encoding="ascii") ==
            "".join(f"{sha}  {name}\n" for name, sha in sorted(sums.items())), "SHA256SUMS와 매니페스트 불일치")
    for name, expected in packages.items():
        require(safe_member(name) == Path(name).name and name.endswith(".zip"), "ZIP 파일명 경로 오류")
        path = folder / name
        require(not path.is_symlink() and file_record(path) == {"sha256": expected["sha256"], "bytes": expected["bytes"]},
                f"패키지 SHA-256 또는 크기 불일치: {name}")
        inspect_zip(path, expected["members"])
    actual = verify_semantics(folder, manifest)
    return {"snapshot_id": manifest["snapshot_id"], "manifest_sha256": manifest_sha,
            "base_commit": manifest["base_commit"], "batch_sha256": manifest["batch_sha256"],
            "archives": len(packages), "entries": sum(len(p["members"]) for p in packages.values()),
            "archive_bytes": sum(p["bytes"] for p in packages.values()), "coverage": actual,
            "notebooklm": manifest["notebooklm"]}


def latest(store):
    pointer = store / "latest.json"
    if not pointer.exists():
        return None
    current = read_json(pointer)
    identifier = current["snapshot_id"]
    require(SHA256.fullmatch(identifier), "최신 포인터 스냅샷 형식 오류")
    previous_manifest = store / "snapshots" / identifier / "manifest.json"
    require(file_record(previous_manifest)["sha256"] == current["manifest_sha256"], "이전 정상 매니페스트 해시 불일치")
    return current


def copy_asset(source, target):
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())


def atomic_pointer(store, value):
    # Same-directory replace leaves readers on exactly one complete snapshot.
    with tempfile.NamedTemporaryFile(dir=store, prefix=".latest-", delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            tmp.write(encoded(value))
            tmp.flush()
            os.fsync(tmp.fileno())
        except BaseException:
            tmp.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, store / "latest.json")
    finally:
        temporary.unlink(missing_ok=True)


def publish(folder, store, expected_current, expected_base=None, expected_batch=None, expected_manifest=None,
            transfer=copy_asset, checkpoint=lambda phase, path: None):
    """The validation transport publishes only in this filesystem store."""
    source = verify(folder, expected_base, expected_batch, expected_manifest)
    identifier = source["snapshot_id"]
    store.mkdir(exist_ok=True)
    snapshots = store / "snapshots"
    snapshots.mkdir(exist_ok=True)
    target = snapshots / identifier
    with closing(sqlite3.connect(store / ".lock.sqlite3", timeout=30)) as lock:
        lock.execute("BEGIN IMMEDIATE")
        previous = latest(store)
        current_id = previous["snapshot_id"] if previous else "empty"
        if current_id == identifier:
            require(verify(target)["manifest_sha256"] == source["manifest_sha256"], "이미 발행된 스냅샷 해시 오류")
            return previous | {"result": "ALREADY_CURRENT"}
        require(current_id == expected_current, "최신 포인터가 다른 실행에서 바뀌었습니다.")
        if not target.exists():
            with tempfile.TemporaryDirectory(dir=snapshots, prefix=".staging-") as temp:
                pending = Path(temp)
                for asset in sorted(folder.iterdir()):
                    transfer(asset, pending / asset.name)
                checkpoint("after-transfer", pending)
                require(verify(pending) == source, "수신 ZIP과 보낸 ZIP이 다릅니다.")
                checkpoint("after-validation", pending)
                pending.rename(target)
        else:
            require(verify(target) == source, "미참조 스냅샷의 검증 결과가 다릅니다.")
        pointer = {"snapshot_id": identifier, "manifest_sha256": source["manifest_sha256"],
                   "base_commit": source["base_commit"], "batch_sha256": source["batch_sha256"],
                   "previous_snapshot_id": previous["snapshot_id"] if previous else None}
        checkpoint("before-pointer", target)
        atomic_pointer(store, pointer)
        return pointer | {"result": "PUBLISHED_FOR_VALIDATION"}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    commands = p.add_subparsers(dest="command", required=True)
    make = commands.add_parser("build")
    for arg in ("batch", "evidence-root", "output", "baseline"):
        make.add_argument("--" + arg, type=Path, required=True)
    make.add_argument("--base-commit", required=True)
    make.add_argument("--shard-mib", type=int, default=128)
    check = commands.add_parser("verify")
    promotion = commands.add_parser("publish")
    for cmd in (check, promotion):
        cmd.add_argument("--package", type=Path, required=True)
        cmd.add_argument("--expected-base")
        cmd.add_argument("--expected-batch")
        cmd.add_argument("--expected-manifest")
    promotion.add_argument("--store", type=Path, required=True)
    promotion.add_argument("--expected-current", required=True)
    a = p.parse_args()
    try:
        if a.command == "build":
            require(a.shard_mib > 0, "ZIP 분할 크기가 유효하지 않습니다.")
            report = build(a.batch.resolve(), a.evidence_root.resolve(), a.output.resolve(), a.base_commit,
                           a.baseline.resolve(), a.shard_mib * 1024 * 1024)
        elif a.command == "verify":
            report = verify(a.package, a.expected_base, a.expected_batch, a.expected_manifest)
        else:
            report = publish(a.package, a.store, a.expected_current, a.expected_base, a.expected_batch,
                             a.expected_manifest)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        p.exit(1, f"검증용 스냅샷 작업 실패: {exc}\n")
    if "notebooklm" in report:
        report["notebooklm"] = {k: v for k, v in report["notebooklm"].items() if k != "files"} | {
            "files": {n: {**{k: v for k, v in row.items() if k != "laws"}, "law_count": len(row["laws"])}
                      for n, row in report["notebooklm"]["files"].items()}}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
