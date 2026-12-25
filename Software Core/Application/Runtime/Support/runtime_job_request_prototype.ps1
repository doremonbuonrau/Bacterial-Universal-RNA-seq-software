# Engineering-only PowerShell 5.1 job boundary; not a deployed runtime adapter.
Set-StrictMode -Version Latest

function ConvertTo-BraIoPath([string]$Path) {
    $full=[IO.Path]::GetFullPath($Path)
    if ($full.StartsWith('\\?\') -or $full.StartsWith('\\.\')) { throw 'Use ordinary absolute paths, not device paths' }
    if ($full.StartsWith('\\')) { return '\\?\UNC\'+$full.Substring(2) }
    return '\\?\'+$full
}

function Assert-BraNoReparsePath([string]$Path) {
    if ('BraNative.FileIO' -as [type]) {
        [BraNative.FileIO]::AssertNoReparsePath($Path)
        return
    }
    $current = [IO.Path]::GetFullPath($Path)
    while ($null -ne $current) {
        try { $attributes=[IO.File]::GetAttributes((ConvertTo-BraIoPath $current)) }
        catch [IO.FileNotFoundException] { $attributes=0 }
        catch [IO.DirectoryNotFoundException] { $attributes=0 }
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'No linked managed paths' }
        $current = [IO.Path]::GetDirectoryName($current)
        if ([string]::IsNullOrEmpty($current)) { break }
    }
}

function New-BraGuestJobRequest {
    param(
        [Parameter(Mandatory=$true)][ValidateSet('core','downstream','opdetect','rseqtu')][string]$Environment,
        [Parameter(Mandatory=$true)][string]$Executable,
        [AllowEmptyCollection()][string[]]$ArgumentList = @()
    )
    if (@('python','Rscript','fastp','hisat2','samtools','minimap2') -cnotcontains $Executable) { throw 'Unknown managed executable' }
    if($Environment -eq 'rseqtu' -and $Executable -cnotin @('python','Rscript')){throw 'Unknown rSeqTU managed executable'}
    if ($ArgumentList.Count -gt 256) { throw 'Too many arguments' }
    $characterCount = 0
    foreach ($argument in $ArgumentList) {
        if ($null -eq $argument -or $argument.Contains([char]0)) { throw 'Invalid argument' }
        $characterCount += $argument.Length
    }
    if ($characterCount -gt 1048576) { throw 'Oversized argument vector' }
    return [pscustomobject]@{
        job_id = [Guid]::NewGuid().ToString('N')
        environment = $Environment.ToLowerInvariant()
        executable = $Executable
        arguments = @($ArgumentList)
    }
}

function Write-BraGuestJobRequest {
    param([Parameter(Mandatory=$true)][object]$Request,[Parameter(Mandatory=$true)][string]$Path)
    $prototypeRoot = (Join-Path (Get-BraNativeStateRoot) 'requests').TrimEnd('\') + '\'
    $destination = [IO.Path]::GetFullPath($Path)
    if (-not $destination.StartsWith($prototypeRoot,[StringComparison]::OrdinalIgnoreCase)) { throw 'Development requests must stay in Engineering prototypes' }
    Assert-BraNoReparsePath $destination
    $bytes = (New-Object Text.UTF8Encoding($false)).GetBytes(($Request | ConvertTo-Json -Depth 5 -Compress))
    $stream = [IO.File]::Open($destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try { $stream.Write($bytes,0,$bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
}
