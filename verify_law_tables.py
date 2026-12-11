"""Cross-check official annex tables and build a local, fail-closed output catalog."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from hashlib import sha256
from html import escape
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile, BadZipFile

import pdfplumber
from pdfplumber.utils.text import WordExtractor
import pymupdf

from collect_law_attachments import official_sequence
from law_table_sources import load_annexes, targets
from verify_law_table_samples import compact, inspect_source, office_xml, parse_office_tables, parse_office_xml, read_hwpx

NUMBERS = re.compile(r"[+\-−]?\d+(?:[.,]\d+)*")
NOTE_MARK = re.compile(r"※|[†‡*]|주\s*\d+")
NOTE_PARAGRAPH = re.compile(r"^\s*\*\s+\S")
STAGE5_CHECKS = ("SOURCE_ID", "ATTACHMENT_SHA256", "OFFICE_PDF_CELL", "NUMBER_UNIT", "SPAN", "FOOTNOTE")


def key(row):
    return tuple(row[f] for f in ("source_key", "source_version", "kind", "annex_key"))


def comparison_text(text):
    # Official PDFs sometimes encode the Korean middle dot between syllables as a medial jamo.
    return re.sub(r"(?<=[가-힣])ᆞ(?=[가-힣])", "·", compact(text))


def exact_text(office, pdf):
    return (comparison_text(office) == comparison_text(pdf)
            and NUMBERS.findall(office or "") == NUMBERS.findall(pdf or ""))


def hwpx_bullets(header):
    symbols = {b.attrib["id"]: b.get("char") for b in header.findall(".//{*}bullet")
               if b.get("useImage") == "0" and b.get("char")}
    return {prop.attrib["id"]: symbols[heading.get("idRef")] for prop in header.findall(".//{*}paraPr")
            if (heading := prop.find("{*}heading")) is not None and heading.get("type") == "BULLET"
            and heading.get("level") == "0" and heading.get("idRef") in symbols}


def hwpx_paragraph(paragraph, bullets):
    texts = paragraph.findall(".//{*}t")
    text = " ".join("".join(t.itertext()) for t in texts)
    bullet = bullets.get(paragraph.get("paraPrIDRef"))
    return f"{bullet} {text.lstrip()}" if bullet and text.strip() else text


def extract_office_document(path, mode, hwp_tools):
    root = parse_office_xml(office_xml(path, mode, hwp_tools))
    tables = parse_office_tables(root, mode)
    if len(tables) > 1:
        return tables, multi_office_context(root, mode, len(tables)), ""
    if not tables:
        return tables, "", ""
    if mode == "HWP":
        body = root.find("BodyText")
        table = body.find(".//TableControl")
        text_tag = "Text"
    else:
        body = root
        table = root.find(".//{*}tbl")
        text_tag = "{*}t"
        with ZipFile(path) as archive:
            bullets = hwpx_bullets(parse_office_xml(read_hwpx(archive, "Contents/header.xml")))
        for cell in table.findall("./{*}tr/{*}tc"):
            address = cell.find("{*}cellAddr")
            pos = int(address.attrib["rowAddr"]), int(address.attrib["colAddr"])
            paragraphs = cell.findall("./{*}subList/{*}p")
            if any(p.get("paraPrIDRef") in bullets for p in paragraphs) or "*" in tables[0][pos]["text"]:
                if [t for p in paragraphs for t in p.findall(".//{*}t")] != cell.findall(".//{*}t"):
                    raise ValueError("HWPX 셀의 문단 구조를 확인하지 못함")
                tables[0][pos]["text"] = "\n".join(hwpx_paragraph(p, bullets) for p in paragraphs)

    # A floating HWP table can precede the glyphs of its anchor line in the XML.
    # Offer that line as page heading evidence only when the table is positioned below it.
    anchor_text = set()
    if (mode == "HWP" and table.get("inline") == "0" and table.get("flow") == "block"
            and table.get("vrelto") == "paragraph" and table.get("valign") == "top"
            and int(table.get("y", "0")) > 0):
        anchor = next((line for line in body.iter("LineSeg") if table in line), None)
        if anchor is not None:
            anchor_text = {node for node in list(anchor)[list(anchor).index(table) + 1:] if node.tag == text_tag}

    # Skip the table subtree and retain the source order of text on either side.
    partition = [[], []]
    side = 0
    inside = set(table.iter())
    text_nodes = set(body.findall(f".//{text_tag}"))
    for node in body.iter():
        if node is table:
            side = 1
        if node in text_nodes and node not in inside:
            partition[0 if node in anchor_text else side].append("".join(node.itertext()))
    return tables, *(" ".join(part) for part in partition)


def source_record(record, url, kind):
    if not record:
        return {"url": url, "kind": kind, "status": "NOT_FETCHED"}
    return {"url": url, "kind": kind, **record}


def get_blob(db, ref):
    raw = db.execute("SELECT content FROM blobs WHERE sha=?", (ref["sha"],)).fetchone()
    if not raw or sha256(raw[0]).hexdigest() != ref["sha"] or len(raw[0]) != ref["size"]:
        raise ValueError("공식 원본 해시 또는 수신 크기 불일치")
    return raw[0]


def select_original(source_refs):
    return next((r for r in source_refs if r["status"] == "COLLECTED"), None) or next(
        (r for r in source_refs if r["url"]), None
    )


def outcome(status, table_type, reason, **extra):
    return {"status": status, "type": table_type, "reason": reason, **extra}


def inspect_pdf(raw):
    """Classify visual constraints before attempting a lossless structural match."""
    with pymupdf.open(stream=raw, filetype="pdf") as pdf:
        if pdf.needs_pass or not len(pdf):
            return None, 0, {"PDF_UNREADABLE"}
        pages = len(pdf)
        traits = {"MULTIPAGE"} if pages > 1 else set()
        text_pages = 0
        for page in pdf:
            text_pages += bool(page.get_text("text").strip())
            if page.get_images() or page.get_image_info():
                traits.add("GRAPHIC")
            if any(page.widgets()):
                traits.add("FORM_FIELDS")
            for p in page.get_drawings():
                for shape in p["items"]:
                    if shape[0] in ("c", "qu") or (shape[0] == "l" and abs(shape[1].x - shape[2].x) > 2
                                                  and abs(shape[1].y - shape[2].y) > 2):
                        traits.add("VECTOR_GRAPHIC")
        if not text_pages:
            traits.add("SCAN_OR_NO_TEXT")
        return ("TEXT_PAGES" if text_pages else "IMAGE_PAGES"), pages, traits


def pdf_cells(table):
    coords = [sorted({rect[i] for rect in table.cells for i in axes}) for axes in ((0, 2), (1, 3))]
    xs, ys = [{p: i for i, p in enumerate(values)} for values in coords]
    cells = {}
    for row, texts in zip(table.rows, table.extract(), strict=True):
        for rect, value in zip(row.cells, texts, strict=True):
            if rect is None:
                continue
            x0, y0, x1, y1 = rect
            pos = ys[y0], xs[x0]
            if pos in cells:
                raise ValueError("PDF 셀 좌표 중복")
            cells[pos] = {"text": value or "", "span": [ys[y1] - ys[y0], xs[x1] - xs[x0]],
                          "bbox": [round(v, 3) for v in rect]}
    return cells, len(ys) - 1, len(xs) - 1


def grid_covered(cells, rows, cols):
    seen = set()
    for (row, col), item in cells.items():
        height, width = item["span"]
        if row < 0 or col < 0 or height < 1 or width < 1 or row + height > rows or col + width > cols:
            return False
        area = {(r, c) for r in range(row, row + height) for c in range(col, col + width)}
        if seen & area:
            return False
        seen.update(area)
    return len(seen) == rows * cols


def find_office_grid(office, rows, cols):
    """Locate the bordered grid within an office table with optional full-width heading rows."""
    office_rows = max(r + cell["span"][0] for (r, _), cell in office.items())
    office_cols = max(c + cell["span"][1] for (_, c), cell in office.items())
    if office_cols != cols or not grid_covered(office, office_rows, office_cols):
        return []
    options = []
    for start in range(office_rows - rows + 1):
        stop = start + rows
        outside = [(r, c, cell) for (r, c), cell in office.items() if not start <= r < stop]
        if any(c or cell["span"] != [1, cols] for r, c, cell in outside):
            continue
        region = {(r - start, c): v for (r, c), v in office.items() if start <= r < stop}
        if grid_covered(region, rows, cols):
            before = " ".join(cell["text"] for r, _, cell in sorted(outside) if r < start)
            after = " ".join(cell["text"] for r, _, cell in sorted(outside) if r >= stop)
            options.append((region, before, after, start))
    return options


def band_text(page, bbox):
    left, top, right, bottom = bbox
    chars = [char for char in page.chars
             if top <= (char["top"] + char["bottom"]) / 2 < bottom
             and left <= (char["x0"] + char["x1"]) / 2 < right]
    letters = WordExtractor().extract_wordmap(chars).to_textmap().tuples
    positions = [i for i, (letter, _) in enumerate(letters) if not letter.isspace()]
    return letters, positions


def match_unruled_rows(page, measured, office, rows, cols):
    """Prove office row boundaries with PDF glyphs inside each ruled column and band."""
    if any(cell["span"] != [1, 1] for cell in measured.values()):
        return None
    interior = [r for (r, _), cell in office.items() if cell["span"] != [1, cols]]
    if not interior:
        return None
    height = max(interior) - min(interior) + 1
    if height <= rows:
        return None
    options = find_office_grid(office, height, cols)
    if len(options) != 1 or any(c["span"] != [1, 1] for c in options[0][0].values()):
        return None

    grid = options[0][0]
    result = {}
    start = 0
    for band in range(rows):
        cells = [measured[band, c] for c in range(cols)]
        columns = [band_text(page, cell["bbox"]) for cell in cells]
        cursors = [0] * cols
        bounds = []
        proven = {}
        for row in range(start, height):
            anchors = []
            for col, (letters, positions) in enumerate(columns):
                text = grid[row, col]["text"]
                length = len(comparison_text(text))
                begin, end = cursors[col], cursors[col] + length
                if not length:
                    proven[row, col] = ""
                    continue
                if end > len(positions):
                    return None
                segment = letters[positions[begin]:positions[end - 1] + 1]
                pdf_text = "".join(letter for letter, _ in segment)
                if not exact_text(text, pdf_text):
                    return None
                proven[row, col] = pdf_text
                anchors.extend(char for letter, char in segment if char is not None and not letter.isspace())
                cursors[col] = end
            if not anchors:
                return None
            bounds.append((min(c["top"] for c in anchors), max(c["bottom"] for c in anchors)))
            if all(cursor == len(positions) for cursor, (_, positions) in zip(cursors, columns, strict=True)):
                break
        else:
            return None

        if any(upper[1] >= lower[0] for upper, lower in zip(bounds, bounds[1:])):
            return None
        for col, cell in enumerate(cells):
            left, top, right, bottom = cell["bbox"]
            edges = [top, *((a[1] + b[0]) / 2 for a, b in zip(bounds, bounds[1:])), bottom]
            if edges != sorted(set(edges)):
                return None
            for row, (y0, y1) in enumerate(zip(edges, edges[1:]), start):
                result[row, col] = {"text": proven[row, col], "span": [1, 1], "page": page.page_number,
                                    "bbox": [left, round(y0, 3), right, round(y1, 3)],
                                    "layout": "PDF_TEXT_WITHIN_RULED_COLUMNS" if len(bounds) > 1 else "PDF_RULED_CELL"}
        start += len(bounds)
    return (result, height, options[0]) if start == height else None


def strip_title(text):
    return compact(re.sub(r"<[^<>]*(?:개정|신설|제정)[^<>]*>", "", text or "")).strip("■□◆◇")


def context_proven(row, pdf_head, pdf_tail, office_head, office_tail, outside):
    # Preserve all text outside the table and fail closed on side notes or unlinked footnotes.
    head = strip_title(pdf_head)
    title = strip_title(row["name"])
    law = compact(row["law"])
    heading = re.sub(r"^\[?" + re.escape(law) + r"\]?", "", head, count=1)
    heading = re.sub(r"^\[(?:별표|별지|서식|별첨|부록|별도)[^\]]*\]", "", heading)
    known_title = bool(title and heading in ("", title))
    same_head = bool(office_head.strip()) and exact_text(office_head, pdf_head)
    return (not compact(outside) and not compact(pdf_tail) and not compact(office_tail)
            and (known_title or same_head))


def unresolved_note(office, pdf):
    if not NOTE_MARK.search(office):
        return False
    paragraphs = office.splitlines()
    for i, paragraph in enumerate(paragraphs):
        if i and NOTE_PARAGRAPH.match(paragraph):
            paragraph = paragraph.lstrip()[1:]
        if NOTE_MARK.search(paragraph):
            return True
    return sum(bool(NOTE_PARAGRAPH.match(p)) for p in paragraphs) != sum(
        bool(NOTE_PARAGRAPH.match(line)) for line in pdf.splitlines())


def normalize_cells(office, pdf, office_offset):
    return [
        {"row": r, "col": c, "row_span": cell["span"][0], "col_span": cell["span"][1],
         "text_raw": cell["text"], "source_location": {"page": pdf[r, c].get("page", 1), "bbox": pdf[r, c]["bbox"],
                                                       "office_row": r + office_offset, "office_col": c}
          | ({"layout": pdf[r, c]["layout"]} if "layout" in pdf[r, c] else {})}
        for (r, c), cell in sorted(office.items())
    ]


def page_context(page, table):
    left, top, right, bottom = table.bbox
    def get_text(box):
        return page.crop(box).extract_text() or ""
    # Use text character centers for side coverage to avoid border clipping.
    outside = "".join(c["text"] for c in page.chars if top <= (c["top"] + c["bottom"]) / 2 <= bottom
                      and not left <= (c["x0"] + c["x1"]) / 2 <= right)
    head = get_text((0, 0, page.width, top)) if top > 0 else ""
    tail = get_text((0, bottom, page.width, page.height)) if bottom < page.height else ""
    return head, tail, outside


def same_header(first, another, cols):
    return all(a is not None and b is not None and a["span"] == b["span"] == [1, 1]
               and bool(compact(a["text"])) and exact_text(a["text"], b["text"])
               for col in range(cols) for a, b in [(first.get((0, col)), another.get((0, col)))])


def multi_office_context(root, mode, expected_count):
    body = root.find("BodyText") if mode == "HWP" else root
    if body is None:
        return None
    table_nodes = body.findall(".//TableControl" if mode == "HWP" else ".//{*}tbl")
    if len(table_nodes) != expected_count or any(
        inner is not outer and inner in set(outer.iter()) for outer in table_nodes for inner in table_nodes
    ):
        return None
    if mode == "HWPX" and any(node.get("paraPrIDRef") is not None for node in root.findall(".//{*}p")):
        # Multiple-table HWPX with numbering or generated glyphs requires separate paragraph evidence.
        return None
    text_nodes = set(body.findall(".//Text" if mode == "HWP" else ".//{*}t"))
    skipped = {node for table in table_nodes for node in table.iter() if node is not table}
    contexts = [[]]
    for node in body.iter():
        if node in table_nodes:
            if mode == "HWP" and node.get("inline") != "1":
                return None
            contexts.append([])
        elif node in text_nodes and node not in skipped:
            contexts[-1].append("".join(node.itertext()))
    return [" ".join(part) for part in contexts]


def verified_headers(office, rows, cols):
    if all((cell := office.get((0, col))) and cell["text"].strip() and cell["span"] == [1, 1]
           for col in range(cols)) and not any(r for (r, _), cell in office.items() if cell.get("header")):
        return 1, None
    marked = [(r, c, cell) for (r, c), cell in office.items() if cell.get("header")]
    depth = max((r + cell["span"][0] for r, _, cell in marked), default=0)
    if not 0 < depth < rows or any(bool(cell.get("header")) != (r < depth)
                                  for (r, _), cell in office.items()):
        return 0, None
    paths = [[cell["text"] for r, c, cell in sorted(marked) if c <= col < c + cell["span"][1]]
             for col in range(cols)]
    if len({tuple(path) for path in paths}) != cols or any(not path or not all(t.strip() for t in path) for path in paths):
        return 0, None
    return depth, paths


def compare_independent_tables(pdf, detected, tables, contexts):
    if (not isinstance(contexts, list) or len(contexts) != len(tables) + 1
            or sum(map(len, detected)) != len(tables) or any(not values for values in detected)):
        return None
    parts, seen_context = [], [""]
    for page, found in zip(pdf.pages, detected, strict=True):
        top = 0
        for table in sorted(found, key=lambda item: item.bbox[1]):
            if table.bbox[1] < top or compact(page_context(page, table)[2]):
                return None
            if table.bbox[1] > top:
                seen_context[-1] += " " + (page.crop((0, top, page.width, table.bbox[1])).extract_text() or "")
            top = table.bbox[3]
            measured, rows, cols = pdf_cells(table)
            office = tables[len(parts)]
            if min(rows, cols) < 2 or not grid_covered(measured, rows, cols):
                return None
            if office.keys() != measured.keys() or any(
                cell["span"] != measured[pos]["span"] or not exact_text(cell["text"], measured[pos]["text"])
                or unresolved_note(cell["text"], measured[pos]["text"]) for pos, cell in office.items()
            ):
                return None
            depth, paths = verified_headers(office, rows, cols)
            if not depth:
                return None
            locations = {pos: cell | {"page": page.page_number} for pos, cell in measured.items()}
            parts.append({"table_id": f"table-{len(parts) + 1}", "pdf_pages": [page.page_number],
                          "rows": rows, "cols": cols, "cells": normalize_cells(office, locations, 0),
                          "header_rows": depth, "header_paths": paths, "footnotes": [], "context": ""})
            seen_context.append("")
        if page.height > top:
            seen_context[-1] += " " + (page.crop((0, top, page.width, page.height)).extract_text() or "")
    if not all(exact_text(a, b) for a, b in zip(contexts, seen_context, strict=True)):
        return None
    for position, part in enumerate(parts):
        part["context"] = seen_context[position].strip()
    return outcome("PASS", "MULTIPLE_TABLES", "INDEPENDENT_TABLE_ORDER_AND_CONTEXT_MATCH", table={
        "representation": "MULTIPLE_TABLES", "parts": parts, "footnotes": [], "context": "",
        "after_table": {"text_raw": seen_context[-1].strip()}, "checks": list(STAGE5_CHECKS),
    })


def compare_document(row, pdf, tables, document_before="", document_after=""):
    multipage = len(pdf.pages) > 1
    detected = [page.find_tables() for page in pdf.pages]
    total_detected = sum(map(len, detected))
    if not total_detected and not tables:
        return outcome("REVIEW", "NO_GRID", "NO_TABULAR_GRID")
    if len(tables) > 1:
        confirmed = compare_independent_tables(pdf, detected, tables, document_before)
        if confirmed:
            return confirmed
    if any(len(found) != 1 for found in detected) or len(tables) != 1:
        table_type = "MULTIPAGE" if multipage else (
            "MULTIPLE_TABLES" if max(total_detected, len(tables)) > 1 else "IRREGULAR")
        return outcome("REVIEW", table_type, "PAGE_CONTINUITY_UNPROVEN" if multipage else "TABLE_COUNT_UNPROVEN",
                       pdf_tables=total_detected, office_tables=len(tables))
    measured = {}
    repeated_headers = []
    contexts = []
    rows = cols = 0
    for page, (table,) in zip(pdf.pages, detected, strict=True):
        cells, page_rows, page_cols = pdf_cells(table)
        if not grid_covered(cells, page_rows, page_cols) or min(page_rows, page_cols) < 2:
            return outcome("REVIEW", "MULTIPAGE" if multipage else "IRREGULAR",
                           "PAGE_GRID_INCOMPLETE" if multipage else "PDF_GRID_INCOMPLETE")
        if cols and page_cols != cols:
            return outcome("REVIEW", "MULTIPAGE", "PAGE_COLUMN_COUNT_CHANGED")
        cols = page_cols
        drop = 0
        if rows and same_header(measured, cells, cols):
            repeated_headers.append({"page": page.page_number, "bbox": list(table.rows[0].bbox)})
            drop = 1
        for (r, c), value in cells.items():
            if r >= drop:
                measured[rows + r - drop, c] = value | {"page": page.page_number}
        rows += page_rows - drop
        contexts.append(page_context(page, table))

    table_type = "MULTIPAGE" if multipage else (
        "MERGED" if any(c["span"] != [1, 1] for c in measured.values()) else "REGULAR")
    options = find_office_grid(tables[0], rows, cols)
    inferred = False
    if not options and not multipage:
        recovered = match_unruled_rows(pdf.pages[0], measured, tables[0], rows, cols)
        if recovered:
            measured, rows, option = recovered
            options = [option]
            inferred = True
    if not options:
        return outcome("REVIEW", table_type, "PAGE_CONTINUITY_UNPROVEN" if multipage else "GRID_ALIGNMENT_UNPROVEN")
    aligned = [opt for opt in options if {k: x["span"] for k, x in opt[0].items()}
               == {k: x["span"] for k, x in measured.items()}]
    if not aligned:
        return outcome("FAIL", table_type, "CELL_SPAN_MISMATCH")
    matched = [opt for opt in aligned if all(exact_text(cell["text"], measured[pos]["text"])
                                             for pos, cell in opt[0].items())]
    if len(matched) != 1:
        numbers = any(NUMBERS.findall(cell["text"]) != NUMBERS.findall(measured[pos]["text"])
                      for opt in aligned for pos, cell in opt[0].items())
        return outcome("FAIL" if not matched else "REVIEW", table_type, "NUMBER_MISMATCH" if not matched and numbers
                       else "CELL_TEXT_MISMATCH" if not matched else "AMBIGUOUS_GRID_ALIGNMENT")
    office, before, after, offset = matched[0]
    if any(unresolved_note(cell["text"], measured[pos]["text"]) for pos, cell in office.items()):
        return outcome("REVIEW", table_type, "NOTE_REFERENCE_UNPROVEN")
    depth, paths = verified_headers(office, rows, cols)
    if not depth:
        return outcome("REVIEW", "MULTILEVEL_HEADER", "COLUMN_HEADERS_UNPROVEN")

    heading, tail, outside = contexts[0]
    legacy_context = not inferred and context_proven(row, heading, tail, before, after, outside)
    same_context = (not multipage and not compact(outside)
                    and exact_text(f"{document_before} {before}", heading)
                    and exact_text(f"{after} {document_after}", tail))
    tail_page = 1
    later_context_ok = all(
        context_proven(row, head, end, "", "", sides) or
        (exact_text(head, heading) and not compact(end) and not compact(sides))
        for head, end, sides in contexts[1:]
    )
    if not ((legacy_context or same_context) and later_context_ok):
        if not (multipage and not compact(tail) and not compact(outside)
                and exact_text(f"{document_before} {before}", heading)
                and exact_text(f"{after} {document_after}", contexts[-1][1])
                and all((not compact(head) or exact_text(head, heading)) and not compact(sides)
                        for head, _, sides in contexts[1:])
                and all(not compact(end) for _, end, _ in contexts[1:-1])):
            return outcome("REVIEW", table_type, "OUTSIDE_CONTEXT_UNPROVEN")
        tail, tail_page = contexts[-1][1], pdf.pages[-1].page_number

    inline = compact(json.dumps(row["inline"], ensure_ascii=False)) if row["inline"] else ""
    text_cells = [compact(cell["text"]) for cell in office.values() if compact(cell["text"])]
    cells = normalize_cells(office, measured, offset)
    notes = []
    trailing_context = {}
    if tail.strip():
        bottom = max(c["bbox"][3] for c in measured.values() if c["page"] == tail_page)
        trailing = {"text_raw": tail, "source_location": {"page": tail_page, "after_y": bottom}}
        if compact(tail).startswith(("비고", "※")):
            notes.append(trailing | {"scope": "table"})
            table_type = "REGULAR_WITH_NOTES" if table_type == "REGULAR" else table_type
        else:
            trailing_context["after_table"] = trailing
    reason = "INDEPENDENT_CELL_AND_TEXT_ROW_MATCH" if inferred else "INDEPENDENT_CELL_AND_LAYOUT_MATCH"
    return outcome("PASS", table_type, reason,
                   table={"rows": rows, "cols": cols, "cells": cells, "context": heading, "footnotes": notes,
                          **trailing_context, **({"header_rows": depth, "header_paths": paths} if paths else {}),
                          "repeated_headers": repeated_headers,
                          "checks": list(STAGE5_CHECKS), "inline_cell_matches": sum(x in inline for x in text_cells),
                          "inline_cells_checked": len(text_cells) if inline else 0})


def proven_sample(row, sources, pdf_raw, evidence):
    if not evidence or not all(any(r["sha"] == expected["sha256"] for r in sources
                                   if r["status"] == "COLLECTED")
                               for expected in (evidence["original"], evidence["official_document"])):
        return None
    with pdfplumber.open(BytesIO(pdf_raw)) as pdf:
        measured, rows, cols = pdf_cells(pdf.pages[0].find_tables()[0])
        grid = {(int(r) - 2, int(c)): cell for loc, cell in evidence["table"].items()
                for r, c in (loc.split(","),) if int(r) < 5}
        cells = normalize_cells(grid, measured, 2)
        notes = [{"text_raw": evidence["table"]["5,0"]["text"], "scope": "table", "source_location": {"page": 1}}]
        caption = pdf.pages[0].crop((0, 0, pdf.pages[0].width, min(c["bbox"][1] for c in measured.values())))
        return outcome("PASS", "REGULAR_WITH_NOTES", "VERIFIED_STAGE5_HASHES",
                       table={"rows": rows, "cols": cols, "cells": cells, "context": caption.extract_text(),
                              "footnotes": notes, "checks": list(STAGE5_CHECKS)})


def inspect_annex(db_path, row, records, hwp_tools, evidence):
    refs = [source_record(records.get(official_sequence(r["url"])), r["url"], kind)
            for kind in ("pdf", "office", "image") for r in row["files"].get(kind, []) if r["url"]]
    original = select_original(refs)
    collected_pdf = next((r for r in refs if r["kind"] == "pdf" and r["status"] == "COLLECTED"), None)
    collected_office = next((r for r in refs if r["kind"] == "office" and r["status"] == "COLLECTED"), None)
    base = {k: row[k] for k in ("source_key", "source_version", "effective_date", "kind", "annex_key",
                               "name", "law", "pointer")}
    base.update(sources=refs, original=original)
    if row["name"] == "삭제":
        return base | outcome("REVIEW", "DELETED", "DELETED_APPENDIX")
    if not collected_pdf and not collected_office:
        return base | outcome("SOURCE_MISSING", "SOURCE_UNAVAILABLE", "NO_VERIFIED_OFFICIAL_BYTES")
    if not collected_pdf:
        return base | outcome("REVIEW", "OFFICE_ONLY", "NO_VERIFIED_PDF")
    with closing(sqlite3.connect(db_path)) as db:
        try:
            pdf_raw = get_blob(db, collected_pdf)
            office_raw = get_blob(db, collected_office) if collected_office else None
        except ValueError:
            return base | outcome("FAIL", "SOURCE_INTEGRITY", "HASH_MISMATCH", original=None)
    try:
        _, pages, traits = inspect_pdf(pdf_raw)
    except (pymupdf.FileDataError, RuntimeError, ValueError):
        return base | outcome("REVIEW", "PDF_UNREADABLE", "PDF_PARSER_FAILURE")
    base.update(pages=pages, traits=sorted(traits))
    if not pages:
        return base | outcome("REVIEW", "PDF_UNREADABLE", "PDF_PARSER_FAILURE")
    if not collected_office:
        return base | outcome("REVIEW", "PDF_ONLY", "NO_VERIFIED_OFFICE")
    sample = proven_sample(row, refs, pdf_raw, evidence)
    if sample:
        return base | sample
    for trait, table_type, reason in (
        ("SCAN_OR_NO_TEXT", "SCANNED", "SCAN_NO_INDEPENDENT_TEXT"),
        ("GRAPHIC", "GRAPHIC", "GRAPHIC_RELATION_UNPROVEN"),
        ("VECTOR_GRAPHIC", "GRAPHIC", "GRAPHIC_RELATION_UNPROVEN"),
        ("FORM_FIELDS", "FORM_FIELDS", "FORM_FIELDS_UNSUPPORTED"),
    ):
        if trait in traits:
            return base | outcome("REVIEW", table_type, reason)
    if collected_office["format"] == "HWPX":
        try:
            with ZipFile(BytesIO(office_raw)) as package:
                sections = [n for n in package.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)]
                if sections != ["Contents/section0.xml"]:
                    return base | outcome("REVIEW", "MULTIPAGE", "OFFICE_SECTIONS_UNPROVEN")
        except BadZipFile:
            return base | outcome("REVIEW", "OFFICE_UNREADABLE", "OFFICE_PARSER_FAILURE")
    with TemporaryDirectory(dir=db_path.parent) as temp:
        file = Path(temp) / (collected_office["sha"] + "." + collected_office["format"].lower())
        file.write_bytes(office_raw)
        document, fallback = inspect_source(
            collected_pdf, lambda: extract_office_document(file, collected_office["format"], hwp_tools))
    if fallback:
        return base | outcome("REVIEW", "OFFICE_UNREADABLE", "OFFICE_PARSER_FAILURE")
    if len(row["files"].get("pdf", [])) != 1 or len(row["files"].get("office", [])) != 1:
        return base | outcome("REVIEW", "MULTIPLE_ORIGINALS", "SOURCE_PAIR_AMBIGUOUS")

    def compare():
        with pdfplumber.open(BytesIO(pdf_raw)) as pdf:
            return compare_document(row, pdf, *document)
    result, fallback = inspect_source(collected_pdf, compare)
    if fallback:
        return base | outcome("REVIEW", "PDF_UNREADABLE", "PDF_LAYOUT_FAILURE")
    return base | result


def dump(path, obj):
    data = json.dumps(obj, ensure_ascii=False, indent=2)
    part = path.with_suffix(path.suffix + ".part")
    part.write_text(data + "\n", encoding="utf-8", newline="\n")
    part.replace(path)


def record_map(db):
    return {seq: dict(zip(("status", "detail", "format", "sha", "size"), detail, strict=True))
            for seq, *detail in db.execute("SELECT seq,status,detail,format,sha,size FROM files")}


def result_path(dest, annex, records, evidence_tag):
    seqs = [official_sequence(f["url"]) for kind in ("pdf", "office")
            for f in annex["files"].get(kind, []) if f["url"]]
    data = [key(annex), evidence_tag, [(seq, records.get(seq)) for seq in seqs]]
    return dest / (sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() + ".json")


def wait_for_validation(args, annexes, stage5):
    expected = targets(annexes)
    dest = args.cache.parent / "decisions"
    dest.mkdir(exist_ok=True)
    evidence_tag = sha256(
        Path(__file__).read_bytes() + Path(__file__).with_name("verify_law_table_samples.py").read_bytes()
        + (args.stage5.read_bytes() if args.stage5 else b"")
    ).hexdigest()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        while True:
            with closing(sqlite3.connect(args.cache)) as db:
                records = record_map(db)
            ready = []
            for annex in annexes:
                seqs = [official_sequence(f["url"]) for kind in ("pdf", "office")
                        for f in annex["files"].get(kind, []) if f["url"]]
                if args.watch and not all(seq in records for seq in seqs):
                    continue
                path = result_path(dest, annex, records, evidence_tag)
                if not path.exists():
                    subset = {seq: records[seq] for seq in seqs if seq in records}
                    ready.append((annex, path, subset))
            results = [(path, pool.submit(inspect_annex, args.cache, annex, subset, args.hwp_tools, stage5.get(key(annex))))
                       for annex, path, subset in ready]
            for path, future in results:
                dump(path, future.result())
            if ready:
                print(f"검증 완료 {len(ready)}건, 파일 상태 {len(records)}/{len(expected)}", flush=True)
            if not args.watch or len(records) == len(expected):
                return [json.loads(result_path(dest, a, records, evidence_tag).read_bytes()) for a in annexes]
            time.sleep(5)


CSS = """
:root { color-scheme: light; font-family: system-ui, "Malgun Gothic", sans-serif;
  color: #172635; background: #f3f6f8; line-height: 1.55; }
body { margin: 0; }
main { width: min(100% - 2rem, 72rem); margin: 2rem auto 4rem; }
h1 { font-size: clamp(1.5rem, 1rem + 2vw, 2.4rem); line-height: 1.24; margin: .35rem 0 .8rem; }
h2 { line-height: 1.35; }
a { color: #115681; text-underline-offset: .22em; }
nav { display: flex; gap: .6rem 1rem; flex-wrap: wrap; }
.context, .notes { white-space: pre-line; }
.grid { overflow: auto; background: white; border: 1px solid #b8cbd8; border-radius: .35rem; }
table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; vertical-align: top; border: 1px solid #b8cbd8;
  padding: .55rem .65rem; overflow-wrap: anywhere; white-space: pre-wrap; }
th { background: #e5eef3; }
.cards { display: grid; gap: .8rem; }
article { background: white; border: 1px solid #b8cbd8; border-radius: .4rem; padding: 1rem; min-width: 0; }
article h2 { font-size: 1.05rem; margin: 0 0 .45rem; }
dl { margin: 0; }
dt { font-weight: 650; margin-top: .65rem; }
dd { margin: .15rem 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.scope { display: block; font-size: .8rem; color: #4c6275; }
.muted { color: #4c6275; }
.catalog { padding-left: 1.5rem; }
.catalog li { padding: .55rem 0; border-bottom: 1px solid #c6d5de; overflow-wrap: anywhere; }
@media (max-width: 35rem) { main { margin-top: 1rem; } nav { gap: .35rem .85rem; } }
"""


def link(href, text):
    return f'<a href="{escape(href, quote=True)}">{escape(text)}</a>'


def page(title, body, style):
    return ('<!doctype html>\n<html lang="ko"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'self\'; '
            'script-src \'none\'; base-uri \'none\'; form-action \'none\'">'
            f'<title>{escape(title)}</title><link rel="stylesheet" href="{style}">'
            f'<main>{body}</main></html>\n')


def render_table(table):
    if "parts" in table:
        return "".join('<p class="context">' + escape(part["context"]) + "</p>" + render_table(part)
                       for part in table["parts"])
    depth = table.get("header_rows", 1)
    cells = table["cells"]
    groups = []
    for row in range(table["rows"]):
        tag = "th" if row < depth else "td"
        scope = ' scope="col"' if row < depth else ""
        content = "".join(
            f'<{tag} rowspan="{c["row_span"]}" colspan="{c["col_span"]}"'
            f'{scope}>{escape(c["text_raw"])}</{tag}>'
            for c in cells if c["row"] == row
        )
        groups.append(f"<tr>{content}</tr>")
    return '<div class="grid" tabindex="0"><table><thead>' + "".join(groups[:depth]) + "</thead><tbody>" + "".join(groups[depth:]) + "</tbody></table></div>"


def render_cards(table):
    if "parts" in table:
        return "".join('<p class="context">' + escape(part["context"]) + "</p>" + render_cards(part)
                       for part in table["parts"])
    depth = table.get("header_rows", 1)
    paths = table.get("header_paths")
    headers = (dict(enumerate(" › ".join(path) for path in paths)) if paths else
               {c["col"]: c["text_raw"] for c in table["cells"] if c["row"] == 0})
    cards = []
    for row in range(depth, table["rows"]):
        contents = []
        for c in table["cells"]:
            if c["row"] < depth or not c["row"] <= row < c["row"] + c["row_span"]:
                continue
            fields = [headers[col] for col in range(c["col"], c["col"] + c["col_span"])]
            scope = (f'<small class="scope">데이터 {c["row"]}~{c["row"] + c["row_span"] - 1}행에 적용</small>'
                     if c["row_span"] > 1 else "")
            contents.append(f'<dt>{escape(" · ".join(fields))}</dt><dd>{escape(c["text_raw"])}{scope}</dd>')
        cards.append(f'<article><h2>데이터 {row}행</h2><dl>{"".join(contents)}</dl></article>')
    return f'<section class="cards" aria-label="표의 행별 보기">{"".join(cards)}</section>'


STATUS_KO = {"PASS": "구조화 검증 완료", "REVIEW": "공식 원본 보기", "FAIL": "불일치 · 공식 원본",
             "SOURCE_MISSING": "원본 미확보 · 공식 링크"}
TYPE_KO = {
    "REGULAR": "일반 표", "REGULAR_WITH_NOTES": "비고가 있는 일반 표", "MERGED": "병합 표",
    "MULTILEVEL_HEADER": "다단 헤더", "MULTIPAGE": "여러 페이지", "GRAPHIC": "이미지·도면·사선",
    "SCANNED": "스캔 또는 문자 없음", "NO_GRID": "표 경계 없음", "MULTIPLE_TABLES": "복수·중첩 표",
    "IRREGULAR": "표 경계 불규칙", "DELETED": "삭제 별표", "MULTIPLE_ORIGINALS": "원본 복수",
    "OFFICE_ONLY": "편집 원본만 확보", "PDF_ONLY": "PDF만 확보", "PDF_UNREADABLE": "PDF 추출 실패",
    "OFFICE_UNREADABLE": "편집 원본 추출 실패", "SOURCE_UNAVAILABLE": "수신 불가",
    "SOURCE_INTEGRITY": "무결성 오류", "FORM_FIELDS": "입력 서식",
}


def render_output(output, results, stats):
    output.mkdir()
    (output / "styles.css").write_text(CSS, encoding="utf-8", newline="\n")
    listing = []
    catalog = []
    for item in results:
        details = {k: v for k, v in item.items() if k != "table"}
        original = item["original"]
        original_url = original["url"] if original else next((r["url"] for r in item["sources"] if r["url"]), "")
        links = []
        if item["status"] == "PASS":
            tag = sha256("/".join(key(item)).encode()).hexdigest()[:20]
            target = output / "tables" / tag
            target.mkdir(parents=True)
            files = {kind: f"tables/{tag}/{name}" for kind, name in (
                ("json", "table.json"), ("html", "table.html"), ("cards", "cards.html"))}
            details["outputs"] = files
            table = item["table"]
            dump(target / "table.json", {"schema_version": "2.0", **details, "table": table})
            title = item["name"]
            context = escape(table["context"] or "")
            notes = "".join(f'<p class="notes">{escape(n["text_raw"])}</p>' for n in table["footnotes"])
            after = table.get("after_table")
            if after:
                notes += f'<p class="context">{escape(after["text_raw"])}</p>'
            outline = (f'<p class="muted">{escape(item["law"])}</p><h1>{escape(title)}</h1><nav>'
                       + " ".join((link("../../index.html", "전체 별표"), link("table.json", "JSON"),
                                   link("table.html", "표"), link("cards.html", "모바일 행 카드"),
                                   link(original_url, "공식 원본")))
                       + f'</nav><p class="context">{context}</p>')
            for path, content in (("table.html", render_table(table)), ("cards.html", render_cards(table))):
                (target / path).write_text(page(title, outline + content + notes, "../../styles.css"),
                                          encoding="utf-8", newline="\n")
            links.extend((link(files["json"], "JSON"), link(files["html"], "HTML 표"), link(files["cards"], "행 카드")))
        if original_url:
            links.append(link(original_url, "공식 원본" if original and original["status"] == "COLLECTED" else "공식 링크"))
        listing.append(f'<li><strong>{escape(item["name"])}</strong> · {escape(item["law"])}<br>'
                       f'<span class="muted">{STATUS_KO[item["status"]]} · {TYPE_KO[item["type"]]}</span>'
                       f'<nav>{" ".join(links)}</nav></li>')
        catalog.append(details)
    counts = stats["status"]
    body = (f'<h1>법령 별표 검증 결과</h1><p>공식 자료 {stats["total"]:,}건 중 '
            f'구조화 {counts.get("PASS", 0):,}건</p><nav>{link("catalog.json", "전체 판정 JSON")} '
            f'{link("summary.json", "유형별 집계")}</nav><ol class="catalog">{"".join(listing)}</ol>')
    (output / "index.html").write_text(page("법령 별표 검증 결과", body, "styles.css"),
                                       encoding="utf-8", newline="\n")
    dump(output / "catalog.json", {"schema_version": "2.0", "items": catalog})
    dump(output / "summary.json", stats)


def summarize(results, expected, cache, input_sha):
    stats = {"total": len(results), "batch_sha256": input_sha,
             "status": dict(Counter(r["status"] for r in results)),
             "kind": {}, "type": {}, "reasons": {}, "traits": dict(Counter(t for r in results for t in r.get("traits", [])))}
    for field in ("kind", "type"):
        for label in sorted({r[field] for r in results}):
            stats[field][label] = dict(Counter(r["status"] for r in results if r[field] == label))
    stats["reasons"] = dict(Counter(r["reason"] for r in results if r["status"] != "PASS"))
    stats["annex_only_reasons"] = dict(Counter(r["reason"] for r in results if r["kind"] == "별표" and r["status"] != "PASS"))
    stats["fallback"] = dict(Counter(
        (r["original"]["kind"] if r["original"]["status"] == "COLLECTED" else "official_link_only")
        if r["original"] else "no_original" for r in results if r["status"] != "PASS"))
    with closing(sqlite3.connect(cache)) as db:
        files = record_map(db)
        searched = {official_sequence(url) for kind, url in expected}
        stats["files"] = dict(Counter(files.get(seq, {}).get("status", "NOT_FETCHED") for seq in searched))
        stats["received_bytes"] = db.execute("SELECT COALESCE(SUM(received),0) FROM files").fetchone()[0]
        stats["unique_cached_bytes"] = db.execute("SELECT COALESCE(SUM(length(content)),0) FROM blobs").fetchone()[0]
    return stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--batch", type=Path, required=True)
    p.add_argument("--inventory", type=Path, required=True)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--hwp-tools", type=Path, required=True)
    p.add_argument("--stage5", type=Path)
    p.add_argument("--workers", type=int, choices=range(1, 13), default=6)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--watch", action="store_true")
    args = p.parse_args()
    if args.output.exists():
        p.error("새 출력 디렉터리를 지정하세요.")
    annexes = load_annexes(args.batch, args.inventory)
    stage5 = {}
    if args.stage5:
        reference = json.loads(args.stage5.read_bytes())
        for row in reference["samples"]:
            if row["status"] == "PASS":
                stage5[(row["source_key"], row["source_version"], "별표", row["annex_key"])] = row
    results = wait_for_validation(args, annexes, stage5)
    if [key(r) for r in results] != [key(a) for a in annexes]:
        raise ValueError("별표 판정 목록이 입력 전체와 다릅니다.")
    stats = summarize(results, targets(annexes), args.cache, sha256(args.batch.read_bytes()).hexdigest())
    render_output(args.output, results, stats)
    print(json.dumps(stats["status"], ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
