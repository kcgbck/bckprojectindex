"""Re-run the fixed stage 6 regular-annex cohort against verified official bytes."""
import argparse
from collections import Counter
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
from subprocess import CalledProcessError
from tempfile import TemporaryDirectory

import pdfplumber

from collect_law_attachments import official_sequence
from law_table_sources import collect, targets
from verify_law_table_samples import compare, extract_office
from verify_law_tables import get_blob, inspect_annex, key, record_map, render_output


def table_digest(table):
    structure = {k: v for k, v in table.items() if k not in {"inline_cell_matches", "inline_cells_checked"}}
    return sha256(json.dumps(structure, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def stage5_evidence(db, case, hwp_tools, fixtures):
    sample = case.get("stage5_sample")
    if sample is None:
        return None
    fixture = fixtures[sample]
    sources = case["sources"]
    if not fixture.get("full"):
        raise ValueError(f"Stage 5 sample {sample} lacks a full-table check")
    with TemporaryDirectory() as temp:
        original = sources["office"]
        source = Path(temp) / f"sample.{original['format'].lower()}"
        source.write_bytes(get_blob(db, original))
        try:
            tables = extract_office(source, original["format"], hwp_tools)
        except CalledProcessError as problem:
            lines = (problem.stderr or b"").decode("utf-8", errors="replace").splitlines()
            detail = lines[-1][:300] if lines else "no stderr"
            raise ValueError(f"Stage 5 HWP parser exited {problem.returncode}: {detail}") from None
    with pdfplumber.open(BytesIO(get_blob(db, sources["pdf"]))) as pdf:
        errors = compare(tables, pdf, fixture)
    if errors:
        raise ValueError(f"Stage 5 sample {sample} differs: {sorted(errors)}")
    return {"original": {"sha256": sources["pdf"]["sha"]},
            "official_document": {"sha256": sources["office"]["sha"]},
            "table": {f"{r},{c}": cell for (r, c), cell in tables[0].items() if 2 <= r <= 5}}


def verify(cases, cache, hwp_tools, output, fetch):
    rows = [case["annex"] | {"inline": None} for case in cases]
    baseline = {key(case["annex"]): case["previous_table_sha256"] for case in cases if "previous_table_sha256" in case}
    if len(rows) != 63 or len(set(map(key, rows))) != 63 or len(baseline) != 33:
        raise ValueError("Expected 63 unique annexes and 33 baseline passes")
    if any(row["kind"] != "별표" or set(row["files"]) != {"pdf", "office"} for row in rows):
        raise ValueError("The fixed cohort must contain annexes with PDF and office originals")
    plan = targets(rows)
    if len(plan) != 126 or len({official_sequence(url) for _, url in plan}) != 126:
        raise ValueError("Expected 126 unique official attachment IDs")
    fixtures = {sample["number"]: sample for sample in json.loads(
        Path(__file__).with_name("law_table_sample_expectations.json").read_bytes())}
    (sample, sample_row), = ((case, row) for case, row in zip(cases, rows, strict=True)
                             if case.get("stage5_sample") == 8)
    if fetch:
        if cache.exists():
            raise ValueError("Use a fresh cache for an official-source run")
        collect(cache, targets([sample_row]), workers=2)
    if not cache.is_file():
        raise ValueError("Missing official-source cache")
    cache_uri = cache.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(cache_uri, uri=True)) as db:
        sample_evidence = stage5_evidence(db, sample, hwp_tools, fixtures)
    if fetch:
        collect(cache, plan, workers=4)

    results = []
    regressions = []
    with closing(sqlite3.connect(cache_uri, uri=True)) as db:
        records = record_map(db)
        mismatched = []
        for case, row in zip(cases, rows, strict=True):
            for kind, refs in row["files"].items():
                ref, = refs
                seq = official_sequence(ref["url"])
                expected = case["sources"][kind]
                actual = records.get(seq, {})
                if (actual.get("status") != "COLLECTED"
                        or any(actual.get(field) != expected[field] for field in ("sha", "size", "format"))):
                    mismatched.append((seq, actual.get("status"), actual.get("detail")))
        if mismatched:
            raise ValueError(f"Official originals differ or are unavailable ({len(mismatched)}): {mismatched}")

        for row in rows:
            evidence = sample_evidence if row is sample_row else None
            result = inspect_annex(cache, row, records, hwp_tools, evidence)
            identity = key(row)
            if identity in baseline and (result["status"] != "PASS" or table_digest(result["table"]) != baseline[identity]):
                regressions.append(identity)
            results.append(result)

    counts = Counter(result["status"] for result in results)
    render_output(output, results, {"total": len(rows), "status": counts})
    catalog = json.loads((output / "catalog.json").read_bytes())["items"]
    if list(map(key, catalog)) != list(map(key, rows)):
        raise ValueError("Rendered catalog does not match the fixed cohort")
    fallbacks = 0
    for item in catalog:
        if item["status"] == "PASS":
            if set(item["outputs"]) != {"json", "html", "cards"} or not all(
                (output / file).is_file() for file in item["outputs"].values()
            ):
                raise ValueError(f"Missing structured outputs: {key(item)}")
        else:
            if (item["original"]["kind"], item["original"]["status"]) != ("pdf", "COLLECTED") or "outputs" in item:
                raise ValueError(f"Missing official PDF fallback: {key(item)}")
            fallbacks += 1

    print(f"Official originals verified: {len(plan)}; structured files: {counts['PASS'] * 3}", flush=True)
    print(f"PASS {counts['PASS']}/{len(rows)} | REVIEW {counts['REVIEW']} | FAIL {counts['FAIL']}", flush=True)
    print(f"Original PASS unchanged: {len(baseline) - len(regressions)}/{len(baseline)}; PDF fallbacks: {fallbacks}")
    for item in catalog:
        if item["status"] != "PASS":
            print(f"{'/'.join(key(item))}: {item['reason']} → {item['original']['url']}")
    if regressions:
        print(f"Changed baseline passes: {regressions}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as stream:
            stream.write(f"### Fixed cohort\n\n- Original files with matching hashes: {len(plan)}\n"
                         f"- Structured tables: {counts['PASS']}/{len(rows)} (required: ≥60)\n"
                         f"- Baseline PASS unchanged: {len(baseline) - len(regressions)}/{len(baseline)}\n"
                         f"- Official PDF fallbacks: {fallbacks}\n")
    return 0 if counts["PASS"] >= 60 and not regressions else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--hwp-tools", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    cases = json.loads(Path(__file__).with_name("law_regular_cohort.json").read_bytes())
    return verify(cases, args.cache, args.hwp_tools, args.output, args.fetch)


if __name__ == "__main__":
    raise SystemExit(main())
