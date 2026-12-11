# 법령 V2.2 데이터 계약과 운영 절차

## 스냅샷 조회

공식 발행은 `refs/heads/codex/law-v2-published`에서 읽습니다. V2.2 검증은 `refs/heads/codex/law-v22-validation-data`에서 확인할 수 있습니다. 새 데이터를 읽기 전에 Git 커밋 SHA를 고정하고, 그 SHA의 `latest.json`에 담긴 `manifest_sha256`과 `snapshot_id`를 `manifest.json`에 대조합니다. 각 파일은 매니페스트의 `files` 항목에 담긴 `bytes`와 `sha256`을 검증합니다. 불일치가 발생하면 최신 응답을 사용하지 않고 마지막 검증에 성공한 커밋을 계속 사용합니다.

| 경로 | 용도 |
|---|---|
| `laws_data.json`, `laws_txt/` | 기존 소비자 키와 법령명으로 현행 JSON·TXT 조회 |
| `laws_consolidated/` | NotebookLM TXT. 승인 목록 전체 포함을 검사하며 묶음 수를 고정하지 않음 |
| `attachments.json` | 공식 참조, 대체 PDF, 승인 Release, 마지막 SHA 관측과 재검사 대상 |
| `catalog.json`, `tables/` | 기존 판정과 검증된 구조의 JSON·HTML·모바일 행 카드 |
| `material-status.json` | 자료 유형, 원본 확보, 구조 검증, 영구 보존의 별도 분모와 상태 |
| `retained-originals.json` | 실제 다운로드와 SHA 검증을 완료한 승인 묶음의 현행 첨부 멤버 |
| `version-manifest.json`, `versions.json` | 공식 현행과 예정 후보의 상태, 확인 범위, 적용 시점, 과거 기록 |
| `laws_history/`, `laws_upcoming/` | 버전과 정정 해시로 고정한 이전 원문, 별도 보존된 예정 원문 |
| `change-events.json`, `revision-impact.json` | 기존 조문 변경 보고와 첨부 재검증 보고 |
| `events.json` | 이전 발행 커밋과 관측 배치를 연결하는 통합 이벤트 |
| `run-status.json`, `status.json` | 최신 스냅샷의 수집 관측 기록. 무변경 확인은 `status.json`만 갱신 |

`legacy_status`는 기존 판정과의 호환 필드입니다. 표 통계는 `material-status.json`의 `TABLE` 분모 및 `structure_status`로 계산합니다. `ORIGINAL`은 공식 원본 제공 상태입니다. `COLLECTED`는 수신 기록이며 보존 근거는 `VERIFIED_RELEASE`입니다. `OFFICIAL_PDF_ALTERNATIVE`는 공식 열람 경로이고, 신규 링크의 `equivalence=UNVERIFIED`는 픽셀·내용 동등성이 확인되지 않았음을 나타냅니다. 삭제 자료는 현행 적용 자료에서 제외합니다.

기존 단일 표의 `table` 형식은 그대로 읽을 수 있습니다. 새 다중 표는 `table.representation=MULTIPLE_TABLES`이고 `parts`에 표 ID, 페이지, 구조와 각각의 문맥이 있습니다. 모바일에서 표를 해석할 수 없는 경우 첨부 공식 원본을 사용합니다.

NotebookLM의 단일 대용량 법령은 `【원천 분할】 i/n`이 표시된 파일에 순서대로 들어 있습니다. 검증기는 쪼개진 문자열을 전체 원문으로 합쳐 JSON 일치와 모든 조각의 존재를 확인합니다. 일반 법령은 기존 묶음 이름과 줄바꿈 규격을 사용합니다. 묶음은 6.4 MiB와 500,000 미만 공백 구분 단위로 제한합니다.

## 중간 발행을 포함한 변경 조회

전체 이력이 필요한 구간의 데이터 브랜치를 내려받은 뒤, 마지막 처리한 커밋과 현재 읽을 커밋을 지정합니다.

```sh
git fetch --no-tags origin refs/heads/codex/law-v2-published
python -B law_event_history.py --repository . --cursor "$LAST_PROCESSED_SHA" --head "$PINNED_DATA_SHA"
```

조회기는 첫 번째 부모 경로를 오름차순으로 검증해 스냅샷을 반환합니다. 소비자는 처리 완료 후에만 반환된 `cursor`를 저장하고, 재시도 시 `event_id`로 중복 적용을 막습니다. 실제 목적지 스냅샷 ID는 매니페스트를 검증한 조회기가 `to_snapshot_id`에 넣습니다. 이렇게 하면 이벤트 파일 자체의 해시와 스냅샷 ID가 서로를 참조하지 않습니다. Git 이력이 얕아 중간 커밋이 빠졌거나 커서가 현재 브랜치의 조상에 속하지 않으면 오류로 처리합니다.

## 실행 확인과 복구

1. main 예약의 승인된 코드 SHA, Actions 실행 브랜치·SHA, 데이터 브랜치의 이전 SHA를 확인합니다. 공개 산출물은 현재 스냅샷을 모두 검증한 뒤 fast-forward로 발행합니다.
2. 포인터가 유지된 경우 Actions 결과와 고정 커밋의 `status.json`을 확인합니다. 정상 무변경은 `VERIFIED_UNCHANGED`이며 `checked_at`만으로는 법령 개정을 판단할 수 없습니다. 최종 확인이 36시간을 넘으면 경고가 기록됩니다.
3. 원천 수집이 불완전하거나 공개 파일·Release 해시가 다르면 새 포인터를 사용하지 않습니다. `latest.json`의 `previous_commit`으로 이전 정상본을 조회할 수 있습니다. 해당 커밋의 수집 시각으로 기준일을 표시합니다.
4. 첨부 수집 실패는 공식 링크와 판정 상태를 남깁니다. 미해결 첨부는 다음 실행의 즉시 재검사 대상입니다. 변경된 별표에 과거 PASS를 넣지 않습니다.
5. 실패 원인을 해소한 뒤 현재 원격 커밋에서 다시 수집합니다. 이전 데이터 커밋을 덮어쓰거나 되돌리는 대신, 검증 성공 시 새 커밋이 이력에 추가됩니다.

검증 워크플로는 기존 `LAW_API_KEY`를 사용하며 키를 출력하거나 산출물에 포함하지 않습니다. 공식 API의 예정 범위는 `versions.json.coverage`와 `query`를 확인합니다. 무변경 발행은 가장 최근 `status.json.future`에서 실제 조회 결과를 확인할 수 있습니다. 제한 범위 밖이나 실패한 조회로 예정 법령 부재를 단정하지 않습니다.

## 운영 전환 게이트

`verification/law-v22-main-update.yml`은 예약 후보입니다. 운영 코드 SHA를 승인하고 데이터 확인 및 복구 절차를 다시 검증한 뒤 `APPROVED_V22_CODE`를 고정합니다. 예약 후보의 prepare 60분과 publish 25분, 대기 여유 25분을 합친 110분은 부모 job의 120분 이내입니다. 기존 운영 스케줄러는 승인 전 같은 시각으로 운영합니다. V2.2의 정기 실행 합격에는 최소 한 번의 실제 cron과 연속 세 번의 결과 확인이 필요합니다.

정기 첨부 검사는 현재 최대 96개, 128 MiB, 180초의 순환 검사 예산을 사용합니다. 중요 자료 7일·일반 30일은 개별 자료의 재검사 목표이며 전체 자료의 보장 주기는 아닙니다. 실제 검사 범위, 이월 수와 수신량을 실행 결과에 기록합니다. 승인 원본 보존은 SHA 기준으로 확인하고 승인 범위가 확인되지 않은 원본은 공식 링크에서 조회합니다. Google Drive와 Windows 예약은 V2.2 경로에 포함되지 않습니다.
