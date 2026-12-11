"""Read-only V2 representative table trial. A disputed extraction serves its verified original."""

import argparse
from collections import Counter
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import pdfplumber
from pdfminer.pdfexceptions import PDFException
from pdfplumber.utils.exceptions import PdfminerException


def compact(text):
    return re.sub(r"\s+", "", (text or "").replace("ㆍ", "·"))


class NoXmlDeclarations(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ValueError("Office XML declarations must not contain a DTD")


def parse_office_xml(payload):
    if len(payload) > 32 * 1024 * 1024:
        raise ValueError("Office XML exceeds parser limit")
    return ET.fromstring(payload, parser=ET.XMLParser(target=NoXmlDeclarations()))


def office_tables(payload, mode):
    return parse_office_tables(parse_office_xml(payload), mode)


def parse_office_tables(root, mode):
    tables = []
    for table in root.findall(".//TableControl" if mode == "HWP" else ".//{*}tbl"):
        cells = {}
        for cell in table.findall("./TableBody/TableRow/TableCell" if mode == "HWP" else "./{*}tr/{*}tc"):
            if mode == "HWP":
                row, col, height, width = (int(cell.attrib[k]) for k in ("row", "col", "rowspan", "colspan"))
                text = " ".join("".join(node.itertext()) for node in cell.iter("Text"))
            else:
                address, span = cell.find("{*}cellAddr"), cell.find("{*}cellSpan")
                if address is None or span is None:
                    raise ValueError("HWPX 셀 주소 또는 병합 범위 누락")
                row, col = (int(address.attrib[k]) for k in ("rowAddr", "colAddr"))
                height, width = (int(span.attrib[k]) for k in ("rowSpan", "colSpan"))
                text = " ".join("".join(node.itertext()) for node in cell.findall(".//{*}t"))
            if (row, col) in cells or min(height, width) < 1:
                raise ValueError("셀 주소 중복 또는 잘못된 병합 범위")
            cells[row, col] = {"text": text, "span": [height, width]}
            if cell.get("header") in ("1", "true"):
                cells[row, col]["header"] = True
        if not cells:
            raise ValueError("표 셀의 원천 주소를 읽지 못함")
        tables.append(cells)
    return tables


def read_hwpx(archive, name):
    entry = archive.getinfo(name)
    if entry.file_size > 8 * 1024 * 1024:
        raise ValueError("HWPX XML exceeds parser limit")
    return archive.read(entry)


def office_xml(path, mode, hwp_tools):
    if mode == "HWP":
        env = {**os.environ, "PYTHONPATH": str(hwp_tools)}
        return subprocess.run(
            [sys.executable, "-B", "-c", "from hwp5.hwp5proc import main; main()", "xml", str(path)],
            env=env, check=True, capture_output=True, timeout=20,
        ).stdout
    with ZipFile(path) as archive:
        return read_hwpx(archive, "Contents/section0.xml")


def extract_office(path, mode, hwp_tools):
    return office_tables(office_xml(path, mode, hwp_tools), mode)


def inspect_source(pdf_ref, extractor):
    try:
        return extractor(), None
    except (BadZipFile, ET.ParseError, KeyError, OSError, PDFException, PdfminerException,
            ValueError, subprocess.SubprocessError):
        return None, delivery(pdf_ref, None)


def split_notes(text):
    return [compact(part) for part in re.split(r"(?<!\d)\b[12]\.\s+", text)[1:]]


def compare(tables, pdf, fixture):
    errors = set()
    for check in fixture["checks"]:
        table_no, row, col, expected, *options = check
        mode = options[0] if options else "exact"
        span = options[1] if len(options) > 1 else None
        cell = tables[table_no].get((row, col)) if table_no < len(tables) else None
        if cell is None:
            errors.add("CELL_MISSING")
            continue
        value = compact(cell["text"])
        if (mode == "exact" and value != compact(expected)) or (mode == "contains" and compact(expected) not in value):
            errors.add("CELL_VALUE")
        if span and cell["span"] != span:
            errors.add("CELL_SPAN")
    for page, value in fixture["pdf"]:
        if compact(value) not in compact(pdf.pages[page - 1].extract_text()):
            errors.add("PDF_REFERENCE")
    for page, index, row, col, value in fixture.get("pdf_cells", []):
        tables_on_page = pdf.pages[page - 1].find_tables()
        rows = tables_on_page[index].extract() if index < len(tables_on_page) else []
        if row >= len(rows) or col >= len(rows[row]) or compact(rows[row][col]) != compact(value):
            errors.add("PDF_REFERENCE")
    if fixture.get("full"):
        first = pdf.pages[0]
        geometry = first.find_tables()
        if len(pdf.pages) != 1 or len(geometry) != 1 or len(tables) != 1 or len(tables[0]) != 12:
            errors.add("TABLE_COVERAGE")
            return errors
        cells = tables[0]
        measured = geometry[0].extract()
        actual = [[cells.get((row, col), {}).get("text") for col in range(3)] for row in range(2, 5)]
        if len(measured) != 3 or any(len(row) != 3 for row in measured):
            errors.add("TABLE_COVERAGE")
        elif [[compact(x) for x in r] for r in measured] != [[compact(x) for x in r] for r in actual]:
            errors.add("PDF_CELLS")
        if any(cells.get((r, c), {}).get("span") != [1, 1] for r in range(2, 5) for c in range(3)):
            errors.add("CELL_SPAN")
        bottom = first.crop((0, geometry[0].bbox[3], first.width, first.height)).extract_text()
        expected_notes = [compact(s) for s in fixture["notes"]]
        if (split_notes(cells.get((5, 0), {}).get("text", "")) != expected_notes
            or split_notes(bottom) != expected_notes):
            errors.add("NOTES")
    return errors


def delivery(pdf_ref, candidate, errors=(), reason=""):
    if not pdf_ref:
        return {"status": "SOURCE_MISSING", "delivery": "catalog_only", "table": None}
    if errors:
        return {"status": "FAIL", "delivery": "official_pdf", "original": pdf_ref, "table": None, "errors": sorted(errors)}
    if reason or candidate is None:
        return {"status": "REVIEW", "delivery": "official_pdf", "original": pdf_ref, "table": None,
                "reason": reason or "공식 원본은 확인했으나 표 추출 실패"}
    return {"status": "PASS", "delivery": "structured_table", "original": pdf_ref, "table": candidate}


def checked_file(root, source_file):
    path = root / Path(source_file["file"]).name
    content = path.read_bytes()
    if len(content) != source_file["bytes"] or hashlib.sha256(content).hexdigest() != source_file["sha256"]:
        raise ValueError("공식 파일 해시·크기 불일치")
    return path


def run(root, fixtures, hwp_tools):
    packets = json.loads((root / "source-packets.json").read_bytes())
    viewers = {row["source_key"]: row for row in json.loads((root / "current-viewer.json").read_bytes())}
    results, injections = [], {}
    for packet, fixture in zip(packets, fixtures, strict=True):
        number = packet["number"]
        if fixture["number"] != number:
            raise ValueError("공식 원문과 수기 기준의 표본 순서 불일치")
        viewer = viewers[packet["source_key"]]
        if viewer["date"] != packet["effective_date"].replace("-", "") or not viewer["header"]:
            raise ValueError("공식 현행 페이지와 고정 원천 불일치")
        pdf_ref = packet["files"]["PDF"]
        pdf_path = checked_file(root, pdf_ref)
        mode = "HWP" if "HWP" in packet["files"] else "HWPX"
        office_path = checked_file(root, packet["files"][mode])
        tables, fallback = inspect_source(pdf_ref, lambda: extract_office(office_path, mode, hwp_tools))
        if fallback is not None:
            results.append({"number": number, "law": packet["name"], "annex": packet["title"], **fallback})
            continue
        opened, fallback = inspect_source(pdf_ref, lambda: pdfplumber.open(pdf_path))
        if fallback is not None:
            results.append({"number": number, "law": packet["name"], "annex": packet["title"], **fallback})
            continue
        with opened as pdf:
            errors, fallback = inspect_source(pdf_ref, lambda: compare(tables, pdf, fixture))
            if fallback is not None:
                results.append({"number": number, "law": packet["name"], "annex": packet["title"], **fallback})
                continue
            curated = None
            if fixture.get("full") and not errors:
                curated = {f"{r},{c}": value for (r, c), value in tables[0].items() if 2 <= r <= 5}
            result = delivery(pdf_ref, curated, errors, fixture.get("reason", ""))
            if number in (1, 8):
                cases = (
                    [("amount", (8, 3), "31", None, "CELL_VALUE"),
                     ("merge", (7, 0), None, [1, 1], "CELL_SPAN")]
                    if number == 1 else
                    [("footnote", (5, 0), re.split(r"(?<!\d)\b2\.\s+", tables[0][5, 0]["text"], maxsplit=1)[0],
                      None, "NOTES")]
                )
                for key, pos, new_value, new_span, required in cases:
                    bad = deepcopy(tables)
                    if new_value is not None:
                        bad[0][pos]["text"] = new_value
                    if new_span is not None:
                        bad[0][pos]["span"] = new_span
                    failure = delivery(pdf_ref, curated, compare(bad, pdf, fixture))
                    assert failure["status"] == "FAIL" and required in failure["errors"]
                    assert failure["table"] is None and failure["original"] == pdf_ref
                    injections[key] = failure
            if number == 1:
                bad = deepcopy(tables)
                first, second = bad[0][8, 2], bad[0][8, 3]
                first["text"], second["text"] = second["text"], first["text"]
                failure = delivery(pdf_ref, curated, compare(bad, pdf, fixture))
                assert failure["status"] == "FAIL" and "CELL_VALUE" in failure["errors"]
                assert failure["table"] is None and failure["original"] == pdf_ref
                injections["swapped_penalty_amounts"] = failure
            if number == 8:
                for label, extractor in (
                    ("forced_extraction_failure", lambda: office_tables(b"<malformed", "HWP")),
                    ("forced_pdf_extraction_failure", lambda: pdfplumber.open(BytesIO(b"%PDF-1.7\n"))),
                ):
                    _, forced = inspect_source(pdf_ref, extractor)
                    assert forced["status"] == "REVIEW" and forced["delivery"] == "official_pdf"
                    assert forced["table"] is None and forced["original"] == pdf_ref
                    injections[label] = forced
        inline = compact(" ".join(str(x) for x in packet["inline"] or []))
        inline_matches = [compact(x[3]) in inline for x in fixture["checks"] if x[3]]
        results.append({"number": number, "law": packet["name"], "annex": packet["title"],
                        "source_key": packet["source_key"], "source_version": packet["version"],
                        "annex_key": packet["key"], "pages": packet["pages"],
                        "official_document": packet["files"][mode], "viewer": viewer["url"],
                        "current_effective_date": packet["effective_date"], "official_viewer_header": viewer["header"],
                        "office_tables": len(tables),
                        "office_cells": sum(map(len, tables)), "pdf_tables": sum(len(p["tables"]) for p in packet["diagnostics"]),
                        "inline_matches": sum(inline_matches), "inline_checks": len(inline_matches), **result})
    assert set(injections) == {"amount", "merge", "footnote", "swapped_penalty_amounts",
                               "forced_extraction_failure", "forced_pdf_extraction_failure"}
    assert delivery(None, None)["delivery"] == "catalog_only"
    return {"samples": results, "error_injections": injections,
            "status_counts": dict(Counter(r["status"] for r in results))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--hwp-tools", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    fixtures = json.loads(Path(__file__).with_name("law_table_sample_expectations.json").read_bytes())
    results = run(args.sources, fixtures, args.hwp_tools)
    with args.result.open("x", encoding="utf-8", newline="\n") as target:
        json.dump(results, target, ensure_ascii=False, indent=2)
        target.write("\n")
    print(json.dumps(results["status_counts"]))
    return int("FAIL" in results["status_counts"] or "SOURCE_MISSING" in results["status_counts"])


if __name__ == "__main__":
    raise SystemExit(main())
