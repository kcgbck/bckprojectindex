# V2 법령 발행과 복구

`codex/law-v2-publication`의 `update.yml`을 수동으로 실행하고 `phase=publish-v2`를 선택하면, 검증 패키지에서 공개용 스냅샷을 만들어 `codex/law-v2-published`에 발행한다. 코드 브랜치와 데이터 브랜치를 분리한다. 데이터 브랜치의 커밋은 법령 본문·개별 TXT, NotebookLM TXT, 검증을 통과한 구조화 표, 공식 첨부 경로, 버전 자료, `manifest.json`, `latest.json`을 함께 담는다. 첨부 목록은 공식 URL, 공식 PDF 대체 URL, 기존 배포 승인 Releases 링크로 구성한다.

## 수동 실행 입력

| 입력 | 값 |
|---|---|
| `publication_source_run` | 공개용 묶음을 Artifact로 보관한 실행 ID. 검증 브랜치의 고정 표본은 비워 둔다. |
| `publication_artifact` | 원천 실행의 Artifact 이름. 고정 표본은 비워 둔다. |
| `publication_seed_sha` | 검증 브랜치의 공개용 고정 표본 `verification/law-v2-public-seed.tar.gz`의 SHA-256 |
| `publication_base` | 검증 결과의 원천 기준 커밋 SHA |
| `publication_batch` | 검증 결과의 `laws_data.json` SHA-256 |
| `publication_manifest` | `prepare`가 출력한 공개 `manifest.json` SHA-256 |
| `publication_previous` | 데이터 브랜치의 현재 Git 커밋 SHA. 최초 발행은 `empty` |

`law_publication.py prepare`에 전체 검증 패키지와 신뢰한 기준 커밋, 배치·검증 매니페스트 SHA-256을 전달한다. 같은 배치의 본문·첨부·표·버전을 검증한 후 공개 가능한 파일만 담은 별도 디렉터리를 생성한다. GitHub의 입력 Artifact에는 이 공개 디렉터리만 넣고, `actions/upload-artifact@v4` 사용 시 `include-hidden-files: true`로 `.gitattributes`도 보존한다. 이 파일은 OS별 줄바꿈 변환에 따른 SHA-256 불일치를 막는다. `live-v2` 본문 검수 결과는 실행 요약에 남는다. 직전 발행 커밋은 `git ls-remote --refs origin refs/heads/codex/law-v2-published`로 확인한다.

검증용 실행은 브랜치의 공개 표본 해시를 확인한 뒤 공개 매니페스트와 모든 파일을 대조한다. 같은 실행에 1일 보관 Artifact를 만들고, 발행 작업이 이를 내려받아 한 번 더 검증한다. 표본에는 본문과 구조화 파일, 공식 첨부 링크가 들어 있다. 이미 배포 승인된 첨부 76개는 기존 Releases 링크로 조회한다.

```bash
python3 -B law_publication.py prepare --package "$VALIDATED_PACKAGE" --output "$PUBLIC_PAYLOAD" \
  --expected-base "$BASE" --expected-batch "$BATCH" --expected-manifest "$VALIDATED_MANIFEST"
python3 -B law_publication.py publish --package "$PUBLIC_PAYLOAD" --expected-current "$PREVIOUS" \
  --expected-base "$BASE" --expected-batch "$BATCH" --expected-manifest "$PUBLIC_MANIFEST"
```

## 조회와 복구

1. 소비자는 `refs/heads/codex/law-v2-published`의 커밋 SHA를 한 번 읽어 고정한다. 해당 커밋의 `latest.json`에서 스냅샷 ID와 공개 매니페스트 SHA-256을 확인한다.
2. 같은 커밋에서 `manifest.json`과 필요한 자료를 읽고 SHA-256을 확인한다. `latest.json`의 `previous_commit`으로 직전 정상본을 조회할 수 있다.
3. 발행 전 검증이나 Git 전송이 거부되면 데이터 브랜치가 기존 커밋에 남는다. 원인을 제거한 뒤 원래 입력과 직전 커밋으로 재시도한다. 서버가 발행을 받아들인 뒤 응답만 유실됐으면 `ALREADY_CURRENT`를 반환한다. 다른 스냅샷이 먼저 확정됐다면 새 최신 커밋에서 대상을 다시 비교한다. 데이터 브랜치는 정상 발행의 fast-forward 이력으로 관리한다.

별도 bare Git 저장소를 이용한 회귀 시험은 `python -B -m unittest test_law_publication`으로 실행한다. 실제 GitHub 발행과 예약 활성화는 검증 패키지 및 운영 승인 범위가 확정된 뒤 진행한다.

## 실수집으로 발행

`codex/law-v2-publication`에서 `phase=publish-live-v2`로 수동 실행한다. `publication_previous`에 현재 데이터 브랜치의 Git SHA, `publication_previous_manifest`에 그 커밋의 `latest.json`이 가리키는 매니페스트 SHA-256, `publication_base`에 해당 매니페스트의 기준 커밋을 입력한다. 워크플로가 기존 `LAW_API_KEY`로 수집한 신규 법령 167건과 NotebookLM TXT 10개를 검증하고, 그 실행의 공개 Artifact를 발행 작업에 넘긴다.

별표와 첨부 링크는 첨부 참조 목록, 별표 정의, 관련 원천 버전이 이전과 일치할 때 이전 검증 결과를 사용한다. 실제 첨부 바이트를 다시 수신하지 않으므로 `ancillary_provenance`에 해당 검증의 커밋과 배치 해시를 기록한다. 이 범위의 차이가 감지되면 새 부속자료를 검증할 때까지 현재 공개본을 유지한다. 새 본문의 변경 이벤트와 현행·이력 매니페스트는 수집 배치로 다시 만든다.
