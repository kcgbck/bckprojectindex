# Coding Partner 중앙 CLAUDE 지침 안내

이 파일은 고정 안내다. 현재 셸에 맞는 명령으로 별도 프로세스에서 지침을 읽는다.

PowerShell:
```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\CodingPartner\bin\partner-session-hook.ps1" -Mode Instructions -Tool claude -ProjectRoot "<절대 경로>"
```

Bash:
```bash
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$LOCALAPPDATA\CodingPartner\bin\partner-session-hook.ps1" -Mode Instructions -Tool claude -ProjectRoot "<절대 경로>"
```

`<절대 경로>`는 현재 프로젝트의 절대 경로로 바꾸고, `<도구>`는 codex·claude·gemini 중 현재 도구로 바꾼다. 검증된 전체 지침과 반환된 프로젝트 소유 지침을 읽는다. 실패하면 이전 복사본이나 개발 트리로 대체하지 말고 미완료를 보고한다. 이 안내는 실행 권한을 부여하지 않는다.
