# Hash-pinned execution qualification; public distribution approval is a separate decision.
Set-StrictMode -Version Latest
foreach($module in @('Microsoft.PowerShell.Utility','Microsoft.PowerShell.Management')){Import-Module (Join-Path $env:SystemRoot ('System32\WindowsPowerShell\v1.0\Modules\'+$module+'\'+$module+'.psd1'))}
function ConvertTo-BraAdmissionIo([string]$Path) {
    $full=[IO.Path]::GetFullPath($Path)
    if($full.StartsWith('\\?\') -or $full.StartsWith('\\.\')){throw 'Use ordinary absolute admission paths'}
    if($full.StartsWith('\\')){return '\\?\UNC\'+$full.Substring(2)}
    return '\\?\'+$full
}
function Read-BraAdmissionBytes([string]$Path,[long]$Limit=16777216) {
    $current=[IO.Path]::GetFullPath($Path)
    while($current) {
        try{$attributes=[IO.File]::GetAttributes((ConvertTo-BraAdmissionIo $current))}
        catch [IO.FileNotFoundException]{$attributes=0}
        catch [IO.DirectoryNotFoundException]{$attributes=0}
        if($attributes -band [IO.FileAttributes]::ReparsePoint){throw 'No linked admission files or ancestors'}
        $current=[IO.Path]::GetDirectoryName($current)
    }
    $stream=[IO.File]::Open((ConvertTo-BraAdmissionIo $Path),[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    try {
        if($stream.Length -gt $Limit){throw 'Admission member exceeds its bounded size'}
        $memory=New-Object IO.MemoryStream
        try{$stream.CopyTo($memory);return ,$memory.ToArray()}finally{$memory.Dispose()}
    } finally {$stream.Dispose()}
}
function Get-BraAdmissionDigest([byte[]]$Bytes) {
    $hash=[Security.Cryptography.SHA256]::Create()
    try{return [BitConverter]::ToString($hash.ComputeHash($Bytes)).Replace('-','').ToLowerInvariant()}finally{$hash.Dispose()}
}
function Open-BraApplicationUpdateLease([string]$Root) {
    $dataRoot=$Root
    if([IO.Path]::GetFileName($Root.TrimEnd('\')) -ieq 'Software Core'){$dataRoot=Join-Path ([IO.Path]::GetDirectoryName($Root.TrimEnd('\'))) 'User Data'}
    $lock = Join-Path $dataRoot 'RuntimeData\updates\update.lock'
    $current = $lock
    while ($current) {
        try { $attributes = [IO.File]::GetAttributes((ConvertTo-BraAdmissionIo $current)) }
        catch [IO.FileNotFoundException] { $attributes = 0 }
        catch [IO.DirectoryNotFoundException] { $attributes = 0 }
        if ($attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked update-lock paths are refused.' }
        $current = [IO.Path]::GetDirectoryName($current)
    }
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraAdmissionIo ([IO.Path]::GetDirectoryName($lock))))
    try { return [IO.File]::Open((ConvertTo-BraAdmissionIo $lock),[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite) }
    catch [IO.IOException] { throw 'Portable is being updated or recovered. Reopen the application after the update finishes.' }
}
function Get-BraQualifiedExecutionProfile([string]$ProductRoot) {
    $root=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
    # Keep the shared lease alive for the GUI/worker process. The updater opens it exclusively.
    if (-not (Get-Variable -Name BraApplicationUpdateLeases -Scope Script -ErrorAction SilentlyContinue)) {
        $script:BraApplicationUpdateLeases = @{}
    }
    if (-not $script:BraApplicationUpdateLeases.ContainsKey($root)) {
        $script:BraApplicationUpdateLeases[$root] = Open-BraApplicationUpdateLease $root
    }
    $profilePath=Join-Path $root 'Application\Runtime\qualified-execution-profile.json'
    try{[byte[]]$bytes=Read-BraAdmissionBytes $profilePath 1048576}catch{throw ('Qualified execution profile missing or unreadable: '+$_.Exception.Message)}
    if((Get-BraAdmissionDigest $bytes) -cne 'f4e73a253e67682ff6895a5ba923a88afc67c218128a4830f1a661f885be906f'){throw 'Qualified execution profile identity changed'}
    $profile=[Text.Encoding]::UTF8.GetString($bytes)|ConvertFrom-Json
    if($profile.schema -ne 1 -or $profile.kind -cne 'qualified-native-execution' -or
        $profile.execution_approved -isnot [bool] -or -not $profile.execution_approved -or
        $profile.backend -cne 'bundled-development'){throw 'No qualified native execution acceptance'}
    $support=Join-Path $root 'Application\Runtime\Support'
    $actual=@([IO.Directory]::GetFileSystemEntries((ConvertTo-BraAdmissionIo $support)))
    $names=@($profile.sdk_files|ForEach-Object {$_.name})
    if($names.Count -ne 26 -or @($names|Select-Object -Unique).Count -ne $names.Count -or
        $actual.Count -ne ($names.Count+1) -or $names -ccontains 'qualified_runtime_admission.ps1'){throw 'Qualified SDK member set changed'}
    foreach($path in $actual){if([IO.Path]::GetFileName($path) -cnotin ($names+@('qualified_runtime_admission.ps1'))){throw 'Unexpected qualified SDK member'}}
    foreach($row in $profile.sdk_files) {
        if($row.name -cnotmatch '^[A-Za-z0-9_.-]+$' -or $row.sha256 -cnotmatch '^[0-9a-f]{64}$'){throw 'Invalid qualified SDK member'}
        [byte[]]$member=Read-BraAdmissionBytes (Join-Path $support $row.name)
        if($member.Length -ne $row.bytes -or (Get-BraAdmissionDigest $member) -cne $row.sha256){throw ('Qualified SDK member changed: '+$row.name)}
    }
    foreach($row in $profile.asset_metadata) {
        if($row.path -cnotmatch '^Application/Runtime/Assets/[A-Za-z0-9_./ -]+\.json$' -or $row.path.Contains('..')){throw 'Invalid qualified asset metadata path'}
        [byte[]]$member=Read-BraAdmissionBytes (Join-Path $root $row.path.Replace('/','\'))
        if($member.Length -ne $row.bytes -or (Get-BraAdmissionDigest $member) -cne $row.sha256){throw ('Qualified asset metadata changed: '+$row.path)}
    }
    return $profile
}
