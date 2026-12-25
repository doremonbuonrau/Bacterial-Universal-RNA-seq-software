param(
    [Parameter(Mandatory = $true)]
    [string]$RequestPath
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$OutputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $OutputEncoding

function Convert-ToWslPath([string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return $Value }
    if ($Value -match '^([A-Za-z]):[\\/](.*)$') {
        $drive = $matches[1].ToLowerInvariant()
        $rest = $matches[2].Replace('\','/')
        return "/mnt/$drive/$rest"
    }
    if ($Value -match '^\\\\wsl(?:\.localhost|\$)?\\[^\\]+\\(.*)$') {
        return '/' + $matches[1].Replace('\','/')
    }
    return $Value.Replace('\','/')
}

function Get-DefaultDistro([string]$SuiteRoot) {
    $runtime = Join-Path $SuiteRoot 'Modules\Shared Runtime\wsl_runtime.ps1'
    if (Test-Path -LiteralPath $runtime -PathType Leaf) {
        try {
            . $runtime
            $resolved = Resolve-BraWslDistro -SuiteRoot $SuiteRoot -Purpose Core
            if ($resolved) { return $resolved }
        } catch { }
    }
    if ($env:BACTERIAL_RNA_WSL_DISTRO) { return [string]$env:BACTERIAL_RNA_WSL_DISTRO }
    throw 'No WSL2 Linux distribution could be resolved by the shared runtime.'
}

$request = Get-Content -LiteralPath $RequestPath -Raw -Encoding UTF8 | ConvertFrom-Json
$backendWindows = [string]$request.backend
$backendDir = Split-Path -Parent $backendWindows
$suiteRoot = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $backendDir))
if ($env:BRA_RUNTIME_BACKEND -ceq 'bundled-development') {
    if (-not $request.PSObject.Properties['native_development'] -or $request.native_development -cne $true -or
        -not $request.PSObject.Properties['owner_pid'] -or -not $request.PSObject.Properties['owner_started_ticks']) { throw 'Native auxiliary caller identity missing; no WSL fallback' }
    $product=Split-Path -Parent $suiteRoot
    . (Join-Path $product 'Application\Runtime\Support\native_analysis_client.ps1')
    . (Join-Path $product 'Application\Runtime\Support\native_analysis_bridge.ps1')
    . (Join-Path $product 'Application\Runtime\Support\runtime_job_request_prototype.ps1')
    $stateRoot=[IO.Path]::GetFullPath([string]$request.native_state_root).TrimEnd('\')
    $requestRoot=(Join-Path $stateRoot 'caller-requests').TrimEnd('\')+'\'
    if ($stateRoot -ine [IO.Path]::GetFullPath([string]$env:BRA_NATIVE_STATE_ROOT).TrimEnd('\') -or [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($RequestPath)) -ine $requestRoot.TrimEnd('\') -or [IO.Path]::GetFileName($RequestPath) -cnotmatch '^[0-9a-f]{32}\.json$' -or
        [IO.Path]::GetFullPath([string]$request.cancel_path) -ine ([IO.Path]::GetFullPath($RequestPath)+'.cancel')) { throw 'Unmanaged auxiliary request/Stop path' }
    Assert-BraNoReparsePath $RequestPath
    $tokens=@($request.arguments);$configuration=$null;$action='analysis';$mode='pathway-offline'
    if ($tokens.Count -eq 1 -and $tokens[0] -ceq 'check') { $action='check' }
    elseif($tokens.Count -eq 3 -and $tokens[0] -ceq 'kegg-species' -and $tokens[1] -ceq '--organism' -and -not [string]::IsNullOrWhiteSpace([string]$tokens[2])){
        $mode='kegg-species';$configuration=[pscustomobject]@{organism=[string]$tokens[2]}
    }
    elseif($tokens.Count -eq 3 -and $tokens[0] -ceq 'string-species' -and $tokens[1] -ceq '--taxid' -and [string]$tokens[2] -cmatch '^[0-9]+$'){
        $mode='string-species';$configuration=[pscustomobject]@{taxid=[string]$tokens[2]}
    }
    elseif($tokens.Count -ge 1 -and $tokens[0] -ceq 'string'){
        $configuration=[ordered]@{};$mode='string'
        for($index=1;$index -lt $tokens.Count;$index+=2){
            $flag=[string]$tokens[$index]
            if($flag -cnotin @('--gene-list','--identifier-aliases','--gene-column','--expression-edges','--taxid','--network-type','--required-score','--add-nodes','--output-dir') -or $index+1 -ge $tokens.Count){throw 'Unknown/incomplete native STRING argument'}
            $key=$flag.Substring(2).Replace('-','_');if($configuration.Contains($key)){throw 'Duplicate native STRING argument'}
            $configuration[$key]=[string]$tokens[$index+1]
        }
        $configuration=$configuration|ConvertTo-Json -Depth 5|ConvertFrom-Json
    }
    elseif ($tokens.Count -ge 1 -and $tokens[0] -ceq 'pathway') {
        $configuration=[ordered]@{};$mode='pathway'
        for ($index=1;$index -lt $tokens.Count;$index++) {
            $flag=[string]$tokens[$index]
            if($flag -ceq '--kegg-confirmed'){
                if($configuration.Contains('kegg_confirmed')){throw 'Duplicate KEGG confirmation'}
                $configuration.kegg_confirmed=$true;continue
            }
            if ($flag -cnotin @('--gene-list','--universe','--term2gene','--biocyc-mapping','--metacyc-mapping','--gene-column','--universe-column','--output-dir','--kegg-organism') -or $index+1 -ge $tokens.Count) { throw 'Unknown/incomplete native pathway argument' }
            $key=$flag.Substring(2).Replace('-','_')
            if ($configuration.Contains($key)) { throw 'Duplicate native pathway argument' }
            $index++;$configuration[$key]=[string]$tokens[$index]
        }
        $configuration=$configuration|ConvertTo-Json -Depth 5|ConvertFrom-Json
    } else { throw 'Scientific auxiliary action not yet verified in bundled mode; no WSL fallback' }
    if (-not (Test-BraNativeOwner ([int]$request.owner_pid) ([long]$request.owner_started_ticks)) -or [IO.File]::Exists([string]$request.cancel_path)) { exit 130 }
    $job=Start-BraNativeAnalysisJob -ProductRoot $product -StateRoot $stateRoot -Mode $mode -Action $action -Configuration $configuration
    $readers=@{};$decoders=@{};$bytes=New-Object byte[] 65536;$chars=New-Object char[] ($OutputEncoding.GetMaxCharCount(65536));$lastMessage=''
    try {
        do {
            if ([IO.File]::Exists([string]$request.cancel_path) -or -not (Test-BraNativeOwner ([int]$request.owner_pid) ([long]$request.owner_started_ticks))) { Stop-BraNativeAnalysisJob $job }
            $received=0
            foreach ($name in @('stdout','stderr')) {
                $path=Join-Path $job.Directory ($name+'.log')
                if (-not $readers.ContainsKey($name) -and [IO.File]::Exists($path)) {
                    $readers[$name]=[IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete));$decoders[$name]=$OutputEncoding.GetDecoder()
                }
                if ($readers.ContainsKey($name)) {
                    $count=$readers[$name].Read($bytes,0,$bytes.Length);$received+=$count
                    if ($count) { $length=$decoders[$name].GetChars($bytes,0,$count,$chars,0,$false);$writer=if($name -ceq 'stdout'){[Console]::Out}else{[Console]::Error};$writer.Write($chars,0,$length);$writer.Flush() }
                }
            }
            $status=Get-BraNativeAnalysisStatus $job
            if ($status.message -cne $lastMessage) { [Console]::Out.WriteLine($status.message);$lastMessage=$status.message }
            $running=-not $job.Process.HasExited
            if ($running) { [void]$job.Process.WaitForExit(500) }
        } while ($running -or $received -gt 0)
        $status=Get-BraNativeAnalysisStatus $job
        if ($status.state -ceq 'Cancelled') { exit 130 }
        if ($job.Process.ExitCode -ne 0 -or $status.state -cne 'Succeeded' -or -not $status.shutdown_clean) { throw $status.message }
        exit 0
    } finally {
        foreach ($reader in $readers.Values) { $reader.Dispose() }
        if (-not $job.Process.HasExited) { Stop-BraNativeAnalysisJob $job;[void]$job.Process.WaitForExit(180000) }
        if ($job.Process.HasExited) { $job.Process.Dispose() }
    }
}
$distro = [string]$request.distro
if ([string]::IsNullOrWhiteSpace($distro)) { $distro = Get-DefaultDistro $suiteRoot }
if (Test-Path -LiteralPath (Join-Path $suiteRoot 'Modules\Shared Runtime\wsl_runtime.ps1') -PathType Leaf) {
    try {
        . (Join-Path $suiteRoot 'Modules\Shared Runtime\wsl_runtime.ps1')
        Save-BraWslDistroSelection -SuiteRoot $suiteRoot -Distro $distro
    } catch { }
}
if (-not (Test-Path -LiteralPath $backendWindows -PathType Leaf)) { throw "Scientific expansion backend not found: $backendWindows" }
$backend = Convert-ToWslPath $backendWindows
$supervisor = Convert-ToWslPath (Join-Path $backendDir 'science_job.py')
$cancelPath = Convert-ToWslPath ([string]$request.cancel_path)

$arguments = New-Object System.Collections.Generic.List[string]
foreach ($arg in @($request.arguments)) {
    $value = [string]$arg
    if ($value -match '^[A-Za-z]:[\\/]') { $value = Convert-ToWslPath $value }
    [void]$arguments.Add($value)
}

# Invoke WSL with an argument array rather than building a bash command string.
# This is both safer for paths containing spaces/apostrophes and fully compatible
# with Windows PowerShell 5.1. It also eliminates the quote parser failure that
# previously surfaced as scientific_expansion_runner.ps1:36 in STRING, Pathway,
# Transcript Discovery and TU Architecture environment checks.
$conda = '/root/.local/share/prok-rnaseq/miniforge3/bin/conda'
$wslArgs = New-Object System.Collections.Generic.List[string]
foreach ($token in @('-d', $distro, '-u', 'root', '--', $conda, 'run', '--no-capture-output', '-n', 'prok-rnaseq', 'python', '-u', $supervisor, $backend, $cancelPath)) {
    [void]$wslArgs.Add([string]$token)
}
foreach ($arg in $arguments) { [void]$wslArgs.Add([string]$arg) }

# Windows PowerShell 5.1 can promote native stderr to an ErrorRecord when
# $ErrorActionPreference is Stop. WSL may emit a harmless localhost-proxy warning
# on stderr, so capture native output and judge success only by the process exit code.
$invokeArgs = [string[]]$wslArgs
$previousErrorActionPreference = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    & wsl.exe @invokeArgs 2>&1 | ForEach-Object { [Console]::Out.WriteLine([string]$_) }
    $exit = if ($null -eq $LASTEXITCODE) { -1 } else { [int]$LASTEXITCODE }
} finally {
    $ErrorActionPreference = $previousErrorActionPreference
}
exit $exit
