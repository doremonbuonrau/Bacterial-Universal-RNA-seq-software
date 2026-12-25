Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bundled_runtime_client.ps1')

function Expand-BraVerifiedResults([string]$Archive,[string]$Manifest,[string]$Destination,[scriptblock]$AssertContinue=$null,[ValidateRange(0, [long]::MaxValue)][long]$ReserveBytes=0) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $root=(Join-Path (Get-BraNativeWorkRoot) 'results').TrimEnd('\')+'\'
    $destinationPath=[IO.Path]::GetFullPath($Destination)
    if (-not $destinationPath.StartsWith($root,[StringComparison]::OrdinalIgnoreCase)) { throw 'Prototype result outside Engineering' }
    Assert-BraNoReparsePath $destinationPath
    if ([IO.Directory]::Exists((ConvertTo-BraIoPath $destinationPath)) -or [IO.File]::Exists((ConvertTo-BraIoPath $destinationPath))) { throw 'Existing results preserved' }
    $expected=[IO.File]::ReadAllText($Manifest) | ConvertFrom-Json
    if ((Get-BraFileSha256 $Archive $AssertContinue) -cne $expected.sha256) { throw 'Result archive identity mismatch' }
    $zip=[IO.Compression.ZipFile]::OpenRead($Archive)
    $rows=@{};$seen=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach ($row in $expected.files) { if ($rows.ContainsKey($row.path)) { throw 'Duplicate result inventory' };$rows[$row.path]=$row }
    $staging=Join-Path ([IO.Path]::GetDirectoryName($destinationPath)) ('.retrieve-'+[Guid]::NewGuid().ToString('N'))
    try {
        if ($zip.Entries.Count -ne $rows.Count -or $rows.Count -lt 1 -or $rows.Count -gt 100000) { throw 'Invalid result inventory count' }
        $sum=0L
        # Bound owner-process polling during inventory validation. All member
        # checks still run, with unconditional cancellation gates at both ends.
        $pollClock=[Diagnostics.Stopwatch]::StartNew()
        $nextPoll=0L
        foreach ($entry in $zip.Entries) {
            if ($AssertContinue -and $pollClock.ElapsedMilliseconds -ge $nextPoll) {
                & $AssertContinue
                $nextPoll=$pollClock.ElapsedMilliseconds+50
            }
            $name=$entry.FullName
            if ($name -match '(^/|\\|(^|/)\.\.(/|$)|[<>:"|?*\x00-\x1f])' -or
                @($name -split '/' | Where-Object { $_ -match '[. ]$|^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)' }).Count -gt 0 -or
                -not $seen.Add($name) -or -not $rows.ContainsKey($name) -or $entry.Length -ne $rows[$name].bytes -or
                (($entry.ExternalAttributes -shr 16) -band 61440) -eq 40960) { throw 'Unsafe or unexpected result member' }
            $sum+=$entry.Length
        }
        if ($AssertContinue) { & $AssertContinue }
        $drive=New-Object IO.DriveInfo([IO.Path]::GetPathRoot($destinationPath))
        if ($sum -ne $expected.bytes) {
            throw "Result archive size mismatch: expected $($expected.bytes) bytes, found $sum bytes. Archive retained."
        }
        $available=$drive.AvailableFreeSpace
        if ($available - $sum -lt $ReserveBytes) {
            $required=$sum+$ReserveBytes
            throw "Insufficient space to unpack on $($drive.Name): need $required bytes, have $available bytes. Archive retained."
        }
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $staging))
        # Inventory/path checks above remain authoritative. Native lanes each own
        # one archive reader and hash every extracted file before publication.
        $names=New-Object 'Collections.Generic.List[string]'
        $sizes=New-Object 'Collections.Generic.List[long]'
        $hashes=New-Object 'Collections.Generic.List[string]'
        foreach($entry in $zip.Entries){$names.Add($entry.FullName);$sizes.Add($entry.Length);$hashes.Add($rows[$entry.FullName].sha256)}
        [BraNative.FileIO]::ExtractVerifiedResults($Archive,$staging,$names.ToArray(),$sizes.ToArray(),$hashes.ToArray(),$AssertContinue)
        # Same-volume no-clobber rename exposes only a fully verified result tree.
        if ($AssertContinue) { & $AssertContinue }
        [IO.Directory]::Move((ConvertTo-BraIoPath $staging),(ConvertTo-BraIoPath $destinationPath))
    } finally { $zip.Dispose() }
    return [pscustomobject]@{Result='PASS';Files=$rows.Count;Bytes=$sum;Directory=$destinationPath;NoOverwrite=$true}
}
