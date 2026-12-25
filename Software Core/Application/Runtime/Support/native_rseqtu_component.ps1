# Optional development-only immutable component; callers never choose an Rscript path.
function Get-BraRseqtuComponent {
    param([Parameter(Mandatory=$true)][string]$AssetsRoot,[scriptblock]$AssertContinue=$null)
    if($AssertContinue){& $AssertContinue}
    $root=Join-Path $AssetsRoot 'linux-rseqtu';$manifest=Join-Path $root 'component.json'
    Assert-BraNoReparsePath $root;Assert-BraNoReparsePath $manifest
    $manifestIo=ConvertTo-BraIoPath $manifest
    if(-not [IO.File]::Exists($manifestIo) -or (Get-Item -LiteralPath $manifestIo).Length -gt 16384){throw 'MISSING_BUNDLED_COMPONENT: qualified rSeqTU data image metadata missing'}
    $meta=[IO.File]::ReadAllText($manifestIo)|ConvertFrom-Json
    $expected=@('schema','id','image_file','image_sha256','image_bytes','filesystem_label','prefix_root','reference_contract_sha256','development_only','release_ready')
    if(@($meta.PSObject.Properties).Count -ne $expected.Count -or @($meta.PSObject.Properties.Name|Where-Object {$_ -cnotin $expected}).Count){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: unexpected rSeqTU image metadata'}
    if($meta.schema -isnot [int] -or ($meta.image_bytes -isnot [int] -and $meta.image_bytes -isnot [long])){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: invalid rSeqTU metadata types'}
    foreach($name in @('id','image_file','image_sha256','filesystem_label','prefix_root','reference_contract_sha256')){if($meta.$name -isnot [string]){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: invalid rSeqTU metadata types'}}
    if($meta.schema -ne 1 -or $meta.id -cne 'rseqtu-reference-20261015-unit83' -or $meta.image_sha256 -cnotmatch '^[a-f0-9]{64}$' -or $meta.image_file -cne ('rseqtu-'+$meta.image_sha256+'.qcow2') -or $meta.image_bytes -le 0 -or $meta.filesystem_label -cne 'BRA_RSEQTU_DEV' -or $meta.prefix_root -cne '/home/bra/work/builds/cd908e0f119e480581c894a917057e63' -or $meta.reference_contract_sha256 -cnotmatch '^[a-f0-9]{64}$' -or $meta.development_only -isnot [bool] -or -not $meta.development_only -or $meta.release_ready -isnot [bool] -or $meta.release_ready){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: rSeqTU identity/prefix changed'}
    $contract=Join-Path $PSScriptRoot 'operon-reference-contract.json'
    if((Get-BraFileSha256 $contract $AssertContinue) -cne $meta.reference_contract_sha256){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: reference contract changed'}
    $image=Join-Path $root $meta.image_file;Assert-BraNoReparsePath $image
    $imageIo=ConvertTo-BraIoPath $image
    if(-not [IO.File]::Exists($imageIo)){throw 'MISSING_BUNDLED_COMPONENT: immutable rSeqTU image missing'}
    $lease=[IO.File]::Open($imageIo,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
    try{
        if($lease.Length -ne $meta.image_bytes -or (Get-BraFileSha256 $image $AssertContinue) -cne $meta.image_sha256){throw 'INCOMPATIBLE_BUNDLED_COMPONENT: rSeqTU image bytes changed'}
        # Copies may lose flags; authenticate the locked bytes before restoring immutability.
        $attributes=[IO.File]::GetAttributes($imageIo)
        if(-not ($attributes -band [IO.FileAttributes]::ReadOnly)){[IO.File]::SetAttributes($imageIo,($attributes -bor [IO.FileAttributes]::ReadOnly))}
        return [pscustomobject]@{Id=$meta.id;Image=$image;Sha256=$meta.image_sha256;Prefix=$meta.prefix_root;Label=$meta.filesystem_label;Lease=$lease}
    }catch{$lease.Dispose();throw}
}
