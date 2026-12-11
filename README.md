# 법령 원천 데이터

[최신 공식 발행본](https://github.com/kcgbck/bckprojectindex/tree/codex/law-v2-published)은 `codex/law-v2-published`에 있습니다. `main`의 기존 `laws_txt/`는 과거 호환 경로입니다. [V2.2 검증 데이터](https://github.com/kcgbck/bckprojectindex/tree/codex/law-v22-validation-data)는 자동화 시험에 사용합니다.

소비 프로그램은 브랜치의 Git 커밋 SHA를 한 번 확정하고 그 커밋의 `latest.json`, `manifest.json`과 필요한 파일을 읽습니다. `latest.json`의 매니페스트 해시와 매니페스트의 파일별 해시를 확인할 수 있습니다. 기존 소비자 키와 법령명 TXT 파일명은 계속 지원합니다.

- [데이터 계약, 변경 조회, 복구 절차](docs/law_v22_operations.md)
- [V2.2 시험 결과와 운영 전환 판단](docs/law_v22_verification.md)
