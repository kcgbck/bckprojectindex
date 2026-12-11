"""Verify the immutable Release allowlist and recover originals for offline use."""
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

from collect_law_attachments import FILE_LIMIT, detect_format, official_sequence
from law_release_package import digest, file_record, inspect_zip, release_link, require


def release_members(registry, archive, checksum):
    pinned = registry["assets"]
    names = [Path(urlsplit(pinned[key]).path).name for key in ("zip_url", "sha256_url")]
    require([archive.name, checksum.name] == names, "Release asset name mismatch")
    require(checksum.stat().st_size <= 1024 and archive.stat().st_size <= 64 * 1024 * 1024,
            "Release asset exceeds verification limit")
    expected = checksum.read_text(encoding="ascii").strip().split()
    require(expected == [pinned["zip_sha256"], archive.name] and file_record(archive)["sha256"] == expected[0],
            "Release ZIP or checksum mismatch")
    by_name = {}
    for seq, item in registry["files"].items():
        require(official_sequence(item["official_url"]) == seq and 0 < item["bytes"] <= FILE_LIMIT,
                "Invalid Release approval record")
        require(item["zip_member"] not in by_name, "Multiple approval records for one ZIP member")
        by_name[item["zip_member"]] = {"bytes": item["bytes"], "sha256": item["sha256"]}
    # The approved archive SHA covers these fixed documentation files as well.
    documentation = {}
    with ZipFile(archive) as zipped:
        for name in {"README.md", "sources.json", "SHA256SUMS.txt"}.intersection(zipped.namelist()):
            member = zipped.getinfo(name)
            require(member.file_size < 1024 * 1024, "Release documentation exceeds size limit")
            body = zipped.read(member)
            documentation[name] = {"bytes": len(body), "sha256": digest(body)}
    inspect_zip(archive, by_name | documentation)
    return by_name


def retained_links(registry, attachments, directory):
    assets = registry["assets"]
    archive, checksum = (directory / Path(urlsplit(assets[key]).path).name for key in ("zip_url", "sha256_url"))
    release_members(registry, archive, checksum)
    result = {}
    with ZipFile(archive) as zip_file:
        for seq, row in attachments.items():
            if row.get("delivery") != "APPROVED_RELEASE":
                continue
            approved = release_link(registry, seq, row)
            require(approved is not None and approved == row["release"], "Published attachment has no scoped approval")
            body = zip_file.read(approved["member"])
            fmt = detect_format(body)
            require(fmt is not None and digest(body) == approved["member_sha256"], "Unverified Release member")
            result[seq] = approved | {"format": fmt, "offline": True, "archive_status": "VERIFIED_RELEASE"}
    return result


def recover_member(registry, archive, checksum, sha256, destination):
    members = release_members(registry, archive, checksum)
    match = next((name for name, info in members.items() if info["sha256"] == sha256), None)
    require(match is not None, "Original has no approved archive entry")
    with ZipFile(archive) as zip_file:
        raw = zip_file.read(match)
    require(digest(raw) == sha256, "Recovered original hash mismatch")
    with destination.open("xb") as file:
        file.write(raw)
