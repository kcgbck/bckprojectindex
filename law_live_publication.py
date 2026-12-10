"""Prepare a public snapshot from a newly collected law batch and a pinned published baseline."""
import argparse
from collections import Counter
from datetime import datetime
from html import unescape
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from law_live_validation import verify_sources
from law_publication import SCHEMA, unpack_text, verify_public
from law_release_package import COMMIT, SHA256, digest, encoded, file_record, manifest_identity, read_json, require
from law_version_events import NORMALIZATION_VERSION, SCHEMA_VERSION, comparison, manifest, norm, read_registry, read_snapshot


ROOT = Path(__file__).resolve().parent
REFERENCE = re.compile(r'flDownload\.do\?flSeq=([0-9]+)|<img\b[^>]*?\bid=["\']([0-9]+)["\']', re.I)
VERSION_FIELDS = ("source_key", "version", "effective_date")
TABLE_FILES = {"catalog.json", "index.html", "styles.css", "summary.json"}


def attachment_references(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from attachment_references(item)
    elif isinstance(value, list):
        for item in value:
            yield from attachment_references(item)
    elif isinstance(value, str):
        for url, image in REFERENCE.findall(unescape(value)):
            yield url or image


def carry_forward(batch, previous, before, after):
    """Reuse ancillary evidence only for the same annex definitions and legal versions."""
    old = {row["id"]: row for row in read_json(previous / "laws_data.json")["data"]}
    fresh = {row["id"]: row for row in read_json(batch / "laws_data.json")["data"]}
    index = read_json(previous / "attachments.json")["attachments"]
    referenced = set()
    for key, row in fresh.items():
        prior, current = before["docs"][str(key)], after["docs"][str(key)]
        old_refs = Counter(attachment_references(old[key]["raw_data"]))
        new_refs = Counter(attachment_references(row["raw_data"]))
        require(new_refs == old_refs and norm(current["appendices"]) == norm(prior["appendices"]),
                f"별표 또는 첨부 참조를 다시 검증해야 합니다: {key}")
        if new_refs or current["appendices"]:
            require(all(current["version"][field] == prior["version"][field] for field in VERSION_FIELDS),
                    f"별표 또는 첨부의 원천 버전을 다시 검증해야 합니다: {key}")
        referenced.update(new_refs)
    require(referenced == index.keys(), "이전 첨부 목록과 실수집 참조 목록이 일치하지 않습니다.")
    return dict(Counter(item["delivery"] for item in index.values()))


def replace_json(output, name, value):
    with (output / name).open("xb") as file:
        file.write(encoded(value))


def prepare_live(batch, previous, output, ref, prior_commit, base, prior_manifest_sha):
    require(COMMIT.fullmatch(ref) and COMMIT.fullmatch(prior_commit) and COMMIT.fullmatch(base)
            and SHA256.fullmatch(prior_manifest_sha), "실수집 발행 기준 SHA 형식 오류")
    previous_manifest = verify_public(previous, base, file_record(previous / "laws_data.json")["sha256"],
                                      prior_manifest_sha, published=True)
    registry = read_registry(ROOT / "config/law_registry.json")
    before = read_snapshot(previous / "laws_data.json", registry)
    after = read_snapshot(batch / "laws_data.json", registry)
    require(datetime.fromisoformat(after["captured_at"]) > datetime.fromisoformat(before["captured_at"]),
            "실수집 배치는 이전 발행보다 새로 수집한 자료여야 합니다.")
    deliveries = carry_forward(batch, previous, before, after)
    changes = comparison(before, after, "LIVE_PUBLICATION")
    require(not read_json(previous / "versions.json")["versions"], "예정 법령의 공식 근거를 다시 공급해야 합니다.")
    versions = manifest(after, registry, previous / "laws_history")
    upcoming = [item for row in versions["sources"] for item in row["versions"] if item["status"] == "UPCOMING"]

    with TemporaryDirectory(dir=output.parent) as directory:
        package = Path(directory) / "source"
        verified = verify_sources(batch, package, ref)
        output.mkdir()
        unpack_text(package, "laws-current.zip", output)
        unpack_text(package, "laws-notebooklm.zip", output, prefix="laws_consolidated/")
    for name in previous_manifest["files"]:
        if name in TABLE_FILES | {".gitattributes", "attachments.json"} or name.startswith(("tables/", "laws_history/")):
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous / name, target)
    replace_json(output, "versions.json", {"coverage": "FIXED_MANIFEST_ONLY", "versions": upcoming})
    replace_json(output, "version-manifest.json", versions)
    replace_json(output, "change-events.json", {"schema_version": SCHEMA_VERSION,
                 "normalization_version": NORMALIZATION_VERSION, "comparisons": [changes]})
    origin = previous_manifest.get("ancillary_provenance", {
        "commit": prior_commit, "snapshot_id": previous_manifest["snapshot_id"],
        "batch_sha256": previous_manifest["batch_sha256"],
    })
    public = {"schema_version": SCHEMA, "source_manifest_sha256": verified["hashes"]["manifest.json"],
              "base_commit": base, "batch_sha256": verified["source_sha256"], "collection_commit": ref,
              "captured_at": verified["captured_at"], "previous_publication_commit": prior_commit,
              "ancillary_provenance": origin, "coverage": previous_manifest["coverage"] | {"upcoming": len(upcoming)},
              "files": {file.relative_to(output).as_posix(): file_record(file)
                        for file in sorted(output.rglob("*")) if file.is_file()}}
    public["snapshot_id"] = manifest_identity(public)
    replace_json(output, "manifest.json", public)
    public_sha = file_record(output / "manifest.json")["sha256"]
    verify_public(output, base, verified["source_sha256"], public_sha)
    return {"snapshot_id": public["snapshot_id"], "base_commit": base, "batch_sha256": public["batch_sha256"],
            "manifest_sha256": public_sha, "previous_publication_commit": prior_commit,
            "ancillary_provenance": origin, "files": len(public["files"]), "attachment_routes": deliveries,
            "law_changes": changes["totals"], "live": verified}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("batch", "previous", "output", "report"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("ref", "previous-commit", "base", "previous-manifest"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    report = prepare_live(args.batch, args.previous, args.output, args.ref, args.previous_commit,
                          args.base, args.previous_manifest)
    with args.report.open("xb") as output:
        output.write(encoded(report))


if __name__ == "__main__":
    main()
