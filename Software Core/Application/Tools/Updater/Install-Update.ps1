[CmdletBinding()]
param([string]$InstallRoot, [string]$ZipPath, [string]$ExpectedSha256,
      [string]$RecoverJournal, [int]$WaitForProcessId = 0, [switch]$Interactive)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2
Import-Module "$env:SystemRoot\System32\WindowsPowerShell\v1.0\Modules\Microsoft.PowerShell.Management\Microsoft.PowerShell.Management.psd1"
Import-Module "$env:SystemRoot\System32\WindowsPowerShell\v1.0\Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1"
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Get-FileSha([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    $hash = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($hash.ComputeHash($stream))).Replace('-','').ToLowerInvariant() }
    finally { $hash.Dispose(); $stream.Dispose() }
}
function Assert-RelativePath([string]$Path) {
    if ([string]::IsNullOrWhiteSpace($Path) -or $Path.Contains('\') -or $Path.Length -gt 220 -or
        $Path -match '[:\x00-\x1f]' -or $Path.StartsWith('/') -or $Path.EndsWith('/')) { throw "Unsafe update path: $Path" }
    foreach ($part in $Path.Split('/')) {
        if ($part -in @('','.','..') -or $part -match '[. ]$' -or $part -match '[<>"|?*]' -or
            $part -match '^(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)') { throw "Unsafe update path: $Path" }
    }
    $protectedPath=$Path -replace '^(?i:Software Core)/',''
    if ($protectedPath -match '^(?i:(?:User Data|Database Library|RuntimeData)(?:/|$)|Application/Modules/Shared Analysis State/|Application/Logs/)') { throw 'User state cannot be an update payload.' }
}
function Get-SafePath([string]$Root, [string]$Relative) {
    Assert-RelativePath $Relative
    $rootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    $full = [IO.Path]::GetFullPath([IO.Path]::Combine($rootFull,$Relative.Replace('/','\')))
    if (-not $full.StartsWith($rootFull+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Update escaped its root.' }
    $walk = $full
    while ($walk) {
        if (([IO.File]::Exists($walk) -or [IO.Directory]::Exists($walk)) -and
            (([IO.File]::GetAttributes($walk) -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw "Reparse point refused: $walk" }
        $walk = [IO.Path]::GetDirectoryName($walk)
    }
    if ($full.Length -ge 240) { return '\\?\'+$full }
    return $full
}
function Write-DurableJson([string]$Path, $Value) {
    if($Path.Length -ge 240 -and -not $Path.StartsWith('\\?\')){$Path='\\?\'+$Path}
    $temporary = $Path+'.new'
    $bytes = [Text.Encoding]::UTF8.GetBytes(($Value | ConvertTo-Json -Depth 12))
    $stream = New-Object IO.FileStream($temporary,[IO.FileMode]::Create,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try { $stream.Write($bytes,0,$bytes.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    if ([IO.File]::Exists($Path)) { [IO.File]::Replace($temporary,$Path,[NullString]::Value) } else { [IO.File]::Move($temporary,$Path) }
}
function Copy-Atomic([string]$Source,[string]$Target,[string]$Acl) {
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Target)) | Out-Null
    $temporary = $Target+'.update-'+[Guid]::NewGuid().ToString('N')
    if ($temporary.Length -ge 240 -and -not $temporary.StartsWith('\\?\')) { $temporary='\\?\'+$temporary }
    [IO.File]::Copy($Source,$temporary,$false)
    $stream = [IO.File]::Open($temporary,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
    try { $stream.Flush($true) } finally { $stream.Dispose() }
    if ($Acl) { $security = New-Object Security.AccessControl.FileSecurity; $security.SetSecurityDescriptorSddlForm($Acl,[Security.AccessControl.AccessControlSections]::Access); [IO.File]::SetAccessControl($temporary,$security) }
    if ([IO.File]::Exists($Target)) { [IO.File]::Replace($temporary,$Target,[NullString]::Value) } else { [IO.File]::Move($temporary,$Target) }
}
function Move-AddedFile([string]$Source,[string]$Target) {
    # Staging and destination share the installation volume. Move never overwrites
    # a file created by another writer after preflight, including identical bytes.
    if ([IO.Path]::GetPathRoot($Source) -ine [IO.Path]::GetPathRoot($Target)) { throw 'Added-file staging must remain on the installation volume.' }
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Target)) | Out-Null
    [IO.File]::Move($Source,$Target)
}
function Assert-Idle([string]$Root) {
    foreach ($process in @(Get-Process)) {
        if ($process.Id -eq $PID) { continue }
        try { $executable = $process.Path } catch { $executable = $null }
        if ($executable -and $executable.StartsWith($Root.TrimEnd('\')+'\',[StringComparison]::OrdinalIgnoreCase)) {
            throw "Close the application and its workers normally before updating (PID $($process.Id))."
        }
    }
    # Script hosts and workers may have an executable outside the Portable folder.
    Import-Module "$env:SystemRoot\System32\WindowsPowerShell\v1.0\Modules\CimCmdlets\CimCmdlets.psd1"
    foreach ($process in @(Get-CimInstance Win32_Process)) {
        if ($process.ProcessId -eq $PID) { continue }
        if ($process.CommandLine -and $process.CommandLine.IndexOf($Root,[StringComparison]::OrdinalIgnoreCase) -ge 0) {
            throw "Close the application and its script/VM workers normally before updating (PID $($process.ProcessId))."
        }
    }
}
function Read-Inventory($Rows) {
    $map = @{}
    foreach ($row in @($Rows)) {
        Assert-RelativePath $row.path
        if ($map.ContainsKey($row.path) -or $row.sha256 -notmatch '^[a-f0-9]{64}$' -or [long]$row.bytes -lt 0) { throw 'Invalid or duplicate inventory row.' }
        $map.Add([string]$row.path,$row)
    }
    if ($map.Count -eq 0) { throw 'Empty update inventory.' }
    return ,$map
}
function Test-FilePin([string]$Path,$Pin) {
    return ([IO.File]::Exists($Path) -and ([IO.FileInfo]$Path).Length -eq [long]$Pin.bytes -and (Get-FileSha $Path) -eq $Pin.sha256)
}
function Assert-EffectiveStartupPins([string]$Root,[string]$Work,$Changes) {
    # Validate the final overlay statically; never execute code from an update ZIP.
    $overlay=@{};foreach($change in @($Changes)){$overlay[[string]$change.path]=$change}
    function Get-EffectiveStartupMember([string]$Relative) {
        if($overlay.ContainsKey($Relative)) {
            if(-not $overlay[$Relative].after){return $null}
            return (Get-SafePath ($Work+'\after') $Relative)
        }
        $path=Get-SafePath $Root $Relative
        if([IO.File]::Exists($path)){return $path}
        return $null
    }
    function Read-StartupMemberText([string]$Path) {
        if(([IO.FileInfo]$Path).Length -gt 16MB){throw 'Startup validation member exceeds its bounded size.'}
        return [IO.File]::ReadAllText($Path)
    }
    function Assert-StartupScriptSyntax([string]$Text,[string]$Name) {
        $tokens=$null;$problems=$null
        [void][Management.Automation.Language.Parser]::ParseInput($Text,[ref]$tokens,[ref]$problems)
        if($problems.Count){throw ('Effective startup PowerShell syntax is invalid: '+$Name+'; '+$problems[0].Message)}
    }
    $hadQualifiedStartup=$false;$effectiveQualifiedStartup=$false
    foreach($prefix in @('Software Core/','')) {
        $support=$prefix+'Application/Runtime/Support/'
        $loader=Get-EffectiveStartupMember ($support+'qualified_runtime_admission.ps1')
        $loaderText=if($loader){Read-StartupMemberText $loader}else{''}
        $recognized=$false
        foreach($name in @('Application/App/rnaseq_gui.ps1','Application/Modules/Operon Prediction Suite/Applications/OpDetect/App/opdetect_native_gui.ps1','Application/Tools/PackageMaintenance/Package-Maintenance.ps1')) {
            $relative=$prefix+$name
            $installedGui=Get-SafePath $Root $relative
            $wasQualified=[IO.File]::Exists($installedGui) -and (Read-StartupMemberText $installedGui) -match 'qualified_runtime_admission|\$qualifiedAdmission'
            if($wasQualified){$hadQualifiedStartup=$true}
            $gui=Get-EffectiveStartupMember $relative
            if(-not $gui){
                if($loader -and $wasQualified){throw ('Effective qualified startup consumer was removed: '+$relative)}
                continue
            }
            $text=Read-StartupMemberText $gui
            if($name -like '*/Package-Maintenance.ps1') {
                if($text -notmatch 'qualified_runtime_admission\.ps1'){continue}
                $pins=[regex]::Matches($text,'(?i)\(Package-Sha\s+\(Join-Path\s+\$native\s+[''"]Application[\\/]Runtime[\\/]Support[\\/]qualified_runtime_admission\.ps1[''"]\)\)\s*-cne\s*[''"]([a-f0-9]{64})[''"]')
            } else {
                if($text -notmatch '(?i)\$qualifiedAdmission'){continue} # Legacy non-admission GUI.
                $pins=[regex]::Matches($text,'(?i)\$qualifiedDigest\s+-cne\s+[''"]([a-f0-9]{64})[''"]')
            }
            $recognized=$true
            Assert-StartupScriptSyntax $text ($prefix+$name)
            if(-not $loader -or $pins.Count -ne 1 -or $pins[0].Groups[1].Value -cne (Get-FileSha $loader)) {
                throw ('Effective startup admission loader pin differs: '+$prefix+$name)
            }
        }
        if(-not $recognized -and $loaderText -notmatch 'function\s+Get-BraQualifiedExecutionProfile'){continue}
        $effectiveQualifiedStartup=$true
        if(-not $loader){throw 'Effective qualified admission loader is missing.'}
        Assert-StartupScriptSyntax $loaderText ($support+'qualified_runtime_admission.ps1')
        $profilePath=Get-EffectiveStartupMember ($prefix+'Application/Runtime/qualified-execution-profile.json')
        $pins=[regex]::Matches($loaderText,'(?i)\(Get-BraAdmissionDigest\s+\$bytes\)\s+-cne\s+[''"]([a-f0-9]{64})[''"]')
        if(-not $profilePath -or $pins.Count -ne 1 -or $pins[0].Groups[1].Value -cne (Get-FileSha $profilePath)) {
            throw 'Effective qualified execution profile pin differs.'
        }
        if(([IO.FileInfo]$profilePath).Length -gt 1MB){throw 'Effective qualification profile exceeds its bounded size.'}
        $profile=[IO.File]::ReadAllText($profilePath)|ConvertFrom-Json
        if($profile.schema -ne 1 -or $profile.kind -cne 'qualified-native-execution' -or
           $profile.execution_approved -isnot [bool] -or -not $profile.execution_approved -or $profile.backend -cne 'bundled-development') {
            throw 'Effective native execution qualification is invalid.'
        }
        $expected=@{};foreach($row in @($profile.sdk_files)) {
            if($row.name -cnotmatch '^[A-Za-z0-9_.-]+$' -or $row.name -ceq 'qualified_runtime_admission.ps1' -or $expected.ContainsKey($row.name) -or
               $row.sha256 -cnotmatch '^[a-f0-9]{64}$' -or [long]$row.bytes -lt 0){throw 'Effective qualified SDK inventory is invalid.'}
            $expected[[string]$row.name]=[string]$row.name
            $member=Get-EffectiveStartupMember ($support+$row.name)
            if(-not $member -or -not (Test-FilePin $member $row)){throw ('Effective qualified SDK pin differs: '+$row.name)}
            if($row.name.EndsWith('.ps1',[StringComparison]::OrdinalIgnoreCase)){Assert-StartupScriptSyntax (Read-StartupMemberText $member) ($support+$row.name)}
            elseif($row.name.EndsWith('.json',[StringComparison]::OrdinalIgnoreCase)){[void]((Read-StartupMemberText $member)|ConvertFrom-Json)}
        }
        if($expected.Count -ne 26){throw 'Effective qualified SDK member set changed.'}
        $expected['qualified_runtime_admission.ps1']='qualified_runtime_admission.ps1'
        $actual=@{};$installedSupport=Get-SafePath $Root $support.TrimEnd('/')
        if([IO.Directory]::Exists($installedSupport)) {
            foreach($member in [IO.Directory]::GetFileSystemEntries($installedSupport)){$actual[[IO.Path]::GetFileName($member)]=[IO.Path]::GetFileName($member)}
        }
        foreach($change in @($Changes)) {
            if(-not $change.path.StartsWith($support,[StringComparison]::OrdinalIgnoreCase)){continue}
            $parts=$change.path.Substring($support.Length).Split('/')
            if($change.after){if(-not $actual.ContainsKey($parts[0])){$actual[$parts[0]]=$parts[0]}}
            elseif($parts.Length -eq 1){$actual.Remove($parts[0])}
        }
        if($actual.Count -ne $expected.Count){throw 'Effective qualified SDK directory contains an unexpected member.'}
        foreach($name in $actual.Values){if(-not $expected.ContainsKey($name) -or $expected[$name] -cne $name){throw 'Effective qualified SDK directory names differ.'}}
        $metadata=@{};foreach($row in @($profile.asset_metadata)) {
            if($row.path -cnotmatch '^Application/Runtime/Assets/[A-Za-z0-9_./ -]+\.json$' -or $row.path.Contains('..') -or
               $metadata.ContainsKey($row.path) -or $row.sha256 -cnotmatch '^[a-f0-9]{64}$' -or [long]$row.bytes -lt 0){throw 'Effective asset metadata inventory is invalid.'}
            $metadata[[string]$row.path]=$true
            $member=Get-EffectiveStartupMember ($prefix+$row.path)
            if(-not $member -or -not (Test-FilePin $member $row)){throw ('Effective qualified asset metadata pin differs: '+$row.path)}
            [void]((Read-StartupMemberText $member)|ConvertFrom-Json)
        }
    }
    if($hadQualifiedStartup -and -not $effectiveQualifiedStartup){throw 'The update would remove every qualified startup path.'}
}
function Resolve-UpdateInstallRoot([string]$Root) {
    $rootFull=[IO.Path]::GetFullPath($Root).TrimEnd('\')
    if([IO.Path]::GetFileName($rootFull)-ieq'Software Core'-and[IO.File]::Exists((Join-Path $rootFull 'Application\Runtime\runtime-manifest.json'))){return [IO.Path]::GetDirectoryName($rootFull)}
    return $rootFull
}
function Get-UpdateRuntimeMember([string]$Root) {
    if([IO.File]::Exists((Join-Path $Root 'Software Core\Application\Runtime\runtime-manifest.json'))){return 'Software Core/Application/Runtime/runtime-manifest.json'}
    return 'Application/Runtime/runtime-manifest.json'
}
function Get-UpdateDataRoot([string]$Root) {
    if([IO.File]::Exists((Join-Path $Root 'Software Core\Application\Runtime\runtime-manifest.json'))){return (Join-Path $Root 'User Data')}
    if([IO.Path]::GetFileName($Root.TrimEnd('\'))-ieq'Software Core'){return (Join-Path ([IO.Path]::GetDirectoryName($Root.TrimEnd('\'))) 'User Data')}
    return $Root
}
function Get-UpdateWorkRoot([string]$Root) {
    $work=Join-Path (Get-UpdateDataRoot $Root) 'RuntimeData\updates'
    Get-SafePath $work 'guard' | Out-Null
    [void][IO.Directory]::CreateDirectory($work)
    $acl=New-Object Security.AccessControl.DirectorySecurity;$acl.SetAccessRuleProtection($true,$false)
    foreach($id in @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,'S-1-5-18')){
        $rule=New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier($id)),'FullControl','ContainerInherit,ObjectInherit','None','Allow');$acl.AddAccessRule($rule)
    }
    [IO.Directory]::SetAccessControl($work,$acl)
    return $work
}
function Invoke-WithUpdateLock([string]$Root,[scriptblock]$Action) {
    $rootFull = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    if ($rootFull -notmatch '^[A-Za-z]:\\' -or ([IO.DriveInfo]::new([IO.Path]::GetPathRoot($rootFull))).DriveFormat -ne 'NTFS') {
        throw 'Update a Portable folder on a local NTFS drive. For another filesystem, extract the complete release into a separate new folder.'
    }
    Get-SafePath $rootFull (Get-UpdateRuntimeMember $rootFull) | Out-Null
    $lockPath = Join-Path (Get-UpdateWorkRoot $rootFull) 'update.lock'
    if ([IO.File]::Exists($lockPath) -and (([IO.File]::GetAttributes($lockPath) -band [IO.FileAttributes]::ReparsePoint) -ne 0)) { throw 'Linked update lock refused.' }
    try { $updateLock = [IO.File]::Open($lockPath,[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None) }
    catch { throw 'Close Portable and its workers before updating. Another update or a non-writable folder can also hold the lock.' }
    try { & $Action } finally { $updateLock.Dispose() }
}
function Restore-Update([string]$JournalPath) {
    $journal = Get-Content -Encoding UTF8 -LiteralPath $JournalPath -Raw | ConvertFrom-Json
    Invoke-WithUpdateLock $journal.Root { Restore-UpdateCore $JournalPath }
}
function Restore-UpdateCore([string]$JournalPath) {
    $journal = Get-Content -Encoding UTF8 -LiteralPath $JournalPath -Raw | ConvertFrom-Json
    $root = [IO.Path]::GetFullPath($journal.Root).TrimEnd('\')
    $backupRoot = [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($JournalPath)).Replace('\\?\','')
    if ($journal.Schema -ne 'bra-local-update-1' -or (-not $backupRoot.StartsWith($root+'.update-',[StringComparison]::OrdinalIgnoreCase) -and [IO.Path]::GetDirectoryName($backupRoot) -ine (Join-Path (Get-UpdateDataRoot $root) 'RuntimeData\updates'))) { throw 'Invalid recovery journal location.' }
    Assert-Idle $root
    $unpublished = @{}
    # Check every current/backup file before restoring anything; never overwrite an intervening edit.
    foreach ($change in @($journal.Changes)) {
        $target = Get-SafePath $root $change.path
        if ($change.before) {
            $backup = Get-SafePath ($backupRoot+'\before') $change.path
            if (-not (Test-FilePin $backup $change.before)) { throw "Invalid recovery backup: $($change.path)" }
        }
        # A still-present, pinned source proves this added file was never moved
        # into place. Any colliding target belongs to another writer and is kept.
        $ownership = $change.PSObject.Properties['addedStage']
        if ($ownership -and $ownership.Value) {
            if ($change.before -or -not $change.after -or $ownership.Value -cne ('after/'+$change.path)) { throw 'Invalid added-file recovery ownership.' }
            $staged = Get-SafePath $backupRoot $ownership.Value
            if ([IO.Directory]::Exists($staged)) { throw 'Invalid added-file recovery staging path.' }
            if ([IO.File]::Exists($staged)) {
                if (-not (Test-FilePin $staged $change.after)) { throw 'Added-file recovery staging identity changed.' }
                $unpublished[$change.path] = $true
                continue
            }
        }
        if ([IO.Directory]::Exists($target)) { throw "Recovery found a directory at a file path; retained everything: $($change.path)" }
        if ([IO.File]::Exists($target)) {
            $current = Get-FileSha $target
            if (($null -eq $change.before -or $current -ne $change.before.sha256) -and
                ($null -eq $change.after -or $current -ne $change.after.sha256)) { throw "Recovery found a later edit; retained everything: $($change.path)" }
        } elseif ($change.before -and $change.after) { throw "Recovery found an unexpected missing file: $($change.path)" }
    }
    foreach ($change in @($journal.Changes)) {
        $target = Get-SafePath $root $change.path
        if ($unpublished.ContainsKey($change.path)) { continue }
        if ($change.before) { Copy-Atomic (Get-SafePath ($backupRoot+'\before') $change.path) $target $change.acl }
        elseif ([IO.File]::Exists($target)) { [IO.File]::Delete($target) }
    }
    foreach ($change in @($journal.Changes)) {
        $target = Get-SafePath $root $change.path
        if ($unpublished.ContainsKey($change.path)) { continue }
        if ($change.before) { if (-not (Test-FilePin $target $change.before)) { throw 'Restored-file verification failed.' } }
        elseif ([IO.File]::Exists($target)) { throw 'New-file rollback failed.' }
    }
    $journal.Phase = 'rolled-back'; Write-DurableJson $JournalPath $journal
    return $journal
}
function Install-LocalUpdate([string]$Root,[string]$Archive,[string]$Expected) {
    $Root=Resolve-UpdateInstallRoot $Root
    Invoke-WithUpdateLock $Root { Invoke-LocalUpdate $Root $Archive $Expected }
}
function Invoke-LocalUpdate([string]$Root,[string]$Archive,[string]$Expected) {
    if ($Expected -notmatch '^[a-fA-F0-9]{64}$') { throw 'Enter the 64-character SHA-256 supplied separately with the release.' }
    $root = [IO.Path]::GetFullPath($Root).TrimEnd('\')
    if (-not [IO.Directory]::Exists($root) -or [IO.Path]::GetPathRoot($root).TrimEnd('\') -eq $root) { throw 'Choose the existing Portable application folder.' }
    Get-SafePath $root (Get-UpdateRuntimeMember $root) | Out-Null
    if (-not [IO.File]::Exists((Get-SafePath $root (Get-UpdateRuntimeMember $root)))) { throw 'This is not a Portable installation.' }
    Assert-Idle $root
    foreach ($previous in @([IO.Directory]::GetDirectories([IO.Path]::GetDirectoryName($root),[IO.Path]::GetFileName($root)+'.update-*'))+@([IO.Directory]::GetDirectories((Get-UpdateWorkRoot $root)))) {
        $pending = Get-SafePath $previous 'update-journal.json'
        if ([IO.File]::Exists($pending)) {
            $record = Get-Content -Encoding UTF8 -LiteralPath $pending -Raw | ConvertFrom-Json
            if ((Resolve-UpdateInstallRoot $record.Root) -ieq $root -and $record.Phase -eq 'committing') {
                Restore-UpdateCore $pending | Out-Null
                throw 'An interrupted update was restored to its previous release. Reopen the updater to try again.'
            }
        }
    }
    $archiveStream = [IO.File]::Open($Archive,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    $zip = $null
    try {
        $hash = [Security.Cryptography.SHA256]::Create()
        try { $actual = ([BitConverter]::ToString($hash.ComputeHash($archiveStream))).Replace('-','').ToLowerInvariant() } finally { $hash.Dispose() }
        if ($actual -ne $Expected.ToLowerInvariant()) { throw 'ZIP SHA-256 mismatch. Nothing was changed.' }
        $archiveStream.Position = 0
        $zip = New-Object IO.Compression.ZipArchive($archiveStream,[IO.Compression.ZipArchiveMode]::Read,$true)
        $entries = @{}
        foreach ($entry in $zip.Entries) {
            if ($entry.FullName.EndsWith('/')) { continue }
            Assert-RelativePath $entry.FullName
            if ($entries.ContainsKey($entry.FullName) -or (($entry.ExternalAttributes -shr 16) -band 0xf000) -eq 0xa000) { throw 'Duplicate or symbolic-link ZIP member refused.' }
            $entries.Add($entry.FullName,$entry)
        }
        if (-not $entries.ContainsKey('UPDATE-MANIFEST.json') -or $entries['UPDATE-MANIFEST.json'].Length -gt 4MB) { throw 'Updater manifest is missing or too large.' }
        $reader = New-Object IO.StreamReader($entries['UPDATE-MANIFEST.json'].Open())
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($manifest.Schema -ne 'bra-local-update-1' -or $manifest.Kind -notin @('full','patch') -or $manifest.Release -notmatch '^release[0-9]+$' -or
            $manifest.PayloadPrefix -notin @('payload/','Bacterial RNA Analysis Portable/')) { throw 'Unsupported update manifest.' }
        $base = Read-Inventory $manifest.BaseFiles; $target = Read-Inventory $manifest.TargetFiles
        foreach ($row in $base.Values) {
            if (-not (Test-FilePin (Get-SafePath $root $row.path) $row)) { throw "The installed base differs from $($manifest.BaseRelease): $($row.path). Nothing changed." }
        }
        $changes = @()
        foreach ($path in @(@($base.Keys)+@($target.Keys) | Sort-Object -Unique)) {
            $before = $base[$path]; $after = $target[$path]
            if ($before -and $after -and $before.sha256 -eq $after.sha256 -and $before.bytes -eq $after.bytes) { continue }
            $installed = Get-SafePath $root $path
            if (-not $before -and ([IO.File]::Exists($installed) -or [IO.Directory]::Exists($installed))) { throw "New payload would overwrite an untracked file: $path" }
            if ($after -and -not $entries.ContainsKey($manifest.PayloadPrefix+$path)) { throw "Payload missing: $path" }
            $acl = if ($before) { [IO.File]::GetAccessControl($installed).GetSecurityDescriptorSddlForm([Security.AccessControl.AccessControlSections]::Access) } else { $null }
            $addedStage = if (-not $before -and $after) { 'after/'+$path } else { $null }
            $changes += [pscustomobject]@{path=$path;before=$before;after=$after;acl=$acl;addedStage=$addedStage}
        }
        if ($changes.Count -eq 0) { throw 'The requested release is already installed.' }
        $work = Join-Path (Get-UpdateWorkRoot $root) ([Guid]::NewGuid().ToString('N'))
        [IO.Directory]::CreateDirectory(('\\?\'+$work)) | Out-Null
        foreach ($change in $changes) {
            if ($change.before) {
                $backup = Get-SafePath ($work+'\before') $change.path
                [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($backup)) | Out-Null
                [IO.File]::Copy((Get-SafePath $root $change.path),$backup,$false)
                if (-not (Test-FilePin $backup $change.before)) { throw 'Backup verification failed; installed files unchanged.' }
            }
            if ($change.after) {
                $entry = $entries[$manifest.PayloadPrefix+$change.path]
                if ($entry.Length -ne [long]$change.after.bytes) { throw "Wrong payload length: $($change.path)" }
                $stage = Get-SafePath ($work+'\after') $change.path
                [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($stage)) | Out-Null
                $inputStream = $entry.Open(); $outputStream = [IO.File]::Create($stage)
                try { $inputStream.CopyTo($outputStream); $outputStream.Flush($true) } finally { $outputStream.Dispose(); $inputStream.Dispose() }
                if (-not (Test-FilePin $stage $change.after)) { throw "Payload SHA-256 mismatch: $($change.path)" }
            }
        }
        Assert-EffectiveStartupPins $root $work $changes
        Assert-Idle $root
        # Recheck immediately before committing, after staging and any long hash pass.
        foreach ($row in $base.Values) { if (-not (Test-FilePin (Get-SafePath $root $row.path) $row)) { throw 'Installed base changed during staging.' } }
        Assert-Idle $root
        foreach ($change in $changes) {
            if (-not $change.before) {
                $newTarget = Get-SafePath $root $change.path
                if ([IO.File]::Exists($newTarget) -or [IO.Directory]::Exists($newTarget)) { throw "New payload would overwrite an untracked file created during staging: $($change.path)" }
            }
        }
        $journalPath = Get-SafePath $work 'update-journal.json'
        $journal = [pscustomobject]@{Schema='bra-local-update-1';Root=$root;BaseRelease=$manifest.BaseRelease;Release=$manifest.Release;Phase='committing';Changes=$changes}
        Write-DurableJson $journalPath $journal
        try {
            foreach ($change in $changes) {
                $destination = Get-SafePath $root $change.path
                if ($change.after -and -not $change.before) { Move-AddedFile (Get-SafePath $work $change.addedStage) $destination }
                elseif ($change.after) { Copy-Atomic (Get-SafePath ($work+'\after') $change.path) $destination $change.acl }
                else { [IO.File]::Delete($destination) }
            }
            foreach ($row in $target.Values) { if (-not (Test-FilePin (Get-SafePath $root $row.path) $row)) { throw "Final verification failed: $($row.path)" } }
            $journal.Phase = 'complete'; Write-DurableJson $journalPath $journal
        } catch {
            $originalError = $_
            try { Restore-UpdateCore $journalPath | Out-Null } catch { throw "Update stopped. Recovery required with $journalPath . $($_.Exception.Message)" }
            throw "Update failed and was rolled back: $($originalError.Exception.Message)"
        }
        return [pscustomobject]@{Status='VERIFIED';Release=$manifest.Release;ChangedFiles=$changes.Count;Journal=$journalPath;Settings='Untouched; unmanaged files preserved'}
    } finally { if ($zip) { $zip.Dispose() }; $archiveStream.Dispose() }
}
function Start-LocalUpdateTask([string]$ScriptPath,[string]$Root,[string]$Archive,[string]$Digest) {
    $worker=[PowerShell]::Create()
    try {
        [void]$worker.AddScript('param($ScriptPath,$Root,$Archive,$Digest); . $ScriptPath; Install-LocalUpdate $Root $Archive $Digest').AddArgument($ScriptPath).AddArgument($Root).AddArgument($Archive).AddArgument($Digest)
        $pending=$worker.BeginInvoke()
        return [pscustomobject]@{Worker=$worker;Pending=$pending}
    } catch { $worker.Dispose(); throw }
}

function Show-LocalUpdater {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    [Windows.Forms.Application]::EnableVisualStyles()
    $form = New-Object Windows.Forms.Form
    $form.Text = 'Portable — verified local update'; $form.ClientSize = New-Object Drawing.Size(690,310)
    $form.StartPosition = 'CenterScreen'; $form.FormBorderStyle = 'FixedDialog'; $form.MaximizeBox = $false
    $label = New-Object Windows.Forms.Label; $label.SetBounds(18,15,650,48)
    $label.Text = "Select a release/patch ZIP and paste its separately supplied SHA-256.`r`nClose this window to return to Portable. To install, first close Portable and its workers normally."
    $form.Controls.Add($label)
    $fields = @()
    foreach ($name in @('Portable folder','Release or patch ZIP','Expected SHA-256')) {
        $y = 72+$fields.Count*48
        $caption = New-Object Windows.Forms.Label; $caption.Text=$name; $caption.SetBounds(18,$y,145,24); $form.Controls.Add($caption)
        $field = New-Object Windows.Forms.TextBox; $field.AccessibleName=$name; $field.SetBounds(165,$y,495,26); $form.Controls.Add($field); $fields += $field
    }
    $fields[0].Text=$InstallRoot; $fields[1].Text=$ZipPath; $fields[2].Text=$ExpectedSha256
    $choose = New-Object Windows.Forms.Button; $choose.Text='Choose ZIP'; $choose.SetBounds(18,224,125,32); $form.Controls.Add($choose)
    $choose.Add_Click({$dialog=New-Object Windows.Forms.OpenFileDialog; $dialog.Filter='Verified release/patch ZIP (*.zip)|*.zip'; if($dialog.ShowDialog($form)-eq 'OK'){$fields[1].Text=$dialog.FileName};$dialog.Dispose()})
    $install = New-Object Windows.Forms.Button; $install.Text='Install update'; $install.SetBounds(480,224,180,32); $form.Controls.Add($install)
    $cancel = New-Object Windows.Forms.Button; $cancel.Text='Close'; $cancel.SetBounds(350,224,120,32); $cancel.DialogResult='Cancel'; $form.Controls.Add($cancel)
    $form.CancelButton=$cancel
    $status = New-Object Windows.Forms.Label; $status.SetBounds(18,270,645,30); $status.Text='No internet access. Existing data and saved settings are preserved.'; $form.Controls.Add($status)
    $uiState=@{Task=$null}
    $updaterScript=$PSCommandPath
    $timer=New-Object Windows.Forms.Timer
    $timer.Interval=200
    $timer.Add_Tick({
        if ($null -eq $uiState.Task -or -not $uiState.Task.Pending.IsCompleted) { return }
        $timer.Stop()
        $task=$uiState.Task
        $successful=$false
        try {
            $items=@($task.Worker.EndInvoke($task.Pending))
            if ($task.Worker.HadErrors) { throw ([string]$task.Worker.Streams.Error[0]) }
            if ($items.Count -eq 0 -or $items[-1].Status -cne 'VERIFIED') { throw 'The updater returned no verified completion result.' }
            $result=$items[-1]
            [Windows.Forms.MessageBox]::Show($form,"$($result.Release) verified. Restart Portable normally.`r`nBackup/recovery journal: $($result.Journal)",'Update complete') | Out-Null
            $successful=$true
        } catch {
            [Windows.Forms.MessageBox]::Show($form,$_.Exception.Message,'Update stopped') | Out-Null
            $status.Text='Update stopped. Read the message; backups are retained.'
        } finally {
            $task.Worker.Dispose(); $uiState.Task=$null
            $install.Enabled=$true; $choose.Enabled=$true; $cancel.Enabled=$true
            foreach ($field in $fields) { $field.Enabled=$true }
        }
        if ($successful) { $form.Close() }
    })
    $form.Add_FormClosing({
        param($sender,$eventArgs)
        if ($null -ne $uiState.Task) {
            $eventArgs.Cancel=$true
            $status.Text='An update is in progress. Wait for verification or rollback to finish.'
        }
    })
    $install.Add_Click({
        try {
            if ($null -ne $uiState.Task) { return }
            if ($WaitForProcessId -gt 0 -and (Get-Process -Id $WaitForProcessId -ErrorAction SilentlyContinue)) {
                throw 'Portable is still open. Close it normally, then choose Install update again in this window.'
            }
            $install.Enabled=$false; $choose.Enabled=$false; $cancel.Enabled=$false
            foreach ($field in $fields) { $field.Enabled=$false }
            $status.Text='Verifying, staging and backing up. Large runtimes can take several minutes.'
            $uiState.Task=Start-LocalUpdateTask $updaterScript $fields[0].Text $fields[1].Text $fields[2].Text.Trim()
            $timer.Start()
        } catch {
            [Windows.Forms.MessageBox]::Show($form,$_.Exception.Message,'Update stopped') | Out-Null
            $status.Text='Update stopped. Read the message; backups are retained.'
            $install.Enabled=$true; $choose.Enabled=$true; $cancel.Enabled=$true
            foreach ($field in $fields) { $field.Enabled=$true }
        }
    })
    try { $form.ShowDialog() | Out-Null } finally { $timer.Stop(); $timer.Dispose(); $form.Dispose() }
}
if ($MyInvocation.InvocationName -ne '.') {
    if (-not $Interactive -and $WaitForProcessId -gt 0) {
        $process = Get-Process -Id $WaitForProcessId -ErrorAction SilentlyContinue
        if ($process -and -not $process.WaitForExit(120000)) { throw 'Portable is still open. Close it normally, then reopen the updater.' }
    }
    if ($Interactive) { Show-LocalUpdater }
    elseif ($RecoverJournal) { Restore-Update $RecoverJournal }
    else { Install-LocalUpdate $InstallRoot $ZipPath $ExpectedSha256 }
}
