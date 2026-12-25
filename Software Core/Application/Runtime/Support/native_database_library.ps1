# Verified cache generations preserve the scientific modules' shared library between owned VMs.
Set-StrictMode -Version Latest
function Get-BraNativeDatabaseStore([switch]$Create) {
    $storage=Get-BraNativeStorageRoot
    $product=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))
    $store=Join-Path (Get-BraNativeUserDataRoot $product) ('Database Library\'+[IO.Path]::GetFileName($storage))
    Assert-BraNoReparsePath $store
    if($Create){
        [void][IO.Directory]::CreateDirectory($store)
        [IO.Directory]::SetAccessControl($store,[IO.Directory]::GetAccessControl($storage))
    }
    return $store
}

function Get-BraNativeDatabaseLibrary {
    $store=Get-BraNativeDatabaseStore
    $pointer=Join-Path $store 'current.json'
    $generations=Join-Path $store 'generations'
    Assert-BraNoReparsePath $pointer
    if(-not [IO.File]::Exists($pointer)){
        foreach($state in @((Get-BraNativeStorageRoot),(Get-BraNativeStateRoot))){
            $store=Join-Path $state 'database-cache'
            $pointer=Join-Path $store 'current.json'
            $generations=Join-Path $state 'results'
            Assert-BraNoReparsePath $pointer
            if([IO.File]::Exists($pointer)){break}
        }
    }
    if(-not [IO.File]::Exists($pointer)){return $null}
    if((Get-Item -LiteralPath $pointer).Length -gt 4096){throw 'Oversized native cache pointer'}
    $selected=Get-Content -Encoding UTF8 -LiteralPath $pointer -Raw|ConvertFrom-Json
    if($selected.schema -ne 1 -or $selected.generation -cnotmatch '^[0-9a-f]{32}$' -or $selected.manifest_sha256 -cnotmatch '^[0-9a-f]{64}$'){throw 'Invalid native cache identity'}
    $directory=Join-Path $generations $selected.generation
    $manifest=Join-Path $store ($selected.generation+'.manifest.json')
    Assert-BraNoReparsePath $directory;Assert-BraNoReparsePath $manifest
    if(-not [IO.Directory]::Exists($directory) -or (Get-BraFileSha256 $manifest) -cne $selected.manifest_sha256){throw 'Native cache generation/manifest changed'}
    return [pscustomobject]@{Directory=$directory;Manifest=$manifest;Generation=$selected.generation;PointerSha256=(Get-BraFileSha256 $pointer)}
}

function Publish-BraNativeDatabaseLibrary {
    param([string]$VerifiedDirectory,[string]$Manifest,[string]$PreviousPointerSha256='',[scriptblock]$AssertContinue=$null)
    $state=Get-BraNativeWorkRoot;$directory=[IO.Path]::GetFullPath($VerifiedDirectory)
    $parent=(Join-Path $state 'results').TrimEnd('\');$generation=[IO.Path]::GetFileName($directory)
    if([IO.Path]::GetDirectoryName($directory) -ine $parent -or $generation -cnotmatch '^[0-9a-f]{32}$'){throw 'Only a new managed verified generation can become the database cache'}
    Assert-BraNoReparsePath $directory;Assert-BraNoReparsePath $Manifest
    if(-not [IO.Directory]::Exists($directory)){throw 'Verified cache directory missing'}
    if($AssertContinue){& $AssertContinue}
    $inventory=Get-Content -Encoding UTF8 -LiteralPath $Manifest -Raw|ConvertFrom-Json
    if($inventory.count -lt 1 -or $inventory.count -gt 100000 -or @($inventory.files).Count -ne $inventory.count){throw 'Invalid native cache inventory'}
    $seen=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase);$sum=0L
    foreach($row in $inventory.files){
        if($AssertContinue){& $AssertContinue}
        $file=[IO.Path]::GetFullPath((Join-Path $directory ([string]$row.path)))
        if(-not $file.StartsWith($directory+'\',[StringComparison]::OrdinalIgnoreCase) -or -not $seen.Add($file) -or $row.sha256 -cnotmatch '^[0-9a-f]{64}$' -or [long]$row.bytes -lt 0){throw 'Unsafe native cache member'}
        Assert-BraNoReparsePath $file
        if((New-Object IO.FileInfo((ConvertTo-BraIoPath $file))).Length -ne $row.bytes -or (Get-BraFileSha256 $file $AssertContinue) -cne $row.sha256){throw 'Native cache member changed; previous generation preserved'}
        $sum+=[long]$row.bytes
    }
    if($sum -ne $inventory.bytes -or @([IO.Directory]::EnumerateFiles($directory,'*',[IO.SearchOption]::AllDirectories)).Count -ne $inventory.count){throw 'Unexpected/unlisted native cache files'}
    $store=Get-BraNativeDatabaseStore -Create
    $pointer=Join-Path $store 'current.json'
    $previous=Get-BraNativeDatabaseLibrary
    $current=if($previous){$previous.PointerSha256}else{''}
    if($current -cne $PreviousPointerSha256){throw 'Concurrent cache selection changed; previous cache preserved'}
    $generations=Join-Path $store 'generations'
    $destination=Join-Path $generations $generation
    Assert-BraNoReparsePath $destination
    [void][IO.Directory]::CreateDirectory($generations)
    if([IO.Path]::GetPathRoot($directory) -ieq [IO.Path]::GetPathRoot($destination)){
        [IO.Directory]::Move((ConvertTo-BraIoPath $directory),(ConvertTo-BraIoPath $destination))
    }else{
        # Copy under an unpublished name and verify again before the cache pointer can change.
        $drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($destination))
        if($drive.AvailableFreeSpace -lt $sum){throw 'Insufficient space in the installed Database Library; previous generation preserved'}
        $incoming=Join-Path $generations ('.incoming-'+$generation)
        Assert-BraNoReparsePath $incoming
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $incoming))
        foreach($row in $inventory.files){
            $file=[IO.Path]::GetFullPath((Join-Path $directory ([string]$row.path)))
            $target=[IO.Path]::GetFullPath((Join-Path $incoming ([string]$row.path)))
            if(!$target.StartsWith($incoming+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Unsafe cache destination'}
            Assert-BraNoReparsePath $target
            [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath ([IO.Path]::GetDirectoryName($target))))
            Copy-BraNativeFile $file $target $AssertContinue
            if((Get-BraFileSha256 $target $AssertContinue) -cne $row.sha256){throw 'Cache copy changed; previous generation preserved'}
        }
        if($AssertContinue){& $AssertContinue}
        [IO.Directory]::Move((ConvertTo-BraIoPath $incoming),(ConvertTo-BraIoPath $destination))
    }
    $savedManifest=Join-Path $store ($generation+'.manifest.json');[IO.File]::Copy($Manifest,$savedManifest,$false)
    $temporary=Join-Path $store ([Guid]::NewGuid().ToString('N')+'.tmp')
    $value=@{schema=1;generation=$generation;manifest_sha256=(Get-BraFileSha256 $savedManifest)}
    [IO.File]::WriteAllText($temporary,($value|ConvertTo-Json -Compress),(New-Object Text.UTF8Encoding($false)))
    try{
        if($AssertContinue){& $AssertContinue}
        $previous=Get-BraNativeDatabaseLibrary
        $current=if($previous){$previous.PointerSha256}else{''}
        if($current -cne $PreviousPointerSha256){throw 'Concurrent cache selection changed; new generation retained without publication'}
        if([IO.File]::Exists($pointer)){[IO.File]::Replace($temporary,$pointer,(Join-Path $store ([Guid]::NewGuid().ToString('N')+'.previous.json')))}
        else{[IO.File]::Move($temporary,$pointer)}
    }finally{if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
    return Get-BraNativeDatabaseLibrary
}

function New-BraNativeDatabaseArchive {
    param([string]$TransferDirectory,[Parameter(Mandatory=$true)][scriptblock]$AssertContinue)
    & $AssertContinue
    $selected=Get-BraNativeDatabaseLibrary
    if($null -eq $selected){return $null}
    $folder=[IO.Path]::GetFullPath($TransferDirectory)
    $parent=(Join-Path (Get-BraNativeWorkRoot) 'transfers').TrimEnd('\')+'\'
    if(-not $folder.StartsWith($parent,[StringComparison]::OrdinalIgnoreCase)){throw 'Cache transfer must remain in owned state'}
    Assert-BraNoReparsePath $folder;[void][IO.Directory]::CreateDirectory($folder)
    $inventory=Get-Content -Encoding UTF8 -LiteralPath $selected.Manifest -Raw|ConvertFrom-Json
    $store=[IO.Path]::GetDirectoryName($selected.Manifest)
    $savedArchive=Join-Path $store ($selected.Generation+'.transfer.zip')
    $savedReceipt=Join-Path $store ($selected.Generation+'.transfer.json')
    $referenceSha=Get-BraFileSha256 $selected.Manifest $AssertContinue
    try{
    if([IO.File]::Exists($savedArchive) -and [IO.File]::Exists($savedReceipt)){
        Assert-BraNoReparsePath $savedArchive;Assert-BraNoReparsePath $savedReceipt
        $reuse=Get-Content -Encoding UTF8 -Raw -LiteralPath $savedReceipt|ConvertFrom-Json
        if($reuse.manifest_sha256 -ceq $referenceSha -and (Get-BraFileSha256 $savedArchive $AssertContinue) -ceq $reuse.archive_sha256){
            Test-BraNativeDatabaseMembers $selected $inventory $AssertContinue
            $archive=Join-Path $folder 'cache.zip'
            Copy-BraNativeFile $savedArchive $archive $AssertContinue
            $manifest=Join-Path $folder 'cache.manifest.json'
            [IO.File]::WriteAllText($manifest,(@{sha256=$reuse.archive_sha256;files=$inventory.files;count=$inventory.count;bytes=$inventory.bytes}|ConvertTo-Json -Depth 10),(New-Object Text.UTF8Encoding($false)))
            return [pscustomobject]@{Archive=$archive;Manifest=$manifest;PreviousPointerSha256=$selected.PointerSha256}
        }
    }
    }catch [OperationCanceledException]{throw}catch{Write-Warning 'Rebuilding the database transfer archive; its optional sidecar could not be reused.'}
    Add-Type -AssemblyName System.IO.Compression;Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive=Join-Path $folder 'cache.zip';$stream=[IO.File]::Open($archive,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
    $zip=New-Object IO.Compression.ZipArchive -ArgumentList @($stream,[IO.Compression.ZipArchiveMode]::Create,$false)
    $buffer=New-Object byte[] 1048576
    try{
        foreach($row in $inventory.files){
            & $AssertContinue
            $file=[IO.Path]::GetFullPath((Join-Path $selected.Directory ([string]$row.path)))
            if(-not $file.StartsWith($selected.Directory+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Unsafe cached archive member'}
            Assert-BraNoReparsePath $file
            $input=[IO.File]::OpenRead((ConvertTo-BraIoPath $file));$digest=[Security.Cryptography.SHA256]::Create();$output=$null;$total=0L
            try{
                $compression=if([IO.Path]::GetExtension($file).ToLowerInvariant() -cin @('.gz','.zip','.xlsx','.bam','.cram','.bw')){[IO.Compression.CompressionLevel]::NoCompression}else{[IO.Compression.CompressionLevel]::Fastest}
                $entry=$zip.CreateEntry($row.path,$compression);$output=$entry.Open()
                while($true){& $AssertContinue;$count=$input.Read($buffer,0,$buffer.Length);if(-not $count){break};$total+=$count;[void]$digest.TransformBlock($buffer,0,$count,$buffer,0);$output.Write($buffer,0,$count)}
                [void]$digest.TransformFinalBlock((New-Object byte[] 0),0,0)
                if($total -ne $row.bytes -or [BitConverter]::ToString($digest.Hash).Replace('-','').ToLowerInvariant() -cne $row.sha256){throw 'Cached source changed during packing; no archive admitted'}
            }finally{if($null -ne $output){$output.Dispose()};$input.Dispose();$digest.Dispose()}
        }
    }finally{$zip.Dispose();$stream.Dispose()}
    & $AssertContinue
    $hash=Get-BraFileSha256 $archive $AssertContinue
    $manifest=Join-Path $folder 'cache.manifest.json'
    [IO.File]::WriteAllText($manifest,(@{sha256=$hash;files=$inventory.files;count=$inventory.count;bytes=$inventory.bytes}|ConvertTo-Json -Depth 10),(New-Object Text.UTF8Encoding($false)))
    # Sidecars are expendable; the pinned inventory and all member hashes remain authoritative.
    try{
        Assert-BraNoReparsePath $savedArchive;Assert-BraNoReparsePath $savedReceipt
        $temporary=$savedArchive+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
        try{
            Copy-BraNativeFile $archive $temporary $AssertContinue
            if([IO.File]::Exists($savedArchive)){[IO.File]::Replace($temporary,$savedArchive,[NullString]::Value)}else{[IO.File]::Move($temporary,$savedArchive)}
            [IO.File]::WriteAllText($savedReceipt,(@{manifest_sha256=$referenceSha;archive_sha256=$hash}|ConvertTo-Json -Compress),(New-Object Text.UTF8Encoding($false)))
        }finally{if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
    }catch [OperationCanceledException]{throw}catch{Write-Warning 'Database transfer archive could not be retained; verified cache remains available.'}
    return [pscustomobject]@{Archive=$archive;Manifest=$manifest;PreviousPointerSha256=$selected.PointerSha256}
}

function Test-BraNativeDatabaseMembers([object]$Selected,[object]$Inventory,[scriptblock]$AssertContinue){
    $sum=0L
    foreach($row in $Inventory.files){
        & $AssertContinue
        $path=[IO.Path]::GetFullPath((Join-Path $Selected.Directory ([string]$row.path)))
        if(-not $path.StartsWith($Selected.Directory+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Unsafe cache member'}
        Assert-BraNoReparsePath $path
        if((New-Object IO.FileInfo((ConvertTo-BraIoPath $path))).Length -ne $row.bytes -or (Get-BraFileSha256 $path $AssertContinue) -cne $row.sha256){throw 'Native cache member changed'}
        $sum+=[long]$row.bytes
    }
    if($sum -ne $Inventory.bytes -or @([IO.Directory]::EnumerateFiles($Selected.Directory,'*',[IO.SearchOption]::AllDirectories)).Count -ne $Inventory.count){throw 'Unexpected native cache files'}
}

function Receive-BraNativeDatabaseLibrary {
    param([object]$Session,[string]$Remote,[string]$TransferDirectory,[string]$PreviousPointerSha256='',[Parameter(Mandatory=$true)][scriptblock]$AssertContinue)
    if($Remote -cnotmatch '^/home/bra/work/runs/[0-9a-f]{32}$'){throw 'Unmanaged cache export location'}
    & $AssertContinue
    $script=@"
set -e
python3 - <<'PY'
import importlib.util,json,pathlib
spec=importlib.util.spec_from_file_location('bridge','/home/bra/work/files/runtime_file_bridge.py')
bridge=importlib.util.module_from_spec(spec);spec.loader.exec_module(bridge)
root=bridge.managed_path('/home/bra/work/database-library')
print(json.dumps(bridge.pack(root,'$Remote/cache-export.zip','$Remote/cache.manifest.json') if root.is_dir() and any(p.is_file() for p in root.rglob('*')) else {'result':'EMPTY'}))
PY
"@
    $packed=Invoke-BraRuntimeScript $Session $script 1800000 $AssertContinue
    if($packed.ExitCode -ne 0){throw ('Cache export failed; previous cache preserved: '+$packed.Stderr)}
    if(($packed.Stdout|ConvertFrom-Json).result -ceq 'EMPTY'){return $null}
    if(($packed.Stdout|ConvertFrom-Json).result -ceq 'UNCHANGED'){
        $selected=Get-BraNativeDatabaseLibrary
        if($null -eq $selected -or $selected.PointerSha256 -cne $PreviousPointerSha256){throw 'Concurrent cache selection changed; previous cache preserved'}
        try{
            $inventory=Get-Content -Encoding UTF8 -Raw -LiteralPath $selected.Manifest|ConvertFrom-Json
            Test-BraNativeDatabaseMembers $selected $inventory $AssertContinue
            return $selected
        }catch [OperationCanceledException]{throw}catch{
            # Repair a host cache changed during this run by exporting the verified guest copy.
            $script=$script.Replace(",'$Remote/cache.manifest.json'",'')
            $packed=Invoke-BraRuntimeScript $Session $script 1800000 $AssertContinue
            if($packed.ExitCode -ne 0){throw ('Cache repair export failed: '+$packed.Stderr)}
        }
    }
    $folder=[IO.Path]::GetFullPath($TransferDirectory)
    if(-not $folder.StartsWith((Join-Path (Get-BraNativeWorkRoot) 'transfers').TrimEnd('\')+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Cache retrieval must remain in owned state'}
    Assert-BraNoReparsePath $folder;[void][IO.Directory]::CreateDirectory($folder)
    $archive=Receive-BraRuntimeFile $Session ($Remote+'/cache-export.zip') (Join-Path $folder 'cache-export.zip') $AssertContinue
    $manifest=Receive-BraRuntimeFile $Session ($Remote+'/cache-export.manifest.json') (Join-Path $folder 'cache-export.manifest.json') $AssertContinue
    $generation=Join-Path (Get-BraNativeWorkRoot) ('results\'+[Guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($generation))
    [void](Expand-BraVerifiedResults $archive $manifest $generation $AssertContinue -ReserveBytes 1GB)
    return Publish-BraNativeDatabaseLibrary $generation $manifest $PreviousPointerSha256 $AssertContinue
}

function Get-BraNativeDatabaseManifestPath {
    $selected=Get-BraNativeDatabaseLibrary
    $store=Join-Path (Get-BraNativeStateRoot) 'database-cache';Assert-BraNoReparsePath $store;[void][IO.Directory]::CreateDirectory($store)
    $path=Join-Path $store 'library_manifest.json';Assert-BraNoReparsePath $path
    $previous=if([IO.File]::Exists($path)){Get-Content -Encoding UTF8 -LiteralPath $path -Raw|ConvertFrom-Json}else{$null}
    $manifest=[pscustomobject]@{library_root='/home/bra/work/database-library';entries=[pscustomobject]@{}}
    if($null -ne $selected){
        $cached=Join-Path $selected.Directory 'library_manifest.json';Assert-BraNoReparsePath $cached
        if([IO.File]::Exists($cached)){$manifest=Get-Content -Encoding UTF8 -LiteralPath $cached -Raw|ConvertFrom-Json}
    }
    # GUI preferences are mutable; never rewrite a verified cache generation when saving paths.
    if($null -ne $previous -and $previous.PSObject.Properties['annotation_gui_settings']){
        $manifest|Add-Member NoteProperty annotation_gui_settings $previous.annotation_gui_settings -Force
    }
    $text=$manifest|ConvertTo-Json -Depth 30
    if(-not [IO.File]::Exists($path) -or [IO.File]::ReadAllText($path) -cne $text){
        $temporary=Join-Path $store ([Guid]::NewGuid().ToString('N')+'.tmp')
        try{
            [IO.File]::WriteAllText($temporary,$text,(New-Object Text.UTF8Encoding($false)))
            if([IO.File]::Exists($path)){[IO.File]::Replace($temporary,$path,[NullString]::Value)}else{[IO.File]::Move($temporary,$path)}
        }finally{if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
    }
    return $path
}

function Get-BraNativeDatabaseDirectory {
    $selected=Get-BraNativeDatabaseLibrary
    if($null -ne $selected){return $selected.Directory}
    [void](Get-BraNativeDatabaseManifestPath)
    return Get-BraNativeDatabaseStore -Create
}

function ConvertFrom-BraNativeDatabasePath([string]$Path) {
    $prefix='/home/bra/work/database-library/'
    if(-not $Path.StartsWith($prefix,[StringComparison]::Ordinal)){return $Path}
    $selected=Get-BraNativeDatabaseLibrary
    if($null -eq $selected){return ''}
    $target=[IO.Path]::GetFullPath((Join-Path $selected.Directory $Path.Substring($prefix.Length).Replace('/','\')))
    if(-not $target.StartsWith($selected.Directory+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Cached resource path leaves the selected library'}
    Assert-BraNoReparsePath $target
    return $target
}
