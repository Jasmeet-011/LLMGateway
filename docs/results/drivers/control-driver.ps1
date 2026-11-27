# Driver for D-132's control runs (amended 2026-11-27): catalog order, one at a time,
# Prometheus checked stopped before each run, stop at the first failure. Holds its own
# power request for the whole batch (run.ps1 holds one per run too).
param([Parameter(Mandatory = $true)][string]$Repo, [switch]$Smoke)
$ErrorActionPreference = 'Stop'
Add-Type -Namespace LgwDriveCtl -Name Power -MemberDefinition @'
[DllImport("kernel32.dll")]
public static extern uint SetThreadExecutionState(uint esFlags);
'@
if ([LgwDriveCtl.Power]::SetThreadExecutionState([uint32]'0x80000003') -eq 0) { throw 'power request refused' }
Set-Location $Repo
try {
    $catalog = Get-Content -Raw -Path 'loadtest/runs-control.json' | ConvertFrom-Json
    $ids = @($catalog | ForEach-Object { $_.id })
    if ($Smoke) {
        $ids = @('m1-control-direct-r1', 'm1-control-gateway-r1', 'm1-noscrape-direct-r1', 'm1-noscrape-gateway-r1')
    }
    foreach ($id in $ids) {
        $running = @(& docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml ps --status running --services 2>&1 | Where-Object { $_ -eq 'prometheus' })
        if ($running.Count -gt 0) {
            Write-Output "FAILED prometheus is running before $id"
            exit 1
        }
        Write-Output "start $id $((Get-Date).ToUniversalTime().ToString('HH:mm:ss')) prometheus=stopped"
        if ($Smoke) { & pwsh -NoProfile -File loadtest/run.ps1 -Run $id -Smoke }
        else { & pwsh -NoProfile -File loadtest/run.ps1 -Run $id }
        if ($LASTEXITCODE -ne 0) {
            Write-Output "FAILED $id exit=$LASTEXITCODE"
            exit 1
        }
        Write-Output "done $id $((Get-Date).ToUniversalTime().ToString('HH:mm:ss'))"
        $apiImage = (& docker inspect llmgateway-api-1 --format '{{.Image}}').Trim()
        $directImage = (& docker inspect llmgateway-direct-mock-1 --format '{{.Image}}').Trim()
        Write-Output "image $id api=$apiImage direct-mock=$directImage"
    }
    Write-Output 'ALL DONE'
}
finally {
    [LgwDriveCtl.Power]::SetThreadExecutionState([uint32]'0x80000000') | Out-Null
}
