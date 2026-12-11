"""Hash an Actions-only live source and NotebookLM package without publishing it."""
import argparse
import json
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZipFile

from law_release_package import (
    Archive, COMMIT, build_notebook, bundle_members, encoded, file_record, inspect_zip, read_json, require,
)
from law_version_events import compare_snapshots, read_registry, read_snapshot

ROOT = Path(__file__).resolve().parent


def verify_sources(batch, package, ref):
    start = perf_counter()
    require(COMMIT.fullmatch(ref), "검증 커밋 SHA 형식 오류")
    batch_file = batch / "laws_data.json"
    batch_json = read_json(batch_file)
    meta = batch_json["metadata"]
    registry = read_registry(ROOT / "config/law_registry.json")
    count = len(registry)
    require((meta["attemptedCount"], meta["fetchedCount"], meta["retainedPreviousCount"], meta["failCount"])
            == (count, count, 0, 0), f"등록 법령 신규 수집 {count}건 조건 미충족")
    before = read_snapshot(ROOT / "laws_data.json", registry, exact=False)
    after = read_snapshot(batch_file, registry)
    events = compare_snapshots(before, after)
    with TemporaryDirectory(dir=package.parent) as temp:
        notebook = build_notebook(batch, Path(temp))
    package.mkdir()
    with Archive(package, "laws-current.zip") as current:
        current.add_file("laws_data.json", batch_file)
        for txt in sorted((batch / "laws_txt").glob("*.txt")):
            current.add_file("laws_txt/" + txt.name, txt)
    with Archive(package, "laws-notebooklm.zip") as books:
        for name, content in sorted(notebook.items()):
            books.add(name, content)

    archives = {a.path.name: a.record() for a in (current, books)}
    with ZipFile(current.path) as source, ZipFile(books.path) as bundled:
        zipped_batch = source.read("laws_data.json")
        require(zipped_batch == batch_file.read_bytes(), "ZIP 내부 live JSON의 내용 불일치")
        expected = {"laws_data.json"} | {"laws_txt/" + r["title"] + ".txt" for r in batch_json["data"]}
        require(set(source.namelist()) == expected, "ZIP 내부 개별 법령 목록 불일치")
        for item in batch_json["data"]:
            require(json.loads(source.read("laws_txt/" + item["title"] + ".txt")) == item["raw_data"],
                    "ZIP 내부 개별 법령 내용 불일치")
        covered = bundle_members(source, {name: bundled.read(name) for name in bundled.namelist()},
                                 {row["title"] for row in batch_json["data"]})
    for archive, info in archives.items():
        inspect_zip(package / archive, info["members"])

    manifest = {
        "scope": "RUNNER_LIVE_SOURCE_AND_NOTEBOOKLM",
        "validation_commit": ref,
        "as_of_kst": after["as_of"].isoformat(),
        "captured_at": after["captured_at"],
        "source_sha256": after["file_sha256"],
        "source_count": len(after["docs"]),
        "fetched_count": meta["fetchedCount"],
        "retained_previous": meta["retainedPreviousCount"],
        "scope_includes_attachments": False,
        "packages": archives,
        "notebooklm": {
            name: {**{k: v for k, v in item.items() if k != "laws"}, "law_count": len(item["laws"])}
            for name, item in covered.items()
        },
        "changes_from_verified_worktree": dict(Counter(e["change_type"] for e in events)),
        "changed_law_count": len({e["legacy_id"] for e in events}),
    }
    (package / "manifest.json").write_bytes(encoded(manifest))
    sums = {name: row["sha256"] for name, row in archives.items()}
    sums["manifest.json"] = file_record(package / "manifest.json")["sha256"]
    (package / "SHA256SUMS.txt").write_bytes(
        "".join(f"{checksum}  {name}\n" for name, checksum in sorted(sums.items())).encode("ascii")
    )
    return {**{k: v for k, v in manifest.items() if k not in {"packages", "notebooklm"}},
            "hashes": sums, "package_bytes": {name: row["bytes"] for name, row in archives.items()},
            "zip_entries_checked": sum(len(a["members"]) for a in archives.values()),
            "notebooklm_count": len(covered),
            "notebooklm_source_count": len({entry["title"] for group in covered.values() for entry in group["laws"]}),
            "notebooklm_max_bytes": max(n["bytes"] for n in covered.values()),
            "archive_build_verify_seconds": round(perf_counter() - start, 3)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--batch", type=Path, required=True)
    p.add_argument("--package", type=Path, required=True)
    p.add_argument("--ref", required=True)
    p.add_argument("--report", type=Path, required=True)
    args = p.parse_args()
    result = verify_sources(args.batch.resolve(), args.package.resolve(), args.ref)
    with args.report.open("xb") as report:
        report.write(encoded(result))


if __name__ == "__main__":
    main()
