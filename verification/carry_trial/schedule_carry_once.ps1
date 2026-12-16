param(
    [ValidateSet('Check', 'Deploy')][string]$Mode = 'Check',
    [string]$Code
)
$ErrorActionPreference = 'Stop'
$env:WRANGLER_SEND_METRICS = 'false'
$env:WRANGLER_HIDE_BANNER = 'true'
$raw = npx.cmd --yes --package=wrangler@4.173.1 wrangler auth token --json 2>$null
if ($LASTEXITCODE -ne 0) { throw 'Cloudflare authentication unavailable' }
$identity = ($raw -join [Environment]::NewLine) | ConvertFrom-Json
$headers = @{Authorization = "Bearer $($identity.token)"}
$api = 'https://api.cloudflare.com/client/v4'
$accounts = Invoke-RestMethod -Uri "$api/accounts?per_page=50" -Headers $headers
if (-not $accounts.success -or $accounts.result.Count -ne 1) { throw 'Unexpected account scope' }
$worker = "$api/accounts/$($accounts.result[0].id)/workers/scripts/law-v22-recovery-p04-trial"
$settings = Invoke-RestMethod -Uri "$worker/settings" -Headers $headers
if (-not $settings.success -or -not ($settings.result.bindings |
        Where-Object { $_.name -eq 'GITHUB_DISPATCH_TOKEN' -and $_.type -eq 'secret_text' })) {
    throw 'Existing isolated dispatch Secret unavailable'
}
$schedules = Invoke-RestMethod -Uri "$worker/schedules" -Headers $headers
if (-not $schedules.success) { throw 'Cannot read isolated Worker schedules' }
$cron = '10 15 17 12 *'
if ($Mode -eq 'Deploy') {
    if ($Code -notmatch '^[0-9a-f]{40}$' -or @($schedules.result.schedules | Where-Object { $_ }).Count -ne 0) {
        throw 'Unexpected revision or the isolated Worker already has a schedule'
    }
    $repo = 'repos/kcgbck/bckprojectindex'
    $branch = gh api "$repo/branches/codex%2Flaw-v22-batch-recovery" --jq '.commit.sha'
    if ($LASTEXITCODE -ne 0 -or $branch -ne $Code) { throw 'Verification branch changed before scheduling' }
    $now = [DateTimeOffset]::UtcNow
    if ($now -ge [DateTimeOffset]::Parse('2026-12-17T14:50:00Z')) { throw 'Insufficient Cron propagation time' }
    $config = Join-Path $PSScriptRoot 'wrangler-carry-once.toml'
    npx.cmd --yes --package=wrangler@4.173.1 wrangler deploy --config $config --keep-vars --var "CARRY_CODE_SHA:$Code"
    if ($LASTEXITCODE -ne 0) { throw 'Isolated Worker deployment failed' }
    $schedules = Invoke-RestMethod -Uri "$worker/schedules" -Headers $headers
    if (-not $schedules.success -or @($schedules.result.schedules | Where-Object { $_ }).Count -ne 1 -or
            $schedules.result.schedules[0].cron -ne $cron) { throw 'Isolated Cron could not be confirmed' }
}
[pscustomobject]@{
    worker = 'law-v22-recovery-p04-trial'
    secretBound = $true
    schedules = @($schedules.result.schedules | ForEach-Object cron)
    exactKst = '2026-12-18T00:10:00+09:00'
    code = $Code
} | ConvertTo-Json -Compress
