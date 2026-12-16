# PROJECT_STATE.md

## Current HEAD
- 운영 `main` 기준 `90f4141`

## 운영 구조
- `main`의 V2 클라우드 스케줄러는 매일 23:00 KST에 발행을 요청하고, 23:35 KST에 실행 이력을 확인해 복구한다. 수동 실행도 지원한다.
- 하위 `publish-live-v2`는 `codex/law-v2-publication`의 승인 SHA `6d5fc139fd6b66242d2a4090f95d1c7c67784fe9`에서 실행된다.
- 발행 데이터와 `latest.json`, `manifest.json`은 `codex/law-v2-published`에 있다.
- 단계 2에서 만료된 12월 일회성 시험 워크플로 2개(`law-t25-schedule.yml`, `law-schedule-probe-20261213.yml`)를 정리했다.

## 알려진 문제 및 남은 작업
- 운영 기준 버전에서는 dispatch 직후 메타데이터 반영 지연으로 부모가 실패할 수 있고, 지연된 23:35 예약의 발행일이 어긋날 수 있다.
- 단계 1 변경은 최대 180초 메타데이터 재조회와 cron별 KST 날짜 귀속을 적용한다. GitHub 예약이 같은 cron의 다음 예약 시각까지 지연되면 생성 시각만으로 원래 회차를 식별하기 어렵다.
- 단계 1 반영 후 첫 예약과 복구 예약의 발행일, 부모·하위 결과, 중복 dispatch 여부를 운영에서 확인한다.
