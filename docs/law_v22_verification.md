# 법령 V2.2 통합 검수

운영 코드 기준 `6d5fc139fd6b66242d2a4090f95d1c7c67784fe9`, main 스케줄러 `f18352b5bd78932e1af34e9c632fbf08ea63ef87`, 기준 데이터 `b63ee3f0d0f26b19c2ec42a06872e7ea7f157ac4`를 고정했다. 해당 데이터의 `latest.json`·매니페스트 및 485개 등록 파일을 대조했다. 기존 등록 법령 178건, 별표·서식 등 2,777건, 첨부 10,613건, 기존 판정 PASS 94건을 기준으로 비교했다.

**격리 실수집·발행은 합격했고 V2.2 운영 전환은 보류한다.** 필수 25종에서 19종은 실행한 범위에서 PASS, 4종은 REVIEW, 2종은 NOT_RUN이다. 운영 cron, 미입증 복합 표, 미확인 재배포·예정 범위를 각각 아래에 기록했다.

## GitHub 실측

| 범위 | 기록 | 확인 값 |
|---|---|---|
| P0 바이트 관측과 격리 발행 | [Actions 48844986415](https://github.com/kcgbck/bckprojectindex/actions/runs/48844986415), 코드 `e095f00` | 178건 신규 수집, 이전본 대체 0, NotebookLM 11개, 공개 파일 486개. 첨부 96건·3,521,741바이트 관측, 10,517건 이월. 격리 `0d9f6b9`, 이전 `b63ee3f`. |
| P0 실행 상태·포인터 | [Actions 48845997082](https://github.com/kcgbck/bckprojectindex/actions/runs/48845997082), 코드 `a3ac1e6` | 격리 `6aa979e`, 이전 `0d9f6b9`. 두 커밋의 포인터와 파일 해시를 runner에서 다시 읽어 확인했다. |
| P1 자료·보존·예정 | [Actions 48848719397](https://github.com/kcgbck/bckprojectindex/actions/runs/48848719397), 코드 `d47afa6` | 178건·11개·489개 파일. 기존 PASS 94 유지와 승인 Release 현행 75 연결 검증. 예정 조회 범위 보고 필드 수정 전. 격리 `3f06288`, 이전 `6aa979e`. |
| P2 고정 런타임 | [Actions 48851247867](https://github.com/kcgbck/bckprojectindex/actions/runs/48851247867), 코드 `cea7205` | Ubuntu 24.04와 고정 Node·Python·파서로 실수집, 공개 전 비밀 검사 및 격리 발행 성공. |
| 예정 조회 집계 중간 검증 | [Actions 48851959597](https://github.com/kcgbck/bckprojectindex/actions/runs/48851959597), 코드 `2621ce1` | 같은 검증 그룹의 최신 푸시로 GitHub 대기 실행이 취소됐다. 수정 코드는 후속 성공 검증에 포함됐다. |
| 최종 코드 | [Actions 48852552438](https://github.com/kcgbck/bckprojectindex/actions/runs/48852552438), 코드 `572c6c4` | 178건 신규·대체 0·통합본 11개, 공개 파일 489개. 격리 `65c6c3d`, 이전 `702a4d5`. |

P0 첫 실수집의 원천 ZIP SHA-256은 `57f7fcaa0ebadf89ee81e60bf1a3a067908140012f4352c58324fcca8e4c4c72`, NotebookLM ZIP은 `3488d96e8c4177fe6011880f82ecfebbc43906cd37753ed0f59ac277c2fcd195`, 공개 매니페스트는 `8e14ca8eafd75963321116bea17366010d29aba1b450d13e5b5f346e5e2d2b14`였다.

최종 격리 데이터와 직전 스냅샷을 runner 종료 후 Git에서 다시 읽었다. 최신 `65c6c3dd435f76a0fd5cb7a17877e2642a712ae5`와 직전 `702a4d59002e7e772c77dad81ee7805930e0d709`의 파일 489개와 489개의 크기 및 SHA-256을 전부 대조했다. 원천 ZIP `cb3ddbc960735b0a254d70403bedde9dadaa13eaa469a23f8adabb5578497dc4`, NotebookLM ZIP `3488d96e8c4177fe6011880f82ecfebbc43906cd37753ed0f59ac277c2fcd195`, 최신 공개 매니페스트 `c9d79fe7c9c8fe68904085b06d9eb7da1e224bf05eb5f20628aec5fd2163cd4d`을 확인했다. 운영 main·운영 코드·운영 데이터 브랜치는 최초 기준 SHA를 유지했다.

최종 조회의 국가법령 API 범위는 `NATIONAL_LAW_ONLY`이며, 공식 목록 응답에서 0건을 읽고 승인 목록과 대조해 시행 예정 0건을 확인했다. 행정규칙과 조례의 예정 조회 범위는 미확인이다. [법제처 법령 목록 API](https://open.law.go.kr/LSO/openApi/guideResult.do?htmlName=lsNwListGuide)

## P1 원본과 표 검수

[표본별 공식 URL·SHA-256·실측 판정](../verification/law-v22-material-audit.json)을 확인할 수 있다.

- 기존 PASS 94건을 일치하는 공식 PDF·Office 해시로 재실행했다. 일반 대조에서 93건이 기존 테이블과 일치했다. 나머지 해상교통안전법 시행규칙 별표 3은 독립 대조 PASS를 유지했고, 두 원본 해시가 동일한 기존 5단계 증거로 다시 실행하니 기존 구조 전체가 일치했다.
- 우선 별표·지도 13건은 모두 REVIEW를 유지했다. 원본을 확인한 금지구역도는 지도 원본으로 제공한다. 나머지 표는 아래의 확인 범위에 따라 공식 원본으로 조회한다. 별도 전문가 승인 정답과 표 내용·페이지 대응은 추가 검증 항목이다.
- 우선 표본과 94건 회귀를 합쳐 186개 원본 12,859,300바이트를 기존 해시로 재확인했고, 76개 파일 4,781,446바이트를 공식 경로에서 수신했다. 이 숫자는 공개 재배포 허용 건수와 별개다.
- 기존 승인 Release ZIP 1,344,196바이트의 SHA-256 `8c168fe29a8b0d8c62d497a4c3b85c6e5608a806c40c21265a64a4ccfdab6dd2`와 승인 멤버 76개를 확인했다. 현행 분모 10,613개에서 75개가 해당 ZIP에 연결된다. 이전 고정본 `5759b89`에서는 76개 모두 연결된다. 승인 ZIP에서 추출한 원본을 공식 사이트 접속 없이 읽고 해시를 다시 확인했다. [승인 Release](https://github.com/kcgbck/bckprojectindex/releases/tag/law-priority-attachments-20261210-verify)
- 기준본 2,777건을 표 582, 서식 1,969, 지도 9, 혼합 136, 텍스트 54, 삭제 4, 분류 보류 23으로 집계했다. 확인한 표 유형 분모에 대한 구조화 PASS는 87/582(14.95%)다. 기존 출력 전체 PASS 94/2,777과 분모가 다르며 분류 보류 23개를 확인하기 전 표 복원율의 상한을 확정할 수 없다.

| 우선 자료 | 별표키 | 처리 |
|---|---|---|
| 수상레저안전법 시행령 과태료 | `001400E` | REVIEW, 페이지별 열 구조 증거 부족 |
| 어선법 시행령 과태료 | `000200E` | REVIEW, 페이지 연속성 미입증 |
| 수산자원관리법 시행령 과태료 | `001700E` | REVIEW, 페이지 연속성 미입증 |
| 경범죄 처벌법 시행령 범칙행위와 범칙금액 | `000000E` | REVIEW, 페이지 그리드 미확정 |
| 수산자원관리법 시행령 금어기·금지구역·수심 | `000100E` | REVIEW, 표와 그림의 관계 미입증 |
| 수산자원관리법 시행령 금지체장·체중 | `000200E` | REVIEW, 표와 체장 계측도의 관계 미입증 |
| 수상레저안전법 시행규칙 야간 운항장비 | `000700E` | REVIEW, 페이지 연속성 미입증 |
| 서귀포·강릉해경 수상레저 금지구역도 | 각각 `000000` | REVIEW, 확인된 공식 지도 제공 |
| 실기시험 진행·채점·시험기구 등 4건 | 고시 `000300`, 시행령 `000300E`, 시행규칙 `000100E` 및 `000300E` | REVIEW, 개별 원본 유지 |

검증 환경은 Ubuntu 24.04, Node 20.20.2, Python 3.13.11과 버전 고정 파서를 사용한다. 라이선스는 PyMuPDF의 AGPL 또는 상용 배포 선택, pyhwp의 AGPLv3 이상, pdfplumber의 MIT 표기를 확인했다. 검증 산출물에는 파서 설치 파일을 포함하지 않는다. [PyMuPDF](https://pymupdf.readthedocs.io/en/2.0/about.html#license-and-copyright) · [pyhwp](https://github.com/mete0r/pyhwp/blob/master/setup.py) · [pdfplumber](https://github.com/jsvine/pdfplumber/blob/stable/setup.py)

## 용량과 순환 검사

기준 스냅샷의 파일 크기 합은 180,453,424바이트이며 가장 큰 단일 파일 `laws_data.json`은 57,765,217바이트였다. 최종 격리 스냅샷의 매니페스트 등록 파일 합은 181777641바이트다. 최종 실행에서 첨부 96건을 관측해 3280436바이트를 수신했으며, 순환 대기 10133건과 전체 수신 기록 5629건을 구분했다.

기준 자료에서 우선순위 조건에 해당하는 첨부는 5,594건, 일반은 5,019건이다. 변경·재시도와 실패를 뺀 계산에서 7일·30일 순환을 지키려면 하루 최소 967건이 필요하다. 현재 검증한 96건 예산으로는 이 목표를 충족하지 못한다. 이 기간을 운영 보장값으로 표시하지 않는다.

## 작업 ID 현황

| 작업 ID | 검수 상태 | 근거 또는 남은 제한 |
|---|---|---|
| V22-01 | PARTIAL | 공개 서귀포 복구 이력과 178건 재현 통과. 실패 첨부는 `SOURCE_MISSING`으로 분리. |
| V22-02 | PARTIAL | 해시 기반 수집과 재검증 연결. 주·월간 전수 처리 용량은 실측해 확정해야 한다. |
| V22-03 | PARTIAL | 공유·위치·원본 SHA에 더해 추출기와 규칙 해시를 기록하고, 확인된 버전 변경은 재검증한다. 구형 근거의 필드 이행은 순환 검사와 함께 진행된다. |
| V22-04 | 완료 | 실제 두 발행의 통합 조회와 중복 제거, 상태만 갱신하는 무변경 로컬 시험. |
| V22-05 | PARTIAL | 스케줄 시간·경합·푸시 재시도 시험. V2.2 운영 cron 및 정상 3회는 운영 승인 후 검증. |
| V22-06 | 완료 | 2,777건 유형·판정·원본 상태 분리. 보류 유형은 별도 표기. |
| V22-07 | PARTIAL | 여러 표의 순서·문맥 및 연속 표 검증 구현. 페이지별 열 구조가 다른 우선 자료는 REVIEW 유지. |
| V22-08 | PARTIAL | 복합 헤더, 시간·숫자·단위·스팬 오류 검출과 기존 PASS 94건 대조. 무경계·이미지 관계에는 추가 증거가 필요하다. |
| V22-09 | PARTIAL | 우선 13건 원본과 판정 확인. 독립 법적 정답 승인 미완료. |
| V22-10 | PARTIAL | 기존 승인 원본 76개 보존 확인. 다른 원본의 추가 영구 보존에는 재배포 허용 판단이 필요하다. |
| V22-11 | PARTIAL | 고정 ZIP·멤버·승인 범위 대조와 변조 차단. 새 Release 업로드 장애 및 경쟁 업로드는 미실행. |
| V22-12 | PARTIAL | 예정 원문을 현행과 분리하고 다음 배치 유지 시험. 인증 API 확인 범위는 Actions 결과에 따른다. |
| V22-13 | PARTIAL | 같은 버전 정정 해시, 예정과 현행 전환 경계 시험. 실제 신규 폐지·후속 규정의 공식 사례는 기존 이력만 확인. |
| V22-14 | 완료 | 가변 ID·묶음, 대용량 단일 법령 재조립과 조각 누락 차단. |
| V22-15 | 완료 | 공식 브랜치 읽기, 호환 데이터 계약, 고정 SHA·커서 예제 작성. |
| V22-16 | PARTIAL | 독립 실행 상태와 36시간 경고. 용량 장기 실측은 추가 관측 필요. |
| V22-17 | PARTIAL | 고정 Actions 참조·Python·Node·파서 의존성과 압축·XML·HTML·출력 키 검사. |
| V22-18 | PARTIAL | 복구·승인 기준과 격리 검증. V2.2 운영 반영은 승인 대기. |

## 필수 시험 T01–T25

`PASS`는 적힌 시험 범위의 결과다. 실서비스와 동일한 추가 확인이 필요한 시험은 `REVIEW`, 실행하지 않은 시험은 `NOT_RUN`으로 표시했다.

| ID | 결과 | 실제 확인 범위 |
|---|---|---|
| T01 | PASS | GitHub 인증 수집 178/178, 대체 0, JSON/TXT 전수 일치 |
| T02 | PASS | [실제 서귀포 복구](https://github.com/kcgbck/bckprojectindex/actions/runs/48802837857) 구참조 7·신참조 6 및 과거 `2100000231428` 보존. V2.2 조회에서 서귀포 이벤트 재현 |
| T03 | PASS | 11개 법령 추가 이벤트와 이후 178건·NotebookLM 11개 발행 |
| T04 | PASS | 실제 수신 함수의 고정 URL 테스트용 바이트·SHA 교체, 영향 별표 재검증과 PASS 제외 |
| T05 | PASS | 같은 참조 위치 이동, 여러 법령 및 PDF 대체 연결의 영향 범위 확장 |
| T06 | PASS | 같은 URL의 PDF 교체 모의 발행에서 이전 대체 링크 무효화 및 이미지 수신 실패를 확인 |
| T07 | PASS | 오류 JSON·HTML 및 네트워크 실패 응답을 공식 파일로 승인하지 않음 |
| T08 | PASS | 178건 전체 재현에서 이전 PASS 제거, 이전본 보존, 다음 배치에서 실패 첨부 재시도와 구조 복원 |
| T09 | REVIEW | PDF 다중 독립 표·헤더 시험 통과. 우선 표의 열 수 변경과 문맥 입증은 미해결 |
| T10 | PASS | 합성 PDF에서 금액·단위·순서·병합 오류 주입 차단 |
| T11 | PASS | 합성 PDF와 기존 표 회귀에서 문맥·각주 변경 검출 |
| T12 | PASS | 2,777건 실제 자료 분류에서 지도·서식의 원본 제공을 표 PASS와 분리 |
| T13 | PASS | 공식 바이트 해시가 일치하는 기존 PASS 94건 전수 재검증 |
| T14 | PASS | 실제 이력에서 서귀포·11건 추가를 한 번에 조회, 이벤트 중복 제거 |
| T15 | REVIEW | 실제 ZIP 검증과 로컬 전송 중단·수신 ZIP 손상·프로세스 종료·포인터 권한 실패 차단. 새 GitHub Release의 업로드 시험은 미실행 |
| T16 | PASS | 승인 ZIP에서 오프라인 원본 조회 및 이전 발행 연결 검증 |
| T17 | REVIEW | 예정 원문 보존 후 다음 배치 정상 진입은 모의 원천으로 검증. 인증 조회 결과와 구분 |
| T18 | REVIEW | 시행일·폐지·같은 버전 정정 실패 격리 시험. 신규 운영 사례 대기 |
| T19 | PASS | 예약 후보를 모의 GitHub에서 실행해 16시간 30분 지연, dispatch 응답 유실과 중복 억제, 100분 하위 작업 정상 확인, 110분 상한, 강제 취소 처리 확인 |
| T20 | PASS | 격리 Git push 거절·응답 유실·동시 발행 후 정상 포인터 보호 |
| T21 | PASS | 모의 Git 무변경 스냅샷의 `latest.json` 유지 및 `status.json`만 갱신 |
| T22 | PASS | 167→178 실제 증원, 등록 ID 일치, 대형 원문 분할·재조립·조각 누락 차단 |
| T23 | NOT_RUN | Google Drive 검증 제외 |
| T24 | PASS | 압축 경로·링크, XML 선언, HTML 및 비밀정보 공개 차단 시험 |
| T25 | NOT_RUN | V2.2 운영 승인 및 첫 cron·연속 세 번 확인 전 |

동일 URL 교체와 재시도는 `python -B verification/replay_law_v22_byte_change.py --predecessor <고정 공개본> --approved-source-cache <공식 PDF·Office 캐시> --hwp-tools <파서 디렉터리>`로 재현한다. 실행 환경의 `PYTHONPATH`에는 저장소 루트를 지정한다.

최종 코드에서 Python 회귀 51개와 Node 회귀 23개를 실행했다. 기존 패키지의 전송·포인터 시험은 `python -B test_law_release_package.py --prior <기존 패키지> --candidate <검증 패키지> --store <분리 저장소> --evidence <결과 JSON>`으로 실행했다. 장애 중 5가지에서 이전 포인터와 파일 13개를 모두 확인했고, 동시 복구와 오래된 발행자의 재시도를 검사했다.

시험 명령은 `python -B -m unittest discover -v`, `node --test test_batch_publication.cjs test_law_source.cjs test_notebooklm_line_endings.cjs test_law_future.cjs`, `actionlint`, `git diff --check`다. 인증 수집 시험은 검증 브랜치 Actions의 로그를 근거로 한다. 운영 main, 운영 데이터 포인터, Windows 예약 및 Google Drive에 대한 변경은 이 검수에 포함하지 않았다.

## 독립 검수와 실제 예약

- 지시서의 Claude 독립 검수 자료는 최종 코드 SHA로 고정했다. `codex-claude-collaboration`의 구독 전용 조건에 따라 추가 유료 사용 설정 확인 전에는 모델을 호출하지 않았다.
- V2.2 운영 cron은 아직 승인·적용 전이다. 별도의 기존 178건 운영 스케줄러에서도 `f18352b`를 실행 SHA로 사용하는 `schedule` 기록은 최종 확인 시 아직 없었다. 등록된 다음 시각은 2026-12-12 23:00 KST다.

## 구현 변경 파일

- `.github/workflows/law-v22-validation.yml`
- `.github/workflows/update.yml`
- `README.md`
- `build_consolidated_txt.js`
- `collect_law_attachments.py`
- `docs/law_v22_operations.md`
- `docs/law_v22_verification.md`
- `fetch_law_release_assets.py`
- `law_event_history.py`
- `law_future.cjs`
- `law_future.py`
- `law_live_publication.py`
- `law_live_validation.py`
- `law_material_status.py`
- `law_publication.py`
- `law_publication_checks.py`
- `law_publication_state.py`
- `law_release_package.py`
- `law_retained_originals.py`
- `law_revision_refresh.py`
- `law_version_events.py`
- `requirements-law-hwp.txt`
- `requirements-law-parsers.txt`
- `test_law_future.cjs`
- `test_law_publication.py`
- `test_law_v22.py`
- `test_law_v22_materials.py`
- `test_law_v22_operations.py`
- `verification/law-v22-main-update.yml`
- `verification/law-v22-material-audit.json`
- `verification/replay_law_v22_byte_change.py`
- `verify_law_table_samples.py`
- `verify_law_tables.py`
