"""Replay publication of two effective dates for one law version using snapshot 2e23bd9."""
import argparse
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from collect_law_attachments import Transfer
from law_live_publication import prepare_live
from law_publication import verify_public
from law_release_package import encoded, file_record, read_json, require
from law_version_events import raw_info


def offline_attachment(_url, _maximum):
    # The historical snapshot has pending attachment retries.
    return Transfer("DOWNLOAD_FAILED", None, 0, 0, "Offline publication fixture")


def replay(previous):
    manifest = read_json(previous / "manifest.json")
    base, code = manifest["base_commit"], manifest["collection_commit"]
    body = read_json(previous / "laws_data.json")
    row = next(item for item in body["data"] if item["source_key"] == "law:000047")
    root, info, fields = raw_info(row["raw_data"])
    version = str(int(fields["version"]) + 1)
    version_key = next(key for key in ("법령키", "법령일련번호", "MST") if key in root or key in info)
    captured = datetime.fromisoformat(body["metadata"]["latestVersion"])
    candidates = []
    expected = {}
    for effective in ("20261223", "20261224"):
        raw = deepcopy(row["raw_data"])
        candidate_root, candidate_info, _ = raw_info(raw)
        target = candidate_root if version_key in root else candidate_info
        target[version_key] = version
        candidate_info["시행일자"] = effective
        candidates.append({"raw_data": raw, "observed_on": "2026-12-16"})
        expected[f"laws_upcoming/law/000047/{version}-{effective}.json"] = encoded(raw)

    with TemporaryDirectory(prefix="law-future-publication-") as folder:
        work = Path(folder)
        batch = work / "batch"
        batch.mkdir()
        shutil.copytree(previous / "laws_txt", batch / "laws_txt")
        first_capture = captured + timedelta(hours=1)
        body["metadata"]["latestVersion"] = first_capture.isoformat()
        (batch / "laws_data.json").write_bytes(encoded(body))
        future = work / "future.json"
        future.write_bytes(encoded({"coverage": "NATIONAL_LAW_ONLY", "query": {"target": "eflaw", "nw": 2},
                                    "candidates": candidates}))
        first = work / "first"
        report = prepare_live(batch, previous, first, code, "2e23bd9a86ebdce69d5ba05f5aa4bb7ba7239c1d",
                              base, file_record(previous / "manifest.json")["sha256"],
                              observation_limit=0, future_input=future, fetch=offline_attachment)
        verify_public(first, base, report["batch_sha256"], report["manifest_sha256"])
        for name, raw in expected.items():
            require((first / name).read_bytes() == raw, f"Published future original differs: {name}")
        (first / "latest.json").write_bytes(encoded({"schema_version": 1, "snapshot_id": report["snapshot_id"],
                                                    "manifest_sha256": report["manifest_sha256"]}))
        verify_public(first, base, report["batch_sha256"], report["manifest_sha256"], published=True)

        body["metadata"]["latestVersion"] = (first_capture + timedelta(days=1)).isoformat()
        (batch / "laws_data.json").write_bytes(encoded(body))
        second = work / "second"
        again = prepare_live(batch, first, second, code, "c" * 40, base, report["manifest_sha256"],
                             observation_limit=0, fetch=offline_attachment)
        verify_public(second, base, again["batch_sha256"], again["manifest_sha256"])
        for name, raw in expected.items():
            require((second / name).read_bytes() == raw, f"Next-day future original differs: {name}")
        print(f"Verified candidate and published snapshots, then retained {len(expected)} originals the next day:")
        print("\n".join(expected))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predecessor", type=Path, required=True)
    replay(parser.parse_args().predecessor)
