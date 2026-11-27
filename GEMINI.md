# Coding Partner 중앙 지침 연결

이 프로젝트는 `.coding-partner/runtime-link.json`의 중앙 연결 계약을 사용한다. 훅이 꺼져 있어도 별도 프로세스의 고정 런처에서 검증된 COMMON·WORKFLOW·도구별 지침 전체를 읽는다.

PowerShell:
```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\CodingPartner\bin\partner-session-hook.ps1" -Mode Instructions -Tool gemini -ProjectRoot "<절대 경로>"
```

Bash:
```bash
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$LOCALAPPDATA\CodingPartner\bin\partner-session-hook.ps1" -Mode Instructions -Tool gemini -ProjectRoot "<절대 경로>"
```

`<절대 경로>`는 현재 프로젝트의 절대 경로로 바꾼다. `%LOCALAPPDATA%`는 사용자 로컬 영역이다. 반환된 `projectDocuments`의 프로젝트 소유 지침도 읽고, 반환된 배포 identity와 `adapters` 경로를 사용한다. `-Section COMMON|WORKFLOW|TOOL`로 나눠 읽으면 모든 응답의 release identity가 같은지 확인하고, 다르면 처음부터 다시 읽는다.

검증·읽기 실패 시 구형 managed 복사본이나 개발 트리로 대체하지 말고 미완료를 보고한다. 연결 파일은 운영 승인이나 자동 설치 허가가 아니다.
