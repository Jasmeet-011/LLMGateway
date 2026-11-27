# Driver for D-132's nine runs: catalog order, one at a time, stop at the first failure.
# Holds its own power request for the whole batch (run.ps1 holds one per run too).
param([Parameter(Mandatory = $true)][string]$Repo)
$ErrorActionPreference = 'Stop'
Add-Type -Namespace LgwDrive -Name Power -MemberDefinition @'
[DllImport("kernel32.dll")]
public static extern uint SetThreadExecutionState(uint esFlags);
'@
$flags = [uint32]'0x80000003'
if ([LgwDrive.Power]::SetThreadExecutionState($flags) -eq 0) { throw 'power request refused' }
Set-Location $Repo
try {
    $catalog = Get-Content -Raw -Path 'loadtest/runs-metrics.json' | ConvertFrom-Json
    foreach ($entry in $catalog) {
        $start = (Get-Date).ToUniversalTime().ToString('HH:mm:ss')
        Write-Output "start $($entry.id) $start"
        & pwsh -NoProfile -File loadtest/run.ps1 -Run $entry.id
        if ($LASTEXITCODE -ne 0) {
            Write-Output "FAILED $($entry.id) exit=$LASTEXITCODE"
            exit 1
        }
        Write-Output "done $($entry.id) $((Get-Date).ToUniversalTime().ToString('HH:mm:ss'))"
    }
    Write-Output 'ALL DONE'
}
finally {
    [LgwDrive.Power]::SetThreadExecutionState([uint32]'0x80000000') | Out-Null
}
