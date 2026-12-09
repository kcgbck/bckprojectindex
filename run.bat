@echo off
chcp 65001 > nul
cd /d "%~dp0" || exit /b 1

:: 발행은 GitHub Actions에서 수행합니다. 이 배치는 현재 원천 파일을 검증합니다.
node validate_batch_publication.cjs || exit /b 1
node validate_laws.js
exit /b %errorlevel%
