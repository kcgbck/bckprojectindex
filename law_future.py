"""Keep official future copies separate until the approved current source confirms them."""
from collections import defaultdict
from datetime import date
from pathlib import Path
import re

from law_release_package import digest, encoded, read_json, require
from law_version_events import raw_info


NOT_CURRENT = "OFFICIAL_NOT_YET_CURRENT"
UPCOMING_PATH = "laws_upcoming"
DATE_FIELDS = {"조문시행일자", "조문별시행일자", "조문시행일자문자열", "별표시행일자", "별표시행일자문자열"}


def dates(value, path=""):
    if isinstance(value, dict):
        for key, child in value.items():
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key in DATE_FIELDS and child:
                yield {"pointer": pointer, "official_value": child}
            else:
                yield from dates(child, pointer)
    elif isinstance(value, list):
        for number, child in enumerate(value):
            yield from dates(child, path + f"/{number}")


def prepare_future(previous, output, observed, registry, current, as_of):
    payload = read_json(observed) if observed else {"coverage": "NOT_RUN", "candidates": []}
    require(payload["coverage"] in {"NOT_RUN", "LOOKUP_FAILED", "NATIONAL_LAW_ONLY"}, "Unknown future source coverage")
    version_file = read_json(previous / "versions.json")
    candidates = {}
    for record in version_file.get("retained_notices", []):
        old_archive = record["archive"]
        require(re.fullmatch(r"laws_upcoming/law/[0-9]+/[0-9]+(?:-[0-9]{8})?\.json", old_archive),
                "Invalid future archive path")
        raw = read_json(previous / old_archive)
        candidates[record["source_key"], record["version"], record["effective_date"]] = (raw, record["observed_on"], False)
    for row in payload["candidates"]:
        _, _, fields = raw_info(row["raw_data"])
        require(fields["domain"] == "law" and date.fromisoformat(fields["effective_date"]) > as_of
                and date.fromisoformat(row["observed_on"]) <= as_of,
                "Candidate is not a national law with a confirmed future effective date")
        candidates[fields["source_key"], fields["version"], fields["effective_date"]] = (
            row["raw_data"], row["observed_on"], True)
    by_source = {row["source_key"]: key for key, row in registry.items()}
    by_key = defaultdict(list)
    notices = []
    for (source, version, effective), (raw, observed_on, fresh) in sorted(candidates.items()):
        _, _, fields = raw_info(raw)
        legacy_id = by_source[source]
        require((fields["source_key"], fields["version"], fields["effective_date"]) == (source, version, effective),
                "Future archive identity mismatch")
        active_version = current[legacy_id]["version"]
        if (active_version["version"], active_version["effective_date"]) == (version, effective):
            continue
        identifier = source.split(":")[1]
        saved = Path(UPCOMING_PATH) / "law" / identifier / f"{version}-{effective.replace('-', '')}.json"
        path = output / saved
        path.parent.mkdir(parents=True, exist_ok=True)
        body = encoded(raw)
        path.write_bytes(body)
        record = fields | {"legacy_id": legacy_id, "evidence": NOT_CURRENT, "archive": saved.as_posix(),
                           "archive_file_sha256": digest(body), "observed_on": observed_on,
                           "freshness": "OBSERVED" if fresh else "RETAINED_OBSERVATION",
                           "individual_effective_dates": list(dates(raw))}
        notices.append(record)
        by_key[legacy_id].append(record)
    state = {"coverage": payload["coverage"], "query": payload.get("query"), "retained_notices": notices}
    return by_key, state
