function Get-BraPackageGenerationFolder([string]$Generation) {
    if($Generation-cnotmatch'^[a-f0-9]{32}$'){throw 'Invalid package generation'}
    $storage=Get-BraNativeStorageRoot
    $folder=Join-Path $storage ('package-generations\'+$Generation)
    $legacy=Join-Path (Get-BraPackageDirectory) ('generations\'+$Generation)
    Assert-BraNoReparsePath $folder;Assert-BraNoReparsePath $legacy
    if([IO.Directory]::Exists($folder)){return $folder}
    $path=Join-Path $legacy 'location.json'
    if([IO.File]::Exists($path)){
        $location=Read-BraPackageRecord $path
        if($location.schema-ne1-or$location.generation-cne$Generation){throw 'Invalid package storage locator'}
        $product=[IO.Path]::GetFullPath([string]$location.product_root).TrimEnd('\')
        $current=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
        if($location.PSObject.Properties['storage_scope']){
            if($location.storage_scope-cnotmatch'^[a-f0-9]{32}$'){throw 'Invalid migrated package namespace'}
            $other=Join-Path (Get-BraNativeUserDataRoot $product) ('RuntimeData\'+$location.storage_scope)
        }else{$other=Join-Path (Get-BraNativeUserDataRoot $product) ('RuntimeData\'+[IO.Path]::GetFileName($storage))}
        Assert-BraNoReparsePath $other
        $ownerPath=Join-Path $other 'runtime-owner.json';Assert-BraNoReparsePath $ownerPath
        $owner=Read-BraPackageRecord $ownerPath
        if($owner.schema-ne1-or$owner.sid-cne[Security.Principal.WindowsIdentity]::GetCurrent().User.Value-or$owner.state_root-ine(Get-BraNativeStateRoot)){throw 'Package storage belongs to another user/state'}
        return (Join-Path $other ('package-generations\'+$Generation))
    }
    # Preserve earlier active/rollback generations in their original location.
    if([IO.File]::Exists((Join-Path $legacy 'qualified.json'))){return $legacy}
    return $folder
}

function Get-BraPackageDirectory {
    $path=Join-Path (Get-BraNativeStateRoot) 'packages'
    Assert-BraNoReparsePath $path
    [void][IO.Directory]::CreateDirectory($path)
    return $path
}
function Assert-BraPackageWorker([string]$Path) {
    Assert-BraNoReparsePath $Path
    if((Get-BraFileSha256 $Path) -cne '26694486733e34c5c615ae320f524dbcf31788ba47de1d9e656acd557c2b9671'){throw 'Package maintenance worker identity differs'}
}
function Read-BraPackageRecord([string]$Path) {
    Assert-BraNoReparsePath $Path
    $bytes=[IO.File]::ReadAllBytes((ConvertTo-BraIoPath $Path))
    if($bytes.Length -gt 4MB){throw 'Package record too large'}
    return ([Text.Encoding]::UTF8.GetString($bytes)|ConvertFrom-Json)
}
function Write-BraPackageRecord([string]$Path,$Value) {
    $bytes=[Text.Encoding]::UTF8.GetBytes(($Value|ConvertTo-Json -Depth 40));$temp=$Path+'.new'
    $s=[IO.File]::Open($temp,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try{$s.Write($bytes,0,$bytes.Length);$s.Flush($true)}finally{$s.Dispose()}
    if([IO.File]::Exists($Path)){[IO.File]::Replace($temp,$Path,[NullString]::Value)}else{[IO.File]::Move($temp,$Path)}
}
function Get-BraActivePackageImage([string]$BaseSha,[scriptblock]$AssertContinue=$null) {
    $root=Get-BraPackageDirectory;$active=Join-Path $root 'active.json'
    if(-not [IO.File]::Exists($active)){return $null}
    $record=Read-BraPackageRecord $active
    if($record.schema -ne 1 -or $record.generation -cnotmatch '^[a-f0-9]{32}$' -or $record.base_sha256 -cne $BaseSha){throw 'Active package generation does not match this base release; restore its previous runtime'}
    $folder=Get-BraPackageGenerationFolder $record.generation;$receipt=Join-Path $folder 'qualified.json'
    if((Get-BraFileSha256 $receipt $AssertContinue) -cne $record.receipt_sha256){throw 'Package qualification receipt changed'}
    $q=Read-BraPackageRecord $receipt;$image=Join-Path $folder 'scientific.qcow2';Assert-BraNoReparsePath $image
    if($q.schema -ne 1 -or $q.generation -cne $record.generation -or $q.status -cne 'validated' -or $q.base_sha256 -cne $BaseSha -or $q.protected_files_unchanged -isnot [bool] -or -not$q.protected_files_unchanged -or $q.image_sha256 -cnotmatch '^[a-f0-9]{64}$' -or (Get-BraFileSha256 $image $AssertContinue) -cne $q.image_sha256){throw 'Updated runtime identity/qualification differs'}
    return [pscustomobject]@{Image=$image;Sha256=$q.image_sha256;Generation=$q.generation;Receipt=$q}
}
function New-BraPackageBuild([string]$BaseImage,[string]$BaseSha,[scriptblock]$AssertContinue=$null) {
    $root=Get-BraNativeStorageRoot;$id=[Guid]::NewGuid().ToString('N');$folder=Join-Path $root ('package-generations\'+$id)
    [void][IO.Directory]::CreateDirectory($folder);Assert-BraNoReparsePath $folder
    $size=([IO.FileInfo]$BaseImage).Length;$drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($folder))
    if($drive.AvailableFreeSpace -lt ($size*2+2GB)){throw 'Insufficient space for isolated runtime update and rollback'}
    $image=Join-Path $folder 'scientific.qcow2'
    [IO.File]::Copy($BaseImage,$image,$false)
    [IO.File]::SetAttributes($image,([IO.File]::GetAttributes($image) -band (-bnot [IO.FileAttributes]::ReadOnly)))
    if((Get-BraFileSha256 $image $AssertContinue) -cne $BaseSha){throw 'Package candidate copy identity differs'}
    Write-BraPackageRecord (Join-Path $folder 'build.json') @{schema=1;generation=$id;base_sha256=$BaseSha;status='building'}
    return [pscustomobject]@{Image=$image;Sha256=$BaseSha;Generation=$id;Folder=$folder}
}
function Complete-BraPackageBuild($Build,[string]$OriginalBaseSha,$Result,[bool]$ShutdownClean) {
    if(-not $ShutdownClean -or $Result.status -cne 'validated' -or $Result.generation -cne $Build.Generation -or @($Result.environments).Count -eq 0){throw 'Package candidate validation/shutdown incomplete; current runtime preserved'}
    foreach($env in $Result.environments){if($env.protected_before.sha256 -cne $env.protected_after.sha256 -or $env.protected_before.files -ne $env.protected_after.files){throw 'Protected runtime changed'}}
    $digest=Get-BraFileSha256 $Build.Image
    $q=@{schema=1;generation=$Build.Generation;status='validated';base_sha256=$OriginalBaseSha;parent_image_sha256=$Build.Sha256;image_sha256=$digest;protected_files_unchanged=$true;validation_scope=$Result.validation_scope;environments=$Result.environments;scientific_analyses=0}
    Write-BraPackageRecord (Join-Path $Build.Folder 'qualified.json') $q
    $index=Join-Path (Get-BraPackageDirectory) ('generations\'+$Build.Generation);Assert-BraNoReparsePath $index;[void][IO.Directory]::CreateDirectory($index)
    Write-BraPackageRecord (Join-Path $index 'location.json') @{schema=1;generation=$Build.Generation;product_root=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')}
    return $q
}
function Set-BraActivePackageGeneration([string]$Generation,[string]$BaseSha) {
    if($Generation -cnotmatch '^[a-f0-9]{32}$'){throw 'Invalid package generation'}
    $root=Get-BraPackageDirectory;$folder=Get-BraPackageGenerationFolder $Generation;$receipt=Join-Path $folder 'qualified.json';$q=Read-BraPackageRecord $receipt
    if($q.schema -ne 1 -or $q.generation -cne $Generation -or $q.status -cne 'validated' -or $q.base_sha256 -cne $BaseSha -or $q.protected_files_unchanged -isnot [bool] -or -not$q.protected_files_unchanged -or (Get-BraFileSha256 (Join-Path $folder 'scientific.qcow2')) -cne $q.image_sha256){throw 'Package candidate has not passed identity/compatibility checks'}
    $current=Get-BraActivePackageImage $BaseSha
    $parent=if($current){$current.Sha256}else{
        $frozen=Read-BraPackageRecord (Join-Path (Get-BraNativeAssetRoot) 'linux-science\verified-image.json')
        if($frozen.PSObject.Properties['repacked_from_sha256'] -and $frozen.repacked_from_sha256 -ceq $BaseSha){[string]$frozen.image_sha256}else{$BaseSha}
    }
    if($q.parent_image_sha256 -cne $parent){throw 'The runtime changed after this candidate was prepared; prepare a new candidate'}
    $active=Join-Path $root 'active.json';$previous=Join-Path $folder 'previous-active.json'
    if([IO.File]::Exists($previous)){throw 'Never activate the same generation twice'}
    $old=if([IO.File]::Exists($active)){Read-BraPackageRecord $active}else{$null}
    Write-BraPackageRecord $previous @{schema=1;previous=$old}
    Write-BraPackageRecord $active @{schema=1;generation=$Generation;base_sha256=$BaseSha;receipt_sha256=(Get-BraFileSha256 $receipt);receipt_path=$receipt}
    return @{status='active';generation=$Generation;rollback=$previous}
}
function Restore-BraPackageGeneration([string]$Generation) {
    $root=Get-BraPackageDirectory;$active=Join-Path $root 'active.json';$record=Read-BraPackageRecord $active
    if($Generation -cnotmatch '^[a-f0-9]{32}$' -or $record.generation -cne $Generation){throw 'A later package generation is active; preserve it'}
    $previous=Read-BraPackageRecord (Join-Path (Get-BraPackageGenerationFolder $Generation) 'previous-active.json')
    if($null -ne $previous.previous){Write-BraPackageRecord $active $previous.previous}
    else{[IO.File]::Move($active,(Join-Path $root ('rolled-back-'+$Generation+'.json')))}
    return @{status='rolled-back';generation=$Generation}
}
