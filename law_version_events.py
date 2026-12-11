"""Compare fixed V2 source snapshots and emit local, deterministic version events."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urljoin
import json
import re

from collect_law_attachments import official_sequence

KST = timezone(timedelta(hours=9))
SCHEMA_VERSION = "2.0"
NORMALIZATION_VERSION = "1"
WRAPPERS = {
    "법령": ("law", "기본정보", "법령ID", "법령키", "법령명_한글"),
    "Law": ("law", "기본정보", "법령ID", "법령키", "법령명_한글"),
    "AdmRulService": ("admrul", "행정규칙기본정보", "행정규칙ID", "행정규칙일련번호", "행정규칙명"),
    "LawService": ("ordin", "자치법규기본정보", "자치법규ID", "자치법규일련번호", "자치법규명"),
    "OrdinService": ("ordin", "자치법규기본정보", "자치법규ID", "자치법규일련번호", "자치법규명"),
}
REPEAL_CODES = {"300204"}
ARTICLE_START = re.compile(r"^\s*제\s*(\d+)\s*조(?:의\s*(\d+))?(?!의)")
RAW_IGNORE = {"조문키", "조문변경여부", "조문이동이전", "조문이동이후"}
APPENDIX_ID = {"별표키", "별표구분", "별표번호", "별표가지번호"}
APPENDIX_FILES = {"별표서식파일링크", "별표서식PDF파일링크", "별표서식이미지파일링크"}
APPENDIX_FILENAMES = {"별표PDF파일명", "별표HWP파일명", "별표이미지파일명"}


def dump(path, obj):
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def many(value):
    return value if isinstance(value, list) else [value] if value not in (None, "") else []


def norm(value):
    """Ignore JSON key order and CRLF only. Preserve internal whitespace and array order."""
    if isinstance(value, dict):
        return {key: norm(v) for key, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [norm(v) for v in value]
    return value.replace("\r\n", "\n").replace("\r", "\n") if isinstance(value, str) else value


def digest(value):
    return sha256(json.dumps(norm(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def iso_date(value):
    value = str(value)
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return date.fromisoformat(value)


def raw_info(raw):
    wrappers = [k for k in WRAPPERS if k in raw]
    if len(wrappers) != 1:
        raise ValueError("알 수 없거나 중복된 원천 응답")
    wrapper = wrappers[0]
    domain, info_key, id_key, version_key, title_key = WRAPPERS[wrapper]
    root = raw[wrapper]
    info = root.get(info_key) or (root.get("기본정보") if domain == "ordin" else None)
    if not isinstance(info, dict):
        raise ValueError("원천 기본정보 누락")
    ident, version = str(info.get(id_key, "")), str(root.get(version_key, info.get(version_key, "")))
    if not ident.isascii() or not ident.isdecimal() or not version.isascii() or not version.isdecimal():
        raise ValueError("원천 식별자 누락")
    title = info[title_key]
    change = info.get("제개정구분명") or info.get("제개정구분") or info.get("제개정정보")
    code = str(info.get("제개정구분코드", ""))
    repeal = code in REPEAL_CODES or change in ("폐지", "폐지법령")
    section = {"law": "법령", "admrul": "행정규칙", "ordin": "자치법규"}[domain]
    return root, info, {
        "source_key": f"{domain}:{ident}", "version": version, "title": title, "domain": domain,
        "effective_date": iso_date(info["시행일자"]).isoformat(), "current_flag": info.get("현행여부"),
        "repeal": repeal, "change_label": change,
        "official_url": f"https://www.law.go.kr/{section}/{quote(title, safe='')}",
    }


def version_states(versions, as_of):
    """Classify a single registered lineage using captured current or confirmed notice evidence."""
    due = [v for v in versions if iso_date(v["effective_date"]) <= as_of and v["evidence"] in (
        "CURRENT_SNAPSHOT", "CONFIRMED_NOTICE"
    ) and (v["repeal"] or v["current_flag"] != "N" or v["evidence"] == "CONFIRMED_NOTICE")]
    winners = []
    if due:
        latest = max(v["effective_date"] for v in due)
        winners = [v for v in due if v["effective_date"] == latest]
        if len(winners) > 1:
            priority = [v for v in winners if v["evidence"] == "CURRENT_SNAPSHOT" and v["current_flag"] != "N"]
            winners = priority if len(priority) == 1 else winners
    results = []
    for v in versions:
        effective = iso_date(v["effective_date"])
        if effective > as_of:
            status = "UPCOMING" if v["evidence"] in ("CURRENT_SNAPSHOT", "CONFIRMED_NOTICE", "OFFICIAL_NOT_YET_CURRENT") else "UNVERIFIED"
        elif v["repeal"] and v["evidence"] in ("CURRENT_SNAPSHOT", "CONFIRMED_NOTICE"):
            status = "REPEALED"
        elif v in winners:
            status = "CURRENT" if len(winners) == 1 else "UNVERIFIED"
        elif v["current_flag"] == "N" or v["evidence"] == "HISTORICAL_RECORD" or (
            v in due and winners and v["effective_date"] < winners[0]["effective_date"]
        ):
            status = "HISTORICAL"
        else:
            status = "UNVERIFIED"
        results.append(v | {"status": status})
    return results


def label(number, sub_number=None):
    return str(int(number)) + ("." + str(int(sub_number)) if sub_number and int(sub_number) else "")


def article_number(text):
    match = ARTICLE_START.match(text) if isinstance(text, str) else None
    return label(*match.groups()) if match else None


def move_number(code):
    if isinstance(code, str) and re.fullmatch(r"\d{6}", code) and int(code[:4]):
        return label(code[:4], code[4:])
    return None


def legal_nodes(root, domain):
    nodes, moves = {}, {}
    def add(path, value):
        if path in nodes:
            raise ValueError(f"조문 위치 중복 {path}")
        nodes[path] = value

    if domain == "admrul":
        text = many(root.get("조문내용"))
        if root["행정규칙기본정보"].get("조문형식여부") != "Y":
            if text:
                add(("body",), text)
            return nodes, moves
        labels = [article_number(t) for t in text]
        known = [n for n in labels if n is not None]
        if not known or len(known) != len(set(known)):
            if text:
                add(("body",), text)
            return nodes, moves
        additional = []
        preceding = None
        for num, block in zip(labels, text, strict=True):
            if num is not None:
                add(("article", num), {"text": block})
                preceding = num
            else:
                additional.append({"after_article": preceding, "text": block})
        if additional:
            add(("body",), additional)
        return nodes, moves

    def walk(node, path, depth):
        children = ["항", "호", "목"]
        value = {k: v for k, v in node.items() if k not in (*children, *RAW_IGNORE)}
        if depth == 0 and "조내용" in value:
            value["조문내용"] = value.pop("조내용")
            value["조문제목"] = value.pop("조제목", "")
        add(path, value)
        for level, child in enumerate(children[depth:], depth):
            for idx, part in enumerate(many(node.get(child)), 1):
                key = part.get(child + "번호")
                if child == "항" and not key:
                    # Unnumbered containers group the subparagraphs of this article.
                    branch = path
                    remainder = {k: v for k, v in part.items() if k not in children}
                    if remainder:
                        add(path + ("항", f"@{idx}"), remainder)
                    for sub in many(part.get("호")):
                        walk(sub, branch + ("호", str(sub["호번호"])), 2)
                    continue
                key = str(key) if key else f"@{idx}"
                walk(part, path + (child, key), level + 1)

    container = root.get("조문") or {}
    headings = Counter()
    for idx, node in enumerate(many(container.get("조문단위", container.get("조"))), 1):
        if node.get("조문여부") == "전문" or not node.get("조문번호"):
            title_key = str(node.get("조문키") or node.get("조문번호") or f"@{idx}")
            headings[title_key] += 1
            add(("heading", title_key, str(headings[title_key])), {k: v for k, v in node.items() if k not in RAW_IGNORE})
            continue
        if domain == "ordin" and isinstance(node["조문번호"], list):
            aliases = {move_number(n) for n in node["조문번호"]}
            number = article_number(node.get("조내용"))
            if not number or aliases != {number}:
                raise ValueError("자치법규 조문번호와 원문 제목이 일치하지 않습니다.")
        else:
            number = label(node["조문번호"], node.get("조문가지번호"))
        walk(node, ("article", number), 0)
        old = move_number(node.get("조문이동이전"))
        if old and old != number:
            moves[number] = old
    return nodes, moves


def canonical_attachment(raw):
    if not isinstance(raw, str) or not raw:
        return raw
    url = urljoin("https://www.law.go.kr", raw)
    try:
        return "https://www.law.go.kr/LSW/flDownload.do?flSeq=" + official_sequence(url)
    except ValueError:
        return raw


def appendix_index(root):
    indexed = {}
    for row in many((root.get("별표") or {}).get("별표단위")):
        key = (str(row["별표구분"]), str(row["별표키"]))
        if key in indexed:
            raise ValueError(f"별표 키 중복 {key}")
        item = {k: v for k, v in row.items() if k not in APPENDIX_ID | APPENDIX_FILENAMES | APPENDIX_FILES}
        links = {field: [canonical_attachment(u) for u in many(row.get(field))] for field in sorted(APPENDIX_FILES)}
        indexed[key] = {"content": item, "links": links,
                        "title": row.get("별표제목") or row.get("별표제목문자열")}
    return indexed


def load_document(legacy_id, raw, evidence, archive=None):
    root, info, fields = raw_info(raw)
    nodes, moves = legal_nodes(root, fields["domain"])
    fields.update(legacy_id=legacy_id, evidence=evidence, normalized_source_sha256=digest(raw))
    if archive is not None:
        fields["archive"] = archive
    metadata = {k: v for k, v in info.items() if k not in {
        "시행일자", "현행여부", "생성일자", "법령ID", "행정규칙ID", "행정규칙일련번호",
        "자치법규ID", "자치법규일련번호", "법령명_한글", "행정규칙명", "자치법규명",
    }}
    return {"version": fields, "nodes": nodes, "moves": moves, "appendices": appendix_index(root),
            "metadata": metadata, "transitions": root.get("부칙"), "other_attachments": root.get("첨부파일")}


def read_snapshot(path, registry, exact=True):
    raw = path.read_bytes()
    data = json.loads(raw)
    stamp = datetime.fromisoformat(data["metadata"]["latestVersion"])
    if stamp.tzinfo is None:
        raise ValueError("배치 시간대 누락")
    docs = {}
    for row in data["data"]:
        old_key = str(row["id"])
        if old_key not in registry or old_key in docs:
            raise ValueError(f"미등록 또는 중복 소비자 키 {old_key}")
        src = load_document(old_key, row["raw_data"], "CURRENT_SNAPSHOT")
        v = src["version"]
        item = registry[old_key]
        if v["source_key"] not in (item["source_key"], item.get("previous_source_key")):
            raise ValueError(f"등록 원천과 불일치 {old_key}")
        for field, expected in {"source_key": v["source_key"], "source_version": v["version"],
                                "effective_date": v["effective_date"]}.items():
            if field in row and row[field] != expected:
                raise ValueError(f"{old_key}의 저장된 {field} 불일치")
        docs[old_key] = src
    if exact and docs.keys() != registry.keys():
        raise ValueError("등록 목록과 고정 배치 구성 불일치")
    return {"as_of": stamp.astimezone(KST).date(), "captured_at": stamp.isoformat(),
            "file_sha256": sha256(raw).hexdigest(), "docs": docs}


def event(kind, old, new, loc, before=None, after=None, **detail):
    selected = new or old
    fields = ("source_key", "version", "effective_date", "normalized_source_sha256")
    return {"change_type": kind, "legacy_id": selected["legacy_id"], "source_key": selected["source_key"],
            "law_name": selected["title"], "official_url": selected["official_url"], "location": loc,
            "before_version": {k: old[k] for k in fields} if old else None,
            "after_version": {k: new[k] for k in fields} if new else None,
            "before": before, "after": after, **detail}


def evidence(value):
    return {"sha256": digest(value)} if value is not None else None


def moved_content(branch):
    parts = []
    for place, value in branch:
        if not place:
            value = {k: v for k, v in value.items() if k not in {"조문번호", "조문가지번호"}}
            for field in ("조문내용", "text"):
                if isinstance(value.get(field), str):
                    value[field] = ARTICLE_START.sub("", value[field], count=1)
        parts.append((place, value))
    return parts


def node_events(before, after):
    old, new = before["nodes"], after["nodes"]
    vb, va = before["version"], after["version"]
    removed = old.keys() - new.keys()
    added = new.keys() - old.keys()
    target_counts = Counter(num for num in after["moves"].values())
    moved = {("article", prev): ("article", nxt) for nxt, prev in after["moves"].items()
             if target_counts[prev] == 1 and ("article", prev) in removed and ("article", nxt) in added}
    events = []
    for fr, to in sorted(moved.items()):
        before_branch = [(p[2:], v) for p, v in sorted(old.items()) if p[:2] == fr]
        after_branch = [(p[2:], v) for p, v in sorted(new.items()) if p[:2] == to]
        events.append(event("ARTICLE_MOVED", vb, va, {"from": list(fr), "to": list(to)},
                            evidence(before_branch), evidence(after_branch), match="OFFICIAL_MOVE_REFERENCE",
                            content_changed=digest(moved_content(before_branch)) != digest(moved_content(after_branch))))
        removed = {p for p in removed if p[:2] != fr}
        added = {p for p in added if p[:2] != to}
    for path in sorted(removed | added | (old.keys() & new.keys())):
        a, b = old.get(path), new.get(path)
        if a is not None and b is not None and digest(a) == digest(b):
            continue
        prefix = {"article": "ARTICLE" if len(path) == 2 else "PROVISION",
                  "heading": "BODY_HEADING", "body": "BODY"}[path[0]]
        suffix = "REMOVED" if path in removed else "ADDED" if path in added else "CHANGED"
        events.append(event(prefix + "_" + suffix, vb, va, {"path": list(path)}, evidence(a), evidence(b)))
    parents = [{}, {}]
    for tree, index in zip((old, new), parents, strict=True):
        for path in tree:
            parent = path[:-2] if path[0] == "article" else ()
            index.setdefault(parent, []).append(path)
    for parent in sorted(parents[0].keys() & parents[1].keys()):
        left, right = parents[0][parent], parents[1][parent]
        if left != right and set(left) == set(right):
            events.append(event("PROVISION_ORDER_CHANGED" if parent else "BODY_ORDER_CHANGED", vb, va,
                                {"path": list(parent)}, left, right))
    return events


def appendix_events(before, after):
    va, vb = before["version"], after["version"]
    old, new = before["appendices"], after["appendices"]
    dropped, created = defaultdict(list), defaultdict(list)
    for index, output, keys in ((old, dropped, old.keys() - new.keys()), (new, created, new.keys() - old.keys())):
        for k in keys:
            value = index[k]
            if any(value["links"].values()):
                output[k[0], digest(value)].append(k)
    matched_before, matched_after, events = set(), set(), []
    for fp in sorted(dropped.keys() & created.keys()):
        if len(dropped[fp]) == len(created[fp]) == 1:
            x, y = dropped[fp][0], created[fp][0]
            matched_before.add(x)
            matched_after.add(y)
            events.append(event("APPENDIX_MOVED", va, vb, {"kind": x[0], "from": x[1], "to": y[1]},
                                evidence(old[x]), evidence(new[y]), match="IDENTICAL_CONTENT_AND_OFFICIAL_LINKS"))
    for kind, key in sorted((old.keys() - matched_before) | (new.keys() - matched_after)):
        x, y = old.get((kind, key)), new.get((kind, key))
        if x is not None and y is not None and digest(x) == digest(y):
            continue
        name = "APPENDIX_ADDED" if x is None else "APPENDIX_REMOVED" if y is None else "APPENDIX_CHANGED"
        events.append(event(name, va, vb, {"kind": kind, "appendix_key": key}, evidence(x), evidence(y),
                            before_title=x["title"] if x else None, after_title=y["title"] if y else None,
                            before_links=x["links"] if x else None, after_links=y["links"] if y else None,
                            detail_level="OFFICIAL_APPENDIX"))
    return events


def compare_snapshots(before, after):
    old, new = before["docs"], after["docs"]
    events = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
        va, vb = a["version"] if a else None, b["version"] if b else None
        if a is None or b is None:
            events.append(event("LAW_ADDED" if a is None else "LAW_MISSING", va, vb, {}))
            continue
        if va["title"] != vb["title"]:
            events.append(event("LAW_TITLE_CHANGED", va, vb, {"field": "title"}, va["title"], vb["title"]))
        old_status = version_states([va], before["as_of"])[0]["status"]
        new_status = version_states([vb], after["as_of"])[0]["status"]
        identity = ("source_key", "version", "effective_date")
        if new_status == "REPEALED" and old_status != "REPEALED":
            events.append(event("LAW_REPEALED", va, vb, {}, old_status, new_status))
        elif old_status != new_status or any(va[k] != vb[k] for k in identity):
            events.append(event("EFFECTIVE_VERSION_CHANGED", va, vb, {}, old_status, new_status))
        for k in sorted(a["metadata"].keys() | b["metadata"].keys()):
            x, y = a["metadata"].get(k), b["metadata"].get(k)
            if digest(x) != digest(y):
                events.append(event("SOURCE_METADATA_CHANGED", va, vb, {"field": k}, x, y))
        for k, name in (("transitions", "TRANSITION_RULE_CHANGED"), ("other_attachments", "ATTACHMENT_REFERENCES_CHANGED")):
            if digest(a[k]) != digest(b[k]):
                events.append(event(name, va, vb, {"field": k}, evidence(a[k]), evidence(b[k])))
        events.extend(node_events(a, b))
        events.extend(appendix_events(a, b))
    return events


def same_version_events(before, after):
    events = []
    old, new = before["docs"], after["docs"]
    identity = ("source_key", "version", "effective_date")
    for key in sorted(old.keys() & new.keys()):
        va, vb = old[key]["version"], new[key]["version"]
        if (all(va[field] == vb[field] for field in identity)
                and va["normalized_source_sha256"] != vb["normalized_source_sha256"]):
            events.append(event("SAME_VERSION_CORRECTED", va, vb, {}, va["normalized_source_sha256"],
                                vb["normalized_source_sha256"]))
    return events


def attachment_events(before, after):
    """Compare confirmed URL observations. Failure, missing input and equal bytes are non-events."""
    events = []
    for url in sorted(before.keys() & after.keys()):
        old, new = before[url], after[url]
        if old["status"] == new["status"] == "COLLECTED" and old["sha256"] != new["sha256"]:
            events.append({"change_type": "ATTACHMENT_CHANGED", "official_url": url, "before": old, "after": new,
                           "location": {"flSeq": official_sequence(url)}, "match": "SAME_URL_DIFFERENT_BYTES"})
    return events


def table_events(before, after):
    """Use cell coordinates only when both independent extraction records are PASS."""
    if before.get("appendix_key") != after.get("appendix_key") or before.get("source_key") != after.get("source_key"):
        raise ValueError("표 비교의 원천 또는 별표 키 불일치")
    def verified(r):
        formats = {s["kind"] for s in r.get("sources", [])
                   if s["status"] == "COLLECTED" and re.fullmatch(r"[0-9a-f]{64}", s.get("sha") or "")}
        return r["status"] == "PASS" and r.get("table") and {"pdf", "office"} <= formats
    place = {"appendix_key": before["appendix_key"]}
    a, b = before.get("table"), after.get("table")
    if not verified(before) or not verified(after):
        if digest(before.get("sources", [])) != digest(after.get("sources", [])):
            return [{"change_type": "APPENDIX_CHANGED", "location": place, "detail_level": "OFFICIAL_APPENDIX"}]
        return []
    if "parts" in a or "parts" in b:
        return ([{"change_type": "TABLE_STRUCTURE_CHANGED", "location": place, "before": evidence(a), "after": evidence(b)}]
                if digest(a) != digest(b) else [])
    make_index = lambda tab: {(c["row"], c["col"]): (c["text_raw"], c["row_span"], c["col_span"]) for c in tab["cells"]}
    x, y = make_index(a), make_index(b)
    old_headers = [x[p][0] for p in sorted(x) if p[0] == 0]
    new_headers = [y[p][0] for p in sorted(y) if p[0] == 0]
    events = []
    if old_headers != new_headers and len(set(old_headers)) == len(old_headers) and sorted(old_headers) == sorted(new_headers):
        events.append({"change_type": "TABLE_COLUMN_ORDER_CHANGED", "location": place,
                       "before": old_headers, "after": new_headers})
    elif old_headers != new_headers or x.keys() != y.keys() or (a["rows"], a["cols"]) != (b["rows"], b["cols"]):
        events.append({"change_type": "TABLE_STRUCTURE_CHANGED", "location": place, "before": evidence(a), "after": evidence(b)})
    else:
        for row, col in sorted(x):
            if digest(x[row, col]) != digest(y[row, col]):
                events.append({"change_type": "TABLE_CELL_CHANGED", "location": place | {"row": row, "col": col},
                               "before": x[row, col], "after": y[row, col]})
    notes = lambda t: [(n["text_raw"], n.get("scope")) for n in t["footnotes"]]
    if digest(notes(a)) != digest(notes(b)):
        events.append({"change_type": "TABLE_FOOTNOTE_CHANGED", "location": place,
                       "before": notes(a), "after": notes(b)})
    context = lambda table: (table.get("context"), (table.get("after_table") or {}).get("text_raw"))
    if digest(context(a)) != digest(context(b)):
        events.append({"change_type": "TABLE_CONTEXT_CHANGED", "location": place,
                       "before": context(a), "after": context(b)})
    return events


def material_events(before, after, previous, output, verification):
    events = []
    if not (output / "catalog.json").exists():
        return events
    old_catalog = json.loads((previous / "catalog.json").read_bytes())["items"]
    new_catalog = json.loads((output / "catalog.json").read_bytes())["items"]
    identity = lambda row: (row["source_key"], row["kind"], row["annex_key"])
    earlier = {identity(item): item for item in old_catalog}
    latest = {identity(item): item for item in new_catalog}
    old_docs = {doc["version"]["source_key"]: doc["version"] for doc in before["docs"].values()}
    new_docs = {doc["version"]["source_key"]: doc["version"] for doc in after["docs"].values()}
    for key in sorted(earlier.keys() & latest.keys()):
        a, b = earlier[key], latest[key]
        location = {"kind": key[1], "appendix_key": key[2]}
        states = {"validation_before": a["status"], "validation_after": b["status"]}
        versions = old_docs[key[0]], new_docs[key[0]]
        if a["status"] != b["status"]:
            events.append(event("APPENDIX_VALIDATION_CHANGED", *versions, location,
                                a["status"], b["status"], **states))
        if a["status"] == b["status"] and a.get("outputs") == b.get("outputs") and a["sources"] == b["sources"]:
            if a["status"] != "PASS":
                continue
            if ((previous / a["outputs"]["json"]).read_bytes() ==
                    (output / b["outputs"]["json"]).read_bytes()):
                continue
        def load(item, folder):
            structure = (json.loads((folder / item["outputs"]["json"]).read_bytes())["table"]
                         if item["status"] == "PASS" else None)
            return item | {"appendix_key": key[2], "table": structure}
        for difference in table_events(load(a, previous), load(b, output)):
            changes = dict(difference)
            kind = changes.pop("change_type")
            place = location | changes.pop("location")
            events.append(event(kind, *versions, place, **changes, **states))
    links = json.loads((output / "attachments.json").read_bytes())["attachments"]
    for difference in verification.get("same_url_changes", []):
        sequence = difference["location"]["flSeq"]
        for owner in links[sequence]["owners"]:
            source = owner["source_key"]
            events.append(event("ATTACHMENT_CHANGED", old_docs.get(source), new_docs[source],
                                difference["location"] | {k: v for k, v in owner.items()
                                                          if k not in ("source_key", "source_version")},
                                difference["before"], difference["after"],
                                evidence={"official_url": difference["official_url"], "method": difference["match"]}))
    return events


def integrated_events(events, from_commit, batch_sha, observed_at):
    result = {}
    for row in events:
        payload = row | {"from_commit": from_commit, "to_batch_sha256": batch_sha, "observed_at": observed_at}
        event_id = digest(payload)
        result[event_id] = payload | {"event_id": event_id}
    return {"schema_version": 1, "from_commit": from_commit, "to_batch_sha256": batch_sha,
            "observed_at": observed_at, "events": list(result.values())}


def read_notices(path, registry, as_of):
    by_source = {s: key for key, r in registry.items()
                 for s in (r["source_key"], r.get("previous_source_key")) if s}
    evidence = defaultdict(list)
    if path:
        for notice in json.loads(path.read_bytes()):
            if iso_date(notice["observed_on"]) > as_of:
                continue
            raw = notice["raw_data"]
            _, _, version = raw_info(raw)
            key = by_source[version["source_key"]]
            evidence[key].append(version | {"legacy_id": key, "evidence": "CONFIRMED_NOTICE",
                                            "observed_on": notice["observed_on"],
                                            "normalized_source_sha256": digest(raw)})
    return evidence


def manifest(snapshot, registry, archive_dir=None, notices=None, as_of=None, future_records=None):
    histories = defaultdict(list)
    corrections = defaultdict(list)
    future_records = future_records or {}
    if archive_dir:
        source_ids = {source: key for key, entry in registry.items()
                      for source in (entry["source_key"], entry.get("previous_source_key")) if source}
        for p in sorted(archive_dir.rglob("*.json")):
            payload = p.read_bytes()
            raw = json.loads(payload)
            _, _, fields = raw_info(raw)
            key = source_ids[fields["source_key"]]
            normalized = digest(raw)
            record = fields | {"legacy_id": key, "evidence": "HISTORICAL_RECORD",
                               "normalized_source_sha256": normalized, "archive_file_sha256": sha256(payload).hexdigest(),
                               "archive": p.relative_to(archive_dir.parent).as_posix()}
            if len(p.relative_to(archive_dir).parts) == 4:
                if p.stem != normalized or p.parent.name != fields["version"]:
                    raise ValueError("Same-version archive hash or version mismatch")
                corrections[key].append(record | {"status": "HISTORICAL"})
            else:
                histories[key].append(record)
    as_of = as_of or snapshot["as_of"]
    if as_of < snapshot["as_of"]:
        raise ValueError("관측 배치보다 이른 날짜의 현행 상태를 이 배치로 보증할 수 없습니다.")
    confirmed = read_notices(notices, registry, as_of)
    rows = []
    for key, doc in sorted(snapshot["docs"].items()):
        observed = {}
        for version in [doc["version"], *confirmed[key], *future_records.get(key, []), *histories[key]]:
            identity = version["source_key"], version["version"]
            prior = observed.setdefault(identity, version)
            if prior["effective_date"] != version["effective_date"] or prior["repeal"] != version["repeal"]:
                raise ValueError(f"같은 버전의 상태 근거 충돌: {identity}")
        versions = version_states(list(observed.values()), as_of)
        rows.append({"legacy_id": key, "versions": versions, "node_count": len(doc["nodes"]),
                     "appendix_count": len(doc["appendices"]), "same_version_corrections": corrections[key]})
    return {"schema_version": SCHEMA_VERSION, "normalization_version": NORMALIZATION_VERSION,
            "snapshot_sha256": snapshot["file_sha256"], "as_of_kst": as_of.isoformat(),
            "captured_at": snapshot["captured_at"], "sources": rows}


def read_registry(path):
    records = json.loads(path.read_bytes())
    registry = {str(r["legacy_id"]): r for r in records}
    if len(registry) != len(records):
        raise ValueError("소비자 키 중복")
    return registry


def comparison(before, after, purpose):
    events = compare_snapshots(before, after)
    return {"purpose": purpose, "before_captured_at": before["captured_at"], "after_captured_at": after["captured_at"],
            "before_sha256": before["file_sha256"], "after_sha256": after["file_sha256"], "sources_compared": len(
                before["docs"].keys() & after["docs"].keys()),
            "totals": dict(Counter(e["change_type"] for e in events)), "events": events}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--registry", type=Path, required=True)
    p.add_argument("--before", type=Path, required=True)
    p.add_argument("--after", type=Path, required=True)
    p.add_argument("--corrected", type=Path)
    p.add_argument("--archive", type=Path)
    p.add_argument("--notices", type=Path, help="공식 확인된 예정·폐지 raw_data와 관측일 목록")
    p.add_argument("--as-of-kst", type=iso_date, help="manifest 상태 평가일. 기본값은 배치의 KST 날짜")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    a = p.parse_args()
    registry = read_registry(a.registry)
    before, after = (read_snapshot(x, registry) for x in (a.before, a.after))
    comparisons = [comparison(before, after, "OPERATING_BATCH_COMPARISON")]
    current = after
    if a.corrected:
        current = read_snapshot(a.corrected, registry)
        comparisons.append(comparison(after, current, "WORKTREE_SOURCE_CORRECTION"))
    if (a.output.resolve() == a.manifest.resolve() or not a.output.parent.is_dir()
            or not a.manifest.parent.is_dir() or a.output.exists() or a.manifest.exists()):
        p.error("기존 출력 덮어쓰기 없이 새 출력 파일을 사용하세요.")
    versions = manifest(current, registry, a.archive, a.notices, a.as_of_kst)
    dump(a.output, {"schema_version": SCHEMA_VERSION, "normalization_version": NORMALIZATION_VERSION,
                    "comparisons": comparisons})
    dump(a.manifest, versions)
    print(json.dumps([c["totals"] for c in comparisons], ensure_ascii=False))


if __name__ == "__main__":
    main()
