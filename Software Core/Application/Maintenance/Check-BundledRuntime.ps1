param([string]$ProductRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..')))
$ErrorActionPreference='Stop'
. (Join-Path $ProductRoot 'Application\Runtime\Support\qualified_runtime_admission.ps1')
try {
    [void](Get-BraQualifiedExecutionProfile -ProductRoot $ProductRoot)
    $runtime=Join-Path $ProductRoot 'Application\Runtime'
    $manifest=Get-Content -LiteralPath (Join-Path $runtime 'runtime-manifest.json') -Raw | ConvertFrom-Json
    foreach($row in $manifest.files) {
        $file=[IO.Path]::GetFullPath((Join-Path $runtime $row.path))
        if(-not$file.StartsWith($runtime+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Runtime member path is invalid'}
        if(-not[IO.File]::Exists($file)-or(Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash-cne$row.sha256.ToUpperInvariant()){throw ('Runtime member differs or is missing. '+$row.path)}
    }
    Write-Output 'Bundled runtime file integrity checks passed. Use Check bundled runtime in the application to test guest dependencies.'
    exit 0
} catch { Write-Error $_; exit 1 }