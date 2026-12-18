"""Publish a verified V2 snapshot to the persistent Git data branch."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

from law_publication_state import CANDIDATE_STATUS, CURRENT_STATUS, check_status
from law_release_package import COMMIT, SHA256, digest, encoded, file_record, require, safe_member, verify


PUBLIC_REF = "refs/heads/codex/law-v2-published"
VALIDATION_REF = "refs/heads/codex/law-v22-validation-data"
T25_DATA_REF = "refs/heads/codex/law-v22-t25-data"
LIVE_RETRY_DATA_REF = "refs/heads/codex/law-v22-live-retry-r2-data"
SCHEDULER_LIVE_DATA_REF = re.compile(r"refs/heads/codex/law-scheduler-live-[1-9][0-9]*-data")
SCHEMA = 1
TEXT_FORMATS = {".json", ".txt", ".html", ".css"}
ROOT_ASSETS = {".gitattributes", "laws_data.json", "attachments.json", "catalog.json", "index.html", "summary.json",
               "styles.css", "versions.json", "version-manifest.json", "change-events.json"}
GIT_ATTRIBUTES = b"* -text\n"
ASSET_PATH = re.compile(r"(?:laws_txt|laws_consolidated)/[^/]+\.txt|"
                        r"laws_history/(?:law|admrul|ordin)/[0-9]+/[0-9]+(?:/[a-f0-9]{64})?\.json|"
                        r"laws_upcoming/law/[0-9]+/[0-9]+(?:-[0-9]{8})?\.json|"
                        r"tables/[0-9a-f]+/(?:table\.(?:html|json)|cards\.html)")


def unpack_text(package, archive_name, output, prefix="", exclude=()):
    with ZipFile(package / archive_name) as archive:
        for name in archive.namelist():
            if name in exclude:
                continue
            target = output / safe_member(prefix + name)
            require(target.suffix in TEXT_FORMATS, f"공개 스냅샷에 허용되지 않은 형식: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as source, target.open("xb") as dest:
                shutil.copyfileobj(source, dest)


def attachment_links(package):
    with ZipFile(package / "laws-evidence.zip") as evidence:
        attachments = json.loads(evidence.read("attachments.json"))
    public = {}
    for sequence, original in attachments.items():
        item = {key: original[key] for key in ("url", "kind", "owners")}
        if "release" in original:  # verify() checks the existing per-file release allowlist.
            item.update(delivery="APPROVED_RELEASE", release=original["release"])
        elif "alternative_pdf" in original:
            item.update(delivery="OFFICIAL_PDF_ALTERNATIVE", alternative_pdf=original["alternative_pdf"])
        else:
            item["delivery"] = "OFFICIAL_LINK"
        public[sequence] = item
    return public


def prepare(package, output, expected_base, expected_batch, expected_manifest):
    source = verify(package, expected_base, expected_batch, expected_manifest)
    output.mkdir()
    unpack_text(package, "laws-current.zip", output)
    unpack_text(package, "laws-notebooklm.zip", output, prefix="laws_consolidated/")
    unpack_text(package, "laws-html.zip", output)
    unpack_text(package, "laws-upcoming.zip", output)
    unpack_text(package, "laws-evidence.zip", output, exclude={"attachment-survey.json", "attachments.json"})
    (output / ".gitattributes").write_bytes(GIT_ATTRIBUTES)
    (output / "attachments.json").write_bytes(encoded({
        "source_snapshot_id": source["snapshot_id"], "attachments": attachment_links(package),
    }))
    files = {file.relative_to(output).as_posix(): file_record(file)
             for file in sorted(output.rglob("*")) if file.is_file()}
    manifest = {"schema_version": SCHEMA, "snapshot_id": source["snapshot_id"],
                "source_manifest_sha256": source["manifest_sha256"], "base_commit": source["base_commit"],
                "batch_sha256": source["batch_sha256"], "coverage": source["coverage"], "files": files}
    (output / "manifest.json").write_bytes(encoded(manifest))
    return manifest


def verify_public(payload, expected_base, expected_batch, expected_manifest, published=False):
    manifest_path = payload / "manifest.json"
    require(not manifest_path.is_symlink(), "공개 매니페스트가 링크입니다.")
    raw = manifest_path.read_bytes()
    require(digest(raw) == expected_manifest, "공개 매니페스트 해시 불일치")
    manifest = json.loads(raw)
    require(manifest["schema_version"] == SCHEMA and SHA256.fullmatch(manifest["snapshot_id"])
            and SHA256.fullmatch(manifest["source_manifest_sha256"])
            and manifest["base_commit"] == expected_base and manifest["batch_sha256"] == expected_batch,
            "공개 스냅샷의 식별 정보 불일치")
    files = manifest["files"]
    entries = list(payload.rglob("*"))
    require(not any(entry.is_symlink() for entry in entries), "공개 스냅샷에 링크가 있습니다.")
    envelope = {"manifest.json", "latest.json"} if published else {"manifest.json"}
    if published and (payload / CURRENT_STATUS).is_file():
        check_status(json.loads((payload / CURRENT_STATUS).read_bytes()), manifest)
        envelope.add(CURRENT_STATUS)
    require({entry.relative_to(payload).as_posix() for entry in entries if entry.is_file()}
            == set(files) | envelope and ROOT_ASSETS <= files.keys(),
            "공개 스냅샷 파일 누락 또는 추가")
    if published:
        pointer = json.loads((payload / "latest.json").read_bytes())
        require(pointer["schema_version"] == SCHEMA and pointer["snapshot_id"] == manifest["snapshot_id"]
                and pointer["manifest_sha256"] == expected_manifest, "이전 공개 스냅샷 포인터 불일치")
    rows = json.loads((payload / "laws_data.json").read_bytes())["data"]
    require(len(rows) > 0 and len(rows) == len({str(row["id"]) for row in rows}) == manifest["coverage"]["laws"]
            and files["laws_data.json"]["sha256"] == expected_batch, "공개 본문 배치 불일치")
    require((payload / ".gitattributes").read_bytes() == GIT_ATTRIBUTES, "공개 파일 줄바꿈 속성 불일치")
    for name, record in files.items():
        require(safe_member(name) in ROOT_ASSETS | {"revision-impact.json", "events.json", CANDIDATE_STATUS, "material-status.json", "retained-originals.json"} or ASSET_PATH.fullmatch(name), f"공개 허용 경로가 아닙니다: {name}")
        require(file_record(payload / name) == record, f"공개 파일 해시 불일치: {name}")
    if "semantic_sha256" in manifest:
        state = check_status(json.loads((payload / CANDIDATE_STATUS).read_bytes()), manifest)
        require(state["checked_at"] == manifest["captured_at"] and state["checked_batch_sha256"] == expected_batch,
                "Observation and candidate batch do not match")
    return manifest


def git(repo, *args, input_data=None, index=None):
    env = dict(os.environ)
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(["git", "-C", str(repo), *args], input=input_data, env=env,
                          check=True, stdout=subprocess.PIPE).stdout


def remote_commit(repo, target=PUBLIC_REF):
    line = git(repo, "ls-remote", "--refs", "origin", target).decode("ascii").strip()
    if not line:
        return None
    commit, ref = line.split("\t")
    require(COMMIT.fullmatch(commit) and ref == target, "원격 발행 브랜치 응답 오류")
    return commit


def previous_pointer(repo, commit, target=PUBLIC_REF):
    git(repo, "fetch", "--no-tags", "--no-write-fetch-head", "origin", target)
    pointer = json.loads(git(repo, "show", f"{commit}:latest.json"))
    manifest_bytes = git(repo, "show", f"{commit}:manifest.json")
    manifest = json.loads(manifest_bytes)
    require(pointer["schema_version"] == manifest["schema_version"] == SCHEMA
            and pointer["snapshot_id"] == manifest["snapshot_id"]
            and SHA256.fullmatch(pointer["snapshot_id"])
            and digest(manifest_bytes) == pointer["manifest_sha256"], "이전 발행 포인터 검증 실패")
    return pointer


def snapshot_tree(repo, files, scratch):
    # Hash the exact bytes without Git line-ending conversions or checkout filters.
    names = "".join(path.as_posix() + "\n" for path in files.values()).encode("utf-8")
    hashes = git(repo, "hash-object", "--no-filters", "-w", "--stdin-paths", input_data=names).decode("ascii").splitlines()
    require(len(hashes) == len(files) and all(COMMIT.fullmatch(oid) for oid in hashes), "Git 파일 해시 생성 실패")
    index = scratch / "publication-index"
    rows = "".join(f"100644 {oid}\t{name}\0" for oid, name in zip(hashes, files)).encode("utf-8")
    git(repo, "update-index", "-z", "--index-info", input_data=rows, index=index)
    return git(repo, "write-tree", index=index).decode("ascii").strip()


def status_tree(repo, parent, status, scratch):
    index = scratch / "publication-status-index"
    git(repo, "read-tree", parent, index=index)
    blob = git(repo, "hash-object", "--no-filters", "-w", str(status)).decode("ascii").strip()
    git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{CURRENT_STATUS}", index=index)
    return git(repo, "write-tree", index=index).decode("ascii").strip()


def publish(repo, payload, manifest, expected_current, scratch, target=PUBLIC_REF):
    require(target in {PUBLIC_REF, VALIDATION_REF, T25_DATA_REF, LIVE_RETRY_DATA_REF}
            or SCHEDULER_LIVE_DATA_REF.fullmatch(target), "허용되지 않은 발행 브랜치")
    require(expected_current == "empty" or COMMIT.fullmatch(expected_current), "이전 발행 커밋 형식 오류")
    identifier = manifest["snapshot_id"]
    manifest_sha = file_record(payload / "manifest.json")["sha256"]
    observe_remote = lambda: remote_commit(repo) if target == PUBLIC_REF else remote_commit(repo, target)
    parent = observe_remote()
    previous = previous_pointer(repo, parent, target) if parent else None
    if previous and previous["snapshot_id"] == identifier:
        require(previous["manifest_sha256"] == manifest_sha, "동일 스냅샷의 공개 파일이 달라졌습니다.")
        return previous | {"commit": parent, "result": "ALREADY_CURRENT"}
    require((parent or "empty") == expected_current, "다른 실행이 최신 발행 커밋을 변경했습니다.")
    prior_manifest = (json.loads(git(repo, "show", f"{parent}:manifest.json"))
                      if previous and "semantic_sha256" in manifest else {})
    unchanged = ("semantic_sha256" in prior_manifest
                 and prior_manifest["semantic_sha256"] == manifest["semantic_sha256"])
    if unchanged:
        pointer = previous
        tree = status_tree(repo, parent, payload / CANDIDATE_STATUS, scratch)
        summary = f"Record law observation {manifest['captured_at']}"
    else:
        pointer = {"schema_version": SCHEMA, "snapshot_id": identifier, "manifest_sha256": manifest_sha,
                   "previous_snapshot_id": previous["snapshot_id"] if previous else None, "previous_commit": parent}
        pointer_path = scratch / "latest.json"
        pointer_path.write_bytes(encoded(pointer))
        files = {name: payload / name for name in sorted([*manifest["files"], "manifest.json"])}
        tree = snapshot_tree(repo, files | {"latest.json": pointer_path}, scratch)
        summary = f"Publish law snapshot {identifier}"
    ancestry = ["-p", parent] if parent else []
    commit = git(repo, "-c", "user.name=law-v2[bot]", "-c", "user.email=law-v2@users.noreply.github.com",
                 "commit-tree", tree, *ancestry, "-m", summary).decode("ascii").strip()
    require(observe_remote() == parent, "발행 준비 중 최신 커밋이 바뀌었습니다.")
    # A regular fast-forward push commits the data and latest.json together.
    git(repo, "push", "--no-follow-tags", "origin", f"{commit}:{target}")
    require(observe_remote() == commit, "발행 커밋의 원격 확인에 실패했습니다.")
    return pointer | {"commit": commit, "result": "VERIFIED_UNCHANGED" if unchanged else "PUBLISHED"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    project = commands.add_parser("prepare", help="Build a public payload from the full verified package")
    project.add_argument("--output", type=Path, required=True)
    check = commands.add_parser("verify", help="Verify a prepared public payload without publishing")
    ship = commands.add_parser("publish", help="Verify and publish the public payload to Git")
    ship.add_argument("--validation", action="store_true", help="Publish to the isolated V2.2 validation ref")
    ship.add_argument("--repository", type=Path, default=Path.cwd())
    ship.add_argument("--expected-current", required=True, help="Current publication Git commit, or empty")
    for command in (project, check, ship):
        command.add_argument("--package", type=Path, required=True)
        command.add_argument("--expected-base", required=True)
        command.add_argument("--expected-batch", required=True)
        command.add_argument("--expected-manifest", required=True, help="SHA-256 of the input manifest")
    args = parser.parse_args()
    require(COMMIT.fullmatch(args.expected_base) and SHA256.fullmatch(args.expected_batch)
            and SHA256.fullmatch(args.expected_manifest), "입력 기준 커밋 또는 SHA-256 형식 오류")
    payload = args.package.resolve()
    expected = (args.expected_base, args.expected_batch, args.expected_manifest)
    if args.command == "prepare":
        manifest = prepare(payload, args.output, *expected)
        manifest_sha = file_record(args.output / "manifest.json")["sha256"]
        verify_public(args.output, args.expected_base, args.expected_batch, manifest_sha)
        print(encoded({"snapshot_id": manifest["snapshot_id"], "manifest_sha256": manifest_sha,
                       "files": len(manifest["files"])}).decode("utf-8"), end="")
        return
    if args.command == "verify":
        manifest = verify_public(payload, *expected)
        print(encoded({"snapshot_id": manifest["snapshot_id"], "manifest_sha256": args.expected_manifest,
                       "files": len(manifest["files"])}).decode("utf-8"), end="")
        return
    with tempfile.TemporaryDirectory(prefix="law-publication-") as temporary:
        scratch = Path(temporary).resolve()
        staged = scratch / "public"
        shutil.copytree(payload, staged, symlinks=True)
        manifest = verify_public(staged, *expected)
        result = publish(args.repository.resolve(), staged, manifest, args.expected_current, scratch,
                         target=VALIDATION_REF if args.validation else PUBLIC_REF)
        print(encoded(result).decode("utf-8"), end="")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
