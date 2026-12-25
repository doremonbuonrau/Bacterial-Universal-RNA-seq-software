[CmdletBinding()]
param([ValidateSet('check', 'terminal')][string]$Mode = 'check')
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$appRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'App'
$marker = Join-Path $appRoot 'environment/.wsl_distro'
$candidates = @()
if (Test-Path -LiteralPath $marker) {
    $candidates += @(Get-Content -LiteralPath $marker -TotalCount 1)
}
try { $candidates += @(& wsl.exe --list --quiet 2>$null) } catch { }
$distro = ''
foreach ($name in @($candidates | ForEach-Object { ([string]$_ -replace [char]0, '').Trim().Trim([char]0xfeff) } | Where-Object { $_ } | Select-Object -Unique)) {
    try {
        & wsl.exe -d $name -- /bin/true >$null 2>&1
        if ($LASTEXITCODE -eq 0) { $distro = $name; break }
    } catch { }
}
if (-not $distro) {
    Write-Output 'No runnable WSL Linux distribution was found.'
    Write-Output 'Use Install or Repair from this Maintenance folder first.'
    exit 1
}
if ($Mode -eq 'terminal') {
    & wsl.exe -d $distro
    exit $LASTEXITCODE
}
$resolvedApp = (Resolve-Path -LiteralPath $appRoot).Path
if ($resolvedApp -notmatch '^([A-Za-z]):\\') { throw 'Environment check requires an application folder on a Windows drive.' }
$linuxApp = '/mnt/' + $Matches[1].ToLowerInvariant() + $resolvedApp.Substring(2).Replace('\', '/')
& wsl.exe -d $distro -- /bin/bash "$linuxApp/environment/check_environment.sh"
exit $LASTEXITCODE
