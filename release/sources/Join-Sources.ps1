param([string]$ManifestPath=(Join-Path $PSScriptRoot 'Sources-manifest.json'))
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
function Get-PortableSHA256([string]$Path){
 $algorithm=[Security.Cryptography.SHA256]::Create();$stream=$null
 try{$stream=[IO.File]::Open($Path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read);return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-','').ToLowerInvariant()}
 finally{if($stream){$stream.Dispose()};$algorithm.Dispose()}
}
$manifestFull=[IO.Path]::GetFullPath($ManifestPath)
$base=[IO.Path]::GetDirectoryName($manifestFull)
$manifest=Get-Content -LiteralPath $manifestFull -Raw -Encoding UTF8|ConvertFrom-Json
if($manifest.schema-ne1-or$manifest.kind-cne'Bacterial RNA Analysis matching-source split ZIP'){throw 'Unexpected Portable manifest'}
if($manifest.archive-cne[IO.Path]::GetFileName($manifest.archive)-or$manifest.archive-notmatch'^[A-Za-z0-9._-]+\.zip$'-or$manifest.archive_sha256-notmatch'^[0-9a-f]{64}$'){throw 'Invalid archive entry'}
$parts=@($manifest.parts)
if($parts.Count-lt1-or$parts.Count-gt999){throw 'Invalid part count'}
$total=0L;$seen=@{}
foreach($part in $parts){
 if($part.name-cne[IO.Path]::GetFileName($part.name)-or$part.name-notmatch'^[A-Za-z0-9._-]+\.zip\.[0-9]{3}$'-or$part.sha256-notmatch'^[0-9a-f]{64}$'-or[long]$part.bytes-lt1-or[long]$part.bytes-ge2147483648-or$seen.ContainsKey($part.name)){throw 'Invalid or duplicate part entry'}
 $seen[$part.name]=$true
 $file=Get-Item -LiteralPath (Join-Path $base $part.name) -Force
 if($file.PSIsContainer-or($file.Attributes-band[IO.FileAttributes]::ReparsePoint)-or$file.Length-ne[long]$part.bytes){throw ('Part missing, linked or wrong size: '+$part.name)}
 $total+=[long]$part.bytes
}
if($total-ne[long]$manifest.archive_bytes){throw 'Part sizes do not match archive'}
$destination=Join-Path $base $manifest.archive
if(Test-Path -LiteralPath $destination){
 $existing=Get-Item -LiteralPath $destination -Force
 if($existing.PSIsContainer-or($existing.Attributes-band[IO.FileAttributes]::ReparsePoint)){throw 'Existing archive is not an ordinary file'}
 if($existing.Length-eq$total-and(Get-PortableSHA256 $destination)-ceq$manifest.archive_sha256){Write-Output ('Already verified: '+$destination);return}
 throw 'Existing ZIP differs. Move it aside before continuing; nothing was overwritten.'
}
$temporary=$destination+'.joining-'+[Guid]::NewGuid().ToString('N')
$output=$null;$whole=[Security.Cryptography.SHA256]::Create();$done=0L;$buffer=New-Object byte[] (8MB)
try{
 $output=[IO.File]::Open($temporary,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
 foreach($part in $parts){
  $partHash=[Security.Cryptography.SHA256]::Create();$inputStream=$null;$partBytes=0L
  try{
   $inputStream=[IO.File]::Open((Join-Path $base $part.name),[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
   while(($count=$inputStream.Read($buffer,0,$buffer.Length))-gt0){
    $output.Write($buffer,0,$count)
    [void]$partHash.TransformBlock($buffer,0,$count,$null,0)
    [void]$whole.TransformBlock($buffer,0,$count,$null,0)
    $partBytes+=$count;$done+=$count
    Write-Progress -Activity 'Verify and join matching sources' -Status ($part.name+' | '+[math]::Round($done/1GB,2)+' / '+[math]::Round($total/1GB,2)+' GiB') -PercentComplete ([math]::Min(99,[int](100*$done/$total)))
   }
   [void]$partHash.TransformFinalBlock([byte[]]@(),0,0)
   $actual=[BitConverter]::ToString($partHash.Hash).Replace('-','').ToLowerInvariant()
   if($partBytes-ne[long]$part.bytes-or$actual-cne$part.sha256){throw ('Checksum mismatch: '+$part.name+'. Download this part again.')}
  }finally{if($inputStream){$inputStream.Dispose()};$partHash.Dispose()}
 }
 [void]$whole.TransformFinalBlock([byte[]]@(),0,0)
 $actual=[BitConverter]::ToString($whole.Hash).Replace('-','').ToLowerInvariant()
 if($done-ne$total-or$actual-cne$manifest.archive_sha256){throw 'Combined ZIP checksum mismatch'}
 $output.Dispose();$output=$null
 [IO.File]::Move($temporary,$destination)
 Write-Progress -Activity 'Verify and join matching sources' -Completed
 Write-Output ('Verified ZIP ready: '+$destination)
 Write-Output 'Extract beside Software Core to restore the Software Sources directory. Normal analyses do not execute this source archive.'
 Write-Output 'The source parts were retained. No User Data was included.'
}finally{
 if($output){$output.Dispose()};$whole.Dispose()
 if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}
}
