"""Prepare a public snapshot from a newly collected law batch and a pinned published baseline."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from law_future import prepare_future
from law_attachment_priority import check_owners
from law_check_status import build_checks, latest_state
from law_live_validation import verify_sources
from law_material_status import classify
from law_publication import SCHEMA, unpack_text, verify_public
from law_publication_state import CANDIDATE_STATUS, CURRENT_STATUS, capture_status, previous_observations
from law_release_package import COMMIT, SHA256, digest, encoded, file_record, manifest_identity, read_json, require
from law_retained_originals import retained_links
from law_revision_impact import revision_impact
from law_revision_refresh import (LINK, extractor_sha256, observe_due, previous_checks,
                                  refresh, stale_validator_items)
from law_version_events import (NORMALIZATION_VERSION, SCHEMA_VERSION, comparison, integrated_events,
                                manifest, material_events, read_registry, read_snapshot, same_version_events)


ROOT = Path(__file__).resolve().parent
TABLE_FILES = {"catalog.json", "index.html", "styles.css", "summary.json"}


def replace_json(output, name, value):
    with (output / name).open("xb") as file:
        file.write(encoded(value))


def prepare_live(batch, previous, output, ref, prior_commit, base, prior_manifest_sha,
                 impact_report=None, observations=None, hwp_tools=None, fetch=None, observation_limit=96,
                 future_input=None, release_directory=None, daily=None, source_package=None):
    require(COMMIT.fullmatch(ref) and COMMIT.fullmatch(prior_commit) and COMMIT.fullmatch(base)
            and SHA256.fullmatch(prior_manifest_sha), "실수집 발행 기준 SHA 형식 오류")
    previous_manifest = verify_public(previous, base, file_record(previous / "laws_data.json")["sha256"],
                                      prior_manifest_sha, published=True)
    registry = read_registry(ROOT / "config/law_registry.json")
    before = read_snapshot(previous / "laws_data.json", registry, exact=False)
    after = read_snapshot(batch / "laws_data.json", registry)
    require(datetime.fromisoformat(after["captured_at"]) > datetime.fromisoformat(before["captured_at"]),
            "실수집 배치는 이전 발행보다 새로 수집한 자료여야 합니다.")
    prior_rows = {str(row["id"]): row for row in read_json(previous / "laws_data.json")["data"]}
    rows = {str(row["id"]): row for row in read_json(batch / "laws_data.json")["data"]}
    impact, ids = revision_impact(prior_rows, rows, before, after, observations)
    index = read_json(previous / "attachments.json")["attachments"]
    index = previous_observations(previous, previous_manifest, index)
    check_owners(index, prior_rows.values())
    if (previous / CURRENT_STATUS).is_file():
        last_check = read_json(previous / CURRENT_STATUS)["checked_at"]
        require(datetime.fromisoformat(after["captured_at"]) > datetime.fromisoformat(last_check),
                "이전 상태 확인보다 최신인 배치가 필요합니다.")
    retry = {seq for seq, row in index.items()
             if row.get("verification", {}).get("status") not in (None, "COLLECTED", "PDF_ALTERNATIVE")}
    changes = comparison(before, after, "LIVE_PUBLICATION")
    prior_catalog = read_json(previous / "catalog.json")["items"]
    extractor = extractor_sha256()
    stale = stale_validator_items(prior_catalog, extractor)
    with TemporaryDirectory(dir=output.parent) as directory:
        package = source_package if source_package is not None else Path(directory) / "source"
        verified = verify_sources(batch, package, ref)
        periodic = {}
        received = deferred = 0
        metrics = {}
        extra = {"metrics": metrics}
        if fetch:
            extra["fetch"] = fetch
        if daily is not None:
            from law_attachment_daily import collect_current
            require(fetch is None and observations is None and observation_limit == 96, "Conflicting C03 options")
            extra = {"fetch": daily.fetch, "daily": daily}
            periodic, received, deferred = collect_current(daily, Path(directory) / "attachments.sqlite3",
                index, prior_catalog, rows, before, after, impact, stale)
        elif observations is None and observation_limit:
            mandatory = set(impact["revalidate_attachment_ids"]) | retry
            periodic, received, deferred = observe_due(Path(directory) / "attachments.sqlite3", index, ids,
                                                         mandatory, after["captured_at"],
                                                         limit=observation_limit, validate=True, **extra)
        if periodic:
            checked = previous_checks(index, prior_catalog)
            impact, _ = revision_impact(prior_rows, rows, before, after, {
                "before": {LINK + seq: checked[seq] for seq in periodic.keys() & checked.keys()},
                "after": {LINK + seq: record for seq, record in periodic.items()},
            })
            impact["byte_check"].update(scope="C03" if daily else "PERIODIC_OBSERVATIONS", actual_attempts=sum(
                record["status"] != "BUDGET_DEFERRED" and (not daily or seq not in daily.restored)
                for seq, record in periodic.items()))
        if impact_report is not None:
            replace_json(impact_report.parent, impact_report.name, impact)
        refresh_needed = impact["requires_revalidation"] or retry or periodic or stale
        if not refresh_needed:
            require(ids == index.keys(), "이전 첨부 목록과 현재 원문 참조 목록 불일치")
        output.mkdir()
        unpack_text(package, "laws-current.zip", output)
        unpack_text(package, "laws-notebooklm.zip", output, prefix="laws_consolidated/")
        if refresh_needed:
            coverage, deliveries, revalidation = refresh(previous, output, rows, before, after, impact,
                                                         hwp_tools, Path(directory), periodic=periodic,
                                                         periodic_bytes=received, periodic_deferred=deferred, prior_index=index,
                                                         stale=stale, extractor=extractor, **extra)
            current_index = read_json(output / "attachments.json")["attachments"]
            require(set(current_index) == ids, "갱신 후 공식 첨부 참조 누락")
            check_owners(current_index, rows.values())
        else:
            coverage = previous_manifest["coverage"]
            check_owners(index, rows.values())
            deliveries = dict(Counter(row["delivery"] for row in index.values()))
            revalidation = {"checked": 0, "annexes_revalidated": 0, "results": {}, "same_url_changes": []}
    for name in previous_manifest["files"]:
        if name == ".gitattributes" or name.startswith("laws_history/") or (
            not refresh_needed and (name in TABLE_FILES or name.startswith("tables/"))
        ):
            target = output / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(previous / name, target)
    if not refresh_needed:
        old_links = read_json(previous / "attachments.json")
        replace_json(output, "attachments.json", old_links | {"attachments": index})
    for key in before["docs"].keys() & after["docs"].keys():
        old, new = before["docs"][key]["version"], after["docs"][key]["version"]
        modified = (old["source_key"], old["version"]) != (new["source_key"], new["version"])
        corrected = not modified and old["normalized_source_sha256"] != new["normalized_source_sha256"]
        if modified or corrected:
            domain, source_id = old["source_key"].split(":")
            folder = output / "laws_history" / domain / source_id
            name = f"{old['version']}.json"
            if corrected:
                folder /= old["version"]
                name = old["normalized_source_sha256"] + ".json"
            path = folder / name
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                replace_json(path.parent, path.name, prior_rows[key]["raw_data"])
    observed, future_state = prepare_future(previous, output, future_input, registry, after["docs"], after["as_of"])
    versions = manifest(after, registry, output / "laws_history", future_records=observed)
    upcoming = [item for row in versions["sources"] for item in row["versions"] if item["status"] == "UPCOMING"]
    replace_json(output, "versions.json", future_state | {"versions": upcoming})
    attachments = read_json(output / "attachments.json")["attachments"]
    retained = (retained_links(read_json(ROOT / "config/law_attachment_releases.json"), attachments, release_directory)
                if release_directory else {})
    material = classify(read_json(output / "catalog.json")["items"], attachments, retained)
    replace_json(output, "material-status.json", material)
    if release_directory:
        replace_json(output, "retained-originals.json", {"schema_version": 1, "attachments": retained})
    replace_json(output, "version-manifest.json", versions)
    replace_json(output, "change-events.json", {"schema_version": SCHEMA_VERSION,
                 "normalization_version": NORMALIZATION_VERSION, "comparisons": [changes]})
    if refresh_needed:
        replace_json(output, "revision-impact.json", {"impact": impact, "verification": revalidation})
    events = (changes["events"] + same_version_events(before, after)
              + material_events(before, after, previous, output, revalidation))
    replace_json(output, "events.json", integrated_events(events, prior_commit, after["file_sha256"],
                                                          after["captured_at"]))
    origin = previous_manifest.get("ancillary_provenance", {
        "commit": prior_commit, "snapshot_id": previous_manifest["snapshot_id"],
        "batch_sha256": previous_manifest["batch_sha256"],
    })
    coverage = coverage | {"upcoming": len(upcoming), "laws": len(rows), "originals_verified_in_release": len(retained)}
    observation_state = capture_status(output, after["docs"], versions, coverage, revalidation, after)
    future_health = {"coverage": future_state["coverage"], "query": future_state["query"],
                     "upcoming": len(upcoming)}
    observation_state["future"] = future_health
    checks = build_checks(observation_state, attachments, read_json(output / "catalog.json")["items"],
                          daily.now() if daily else datetime.now(timezone.utc),
                          previous=latest_state(previous), metrics=daily.metrics if daily else metrics,
                          first_due=daily.first_due if daily else None, restored=daily.restored if daily else ())
    observation_state["checks"] = checks
    replace_json(output, CANDIDATE_STATUS, observation_state)
    public = {"schema_version": SCHEMA, "semantic_sha256": observation_state["semantic_sha256"], "source_manifest_sha256": verified["hashes"]["manifest.json"],
              "base_commit": base, "batch_sha256": verified["source_sha256"], "collection_commit": ref,
              "captured_at": verified["captured_at"], "previous_publication_commit": prior_commit,
              "ancillary_provenance": origin, "coverage": coverage,
              "files": {file.relative_to(output).as_posix(): file_record(file)
                        for file in sorted(output.rglob("*")) if file.is_file()}}
    public["snapshot_id"] = manifest_identity(public)
    replace_json(output, "manifest.json", public)
    public_sha = file_record(output / "manifest.json")["sha256"]
    verify_public(output, base, verified["source_sha256"], public_sha)
    return {"snapshot_id": public["snapshot_id"], "base_commit": base, "batch_sha256": public["batch_sha256"],
            "manifest_sha256": public_sha, "previous_publication_commit": prior_commit,
            "ancillary_provenance": origin, "files": len(public["files"]), "attachment_routes": deliveries,
            "law_changes": changes["totals"], "revalidation": revalidation, "live": verified,
            "future": future_health, "check_groups": checks["groups"],
            "material": {k: v for k, v in material.items() if k != "materials"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("batch", "previous", "output", "report"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("ref", "previous-commit", "base", "previous-manifest"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--impact-report", type=Path, help="발행 차단 시에도 남길 개정 영향 보고서")
    parser.add_argument("--attachment-observations", type=Path,
                        help="공식 URL을 키로 하는 before/after 수신 상태 및 SHA-256 JSON")
    parser.add_argument("--observation-limit", type=int, default=96, help="Maximum due attachments per batch")
    parser.add_argument("--daily-ledger", type=Path, help="Existing isolated C03 SQLite ledger")
    parser.add_argument("--future-input", type=Path, help="Authenticated official future source candidates")
    parser.add_argument("--release-directory", type=Path, help="Downloaded pinned archive and checksum")
    parser.add_argument("--hwp-tools", type=Path, default=ROOT / ".hwp-tools")
    args = parser.parse_args()
    if not 0 <= args.observation_limit <= 96:
        parser.error("--observation-limit must be between 0 and 96")
    observations = read_json(args.attachment_observations) if args.attachment_observations else None
    from contextlib import nullcontext
    from law_attachment_daily import daily_ledger
    try:
        with daily_ledger(args.daily_ledger) if args.daily_ledger else nullcontext() as daily:
            report = prepare_live(args.batch, args.previous, args.output, args.ref, args.previous_commit,
                                  args.base, args.previous_manifest, args.impact_report, observations, args.hwp_tools,
                                  observation_limit=args.observation_limit, future_input=args.future_input,
                                  release_directory=args.release_directory, daily=daily)
            if daily:
                report["daily_checks"] = daily.report()
    except (ValueError, KeyError) as exc:
        # A blocked candidate is never a publication receipt.
        blocked = {"result": "BLOCKED", "reason": str(exc), "previous_commit": args.previous_commit}
        prior = args.previous / "manifest.json"
        if prior.is_file() and file_record(prior)["sha256"] == args.previous_manifest:
            blocked["previous_captured_at"] = read_json(prior)["captured_at"]
        replace_json(args.report.parent, args.report.name, blocked)
        raise
    with args.report.open("xb") as output:
        output.write(encoded(report))


if __name__ == "__main__":
    main()
