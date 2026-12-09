"""고정 배치와 법제처 인증 응답을 비교하고 식별 메타데이터만 Actions 요약에 기록한다."""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

KST = timezone(timedelta(hours=9))
TODAY = datetime.now(KST).strftime("%Y%m%d")
# 공식 현행 페이지에서 확인한 후속 규정. 기존 등록 ID와의 연결은 별도 판정한다.
SUCCESSOR = {"71484": "97304"}


class AuditError(Exception):
    pass


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(target, parameter, value, *, raw_response=False):
    query = urllib.parse.urlencode({"OC": os.environ["LAW_API_KEY"], "type": "JSON",
                                   "target": target, parameter: value})
    url = "https://www.law.go.kr/DRF/lawService.do?" + query
    opener = urllib.request.build_opener(RejectRedirect())
    for attempt in range(2):
        time.sleep(0.35 if attempt == 0 else 2)
        try:
            with opener.open(url, timeout=12) as response:
                body = response.read()
            parsed = json.loads(body)
            return (parsed, body) if raw_response else parsed
        except urllib.error.HTTPError as exc:
            reason = "HTTP " + str(exc.code)
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except (OSError, UnicodeError, ValueError):
            reason = "통신 또는 JSON 오류"
    raise AuditError(reason)


def fields(raw, target):
    if target == "admrul":
        info = raw.get("AdmRulService", {}).get("행정규칙기본정보", {})
        keys = ("행정규칙ID", "행정규칙일련번호", "시행일자", "행정규칙명")
        flag = str(info.get("현행여부", ""))
        if flag not in ("Y", "N"):
            raise AuditError("현행여부 미확인")
    else:
        info = raw.get("LawService", {}).get("자치법규기본정보", {})
        keys = ("자치법규ID", "자치법규일련번호", "시행일자", "자치법규명")
        flag = "—"
    stable, serial, day, name = (str(info.get(k, "")) for k in keys)
    if not stable.isdigit() or not serial.isdigit() or not re.fullmatch(r"\d{8}", day) or not name:
        raise AuditError("ID·일련번호·시행일·제목 미확인")
    try:
        datetime.strptime(day, "%Y%m%d")
    except ValueError:
        raise AuditError("시행일 형식 오류") from None
    return stable, serial, day, re.sub(r"[\s·ㆍ()\[\]{}]", "", name), flag


def lookup(target, param, value):
    try:
        return fields(fetch(target, param, value), target), ""
    except AuditError as exc:
        return None, str(exc)
    except (TypeError, AttributeError):
        return None, "원천 응답 형식 오류"


def is_current(row, stable, name):
    return row and row[0] == stable and row[3] == name and row[2] <= TODAY and row[4] != "N"


def display(row, error):
    return " / ".join([row[0], row[1], row[2], row[4]]) if row else error


def main():
    if not os.environ.get("LAW_API_KEY"):
        raise SystemExit("기존 인증 설정 없음")
    data = json.loads(Path("laws_data.json").read_bytes())["data"]
    sources = [(r, "admrul" if "AdmRulService" in r["raw_data"] else "ordin")
               for r in data if "AdmRulService" in r["raw_data"] or "LawService" in r["raw_data"]]
    if len(sources) != 35 or sum(target == "admrul" for _, target in sources) != 34:
        raise SystemExit("대상 목록 불일치")
    passed = changed = 0
    table = ["| 등록명 | 고정 조회 (ID / 버전 / 시행일 / 현행) | 등록 고유 ID 조회 | 후속 ID 조회 | 판정 |",
             "|---|---|---|---|---|"]
    for record, target in sources:
        stable, serial, day, name, _ = fields(record["raw_data"], target)
        pinned, err1 = lookup(target, "ID" if target == "admrul" else "MST", serial)
        current, err2 = lookup(target, "LID" if target == "admrul" else "ID", stable)
        latter = "—"
        pinned_matches = pinned and pinned[:4] == (stable, serial, day, name)
        success = pinned_matches and is_current(current, stable, name)
        if stable in SUCCESSOR:
            next_id = SUCCESSOR[stable]
            next_row, err3 = lookup(target, "LID", next_id)
            latter = display(next_row, err3)
            if is_current(next_row, next_id, name):
                success = False
                result = "후속 고유 ID 등록 필요"
            else:
                success = False
                result = "후속 고유 ID 확인 필요"
        elif success:
            result = "동일" if current[1:3] == (serial, day) else "현행 버전 변경"
            changed += result == "현행 버전 변경"
        else:
            result = "원천 확인 실패"
        passed += bool(success)
        table.append("| " + " | ".join((record["title"], display(pinned, err1), display(current, err2),
                                         latter, result)) + " |")
    summary = ["## 법령 원천 1단계 현행 대조", "", "KST 기준일 " + TODAY,
               f"등록 키 기준 통과 {passed}/35 · 통과 중 버전 변경 {changed} · 보류 {35-passed}", "", *table]
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        out.write("\n".join(summary) + "\n")
    return 0 if passed == 35 else 1


def capture(output_dir):
    expected_versions = {"97304": "2100000279760", "84556": "2100000288280"}
    baseline = json.loads(Path("laws_data.json").read_bytes())["data"]
    rule_names = {}
    for row in baseline:
        if "AdmRulService" in row["raw_data"]:
            stable, _, _, name, _ = fields(row["raw_data"], "admrul")
            rule_names[SUCCESSOR.get(stable, stable)] = name

    payloads = {}
    secret = os.environ["LAW_API_KEY"]
    for stable, serial in expected_versions.items():
        data, body = fetch("admrul", "LID", stable, raw_response=True)
        result = fields(data, "admrul")
        if not is_current(result, stable, rule_names[stable]) or result[1] != serial:
            raise AuditError("인증 원문의 현행 상태·제목·일련번호 재확인 필요")
        if any(value.encode() in body for value in (secret, urllib.parse.quote_plus(secret))):
            raise AuditError("인증 값이 포함된 응답 반출 차단")
        payloads[serial] = body

    directory = Path(output_dir)
    directory.mkdir(exist_ok=False)
    for serial, payload in payloads.items():
        (directory / (serial + ".json")).write_bytes(payload)


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 3 and sys.argv[1] == "--capture":
        try:
            capture(sys.argv[2])
        except (AuditError, KeyError, TypeError, AttributeError, OSError, ValueError):
            raise SystemExit("현행 원문 2건 검증 실패") from None
    else:
        raise SystemExit(main())
