[CmdletBinding()]
param([string]$InstallRoot,[switch]$CheckOnly)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
foreach($module in @('Microsoft.PowerShell.Utility','Microsoft.PowerShell.Management','CimCmdlets')){
 Import-Module (Join-Path $PSHOME ('Modules\'+$module+'\'+$module+'.psd1')) -ErrorAction Stop
}
Add-Type -AssemblyName System.Net.Http
. (Join-Path $PSScriptRoot 'Install-Update.ps1') -InstallRoot $InstallRoot
$script:BraGitHubRepository='doremonbuonrau/Bacterial-Universal-RNA-seq-software'
function Assert-GitHubContinue($Shared){if($Shared-and$Shared.Cancel){throw [OperationCanceledException]::new('Cancelled; the installed software was not changed.')}}
function Publish-GitHubProgress($Shared,[string]$Text,[double]$Percent=0){
 Assert-GitHubContinue $Shared
 if($Shared){$Shared.Message=$Text;$Shared.Percent=[Math]::Min(100,[Math]::Max(0,$Percent))}
}
function Get-GitHubBytes([string]$Url,[long]$Limit=4194304,$Shared=$null){
 Assert-GitHubContinue $Shared
 $uri=[Uri]$Url
 if($uri.Scheme-cne'https'-or$uri.UserInfo-or$uri.Host-cnotin@('api.github.com','github.com')){throw 'Untrusted update address.'}
 $client=[Net.Http.HttpClient]::new()
 try{
  $client.Timeout=[TimeSpan]::FromSeconds(60);$deadline=[Diagnostics.Stopwatch]::StartNew()
  $client.DefaultRequestHeaders.UserAgent.ParseAdd('Bacterial-RNA-Analysis-Portable')
  $task=$client.GetAsync($uri,[Net.Http.HttpCompletionOption]::ResponseHeadersRead)
  while(-not$task.Wait(200)){Assert-GitHubContinue $Shared}
  $response=$task.GetAwaiter().GetResult();[void]$response.EnsureSuccessStatusCode();if($response.RequestMessage.RequestUri.Scheme-cne'https'){throw 'Insecure update redirect refused.'}
  try{
   $stream=$response.Content.ReadAsStreamAsync().GetAwaiter().GetResult();$memory=[IO.MemoryStream]::new();$buffer=New-Object byte[] 65536
   try{
    while($true){Assert-GitHubContinue $Shared;$read=$stream.ReadAsync($buffer,0,$buffer.Length);while(-not$read.Wait(200)){Assert-GitHubContinue $Shared;if($deadline.Elapsed.TotalSeconds-gt60){throw 'Update metadata transfer timed out.'}};$count=$read.Result;if(-not$count){break};if($memory.Length+$count-gt$Limit){throw 'Update response exceeds its size limit.'};$memory.Write($buffer,0,$count)}
    return ,$memory.ToArray()
   }finally{$memory.Dispose();$stream.Dispose()}
  }finally{$response.Dispose()}
 }finally{$client.Dispose()}
}
function Convert-GitHubJson([byte[]]$Bytes){return ([Text.UTF8Encoding]::new($false,$true).GetString($Bytes)|ConvertFrom-Json)}
function Get-GitHubRelease([string]$Tag='latest',$Shared=$null){
 if($Tag-cne'latest'-and$Tag-cnotmatch'^portable-(?:sources-)?[0-9]{8}-[a-f0-9]{12}$'){throw 'Invalid release tag.'}
 $tail=if($Tag-ceq'latest'){'latest'}else{'tags/'+[Uri]::EscapeDataString($Tag)}
 try{
  $release=Convert-GitHubJson (Get-GitHubBytes ('https://api.github.com/repos/'+$script:BraGitHubRepository+'/releases/'+$tail) -Shared $Shared)
 }catch{
  if($_.Exception.ToString()-match'403|429'){throw 'GitHub has temporarily limited update checks. Wait and try again later; no software or settings were changed.'}
  throw
 }
 if($release.draft-or$release.prerelease-or$release.tag_name-cnotmatch'^portable-(?:sources-)?[0-9]{8}-[a-f0-9]{12}$'-or@($release.assets).Count-gt128){throw 'No supported published Portable release was found.'}
 if($Tag-cne'latest'-and$release.tag_name-cne$Tag){throw 'The returned release tag differs.'}
 return $release
}
function Get-GitHubAsset($Release,[string]$Name){
 $assets=@($Release.assets|Where-Object {$_.name-ceq$Name})
 if($assets.Count-ne1){throw ('Missing or duplicate release file: '+$Name)}
 $asset=$assets[0];$uri=[Uri]$asset.browser_download_url
 $prefix='https://github.com/'+$script:BraGitHubRepository+'/releases/download/'+$Release.tag_name+'/'
 if($Name-cne[IO.Path]::GetFileName($Name)-or$Name-cnotmatch'^[A-Za-z0-9._-]+$'-or
    -not$asset.browser_download_url.StartsWith($prefix,[StringComparison]::Ordinal)-or
    $uri.Scheme-cne'https'-or$uri.UserInfo-or$uri.Query-or$uri.Fragment-or
    [Uri]::UnescapeDataString($uri.Segments[-1])-cne$Name-or
    $asset.digest-cnotmatch'^sha256:[0-9a-f]{64}$'-or$asset.state-cne'uploaded'-or[long]$asset.size-le0){
  throw 'The release file identity or checksum is invalid.'
 }
 return $asset
}
function Get-GitHubManifest($Release,[bool]$Sources=$false,$Shared=$null){
 $name=if($Sources){'Sources-manifest.json'}else{'Portable-manifest.json'}
 $asset=Get-GitHubAsset $Release $name
 $bytes=Get-GitHubBytes $asset.browser_download_url -Shared $Shared
 $hash=[Security.Cryptography.SHA256]::Create()
 try{$actual=[BitConverter]::ToString($hash.ComputeHash($bytes)).Replace('-','').ToLowerInvariant()}finally{$hash.Dispose()}
 if($bytes.Length-ne[long]$asset.size-or('sha256:'+$actual)-cne$asset.digest){throw 'Release manifest checksum mismatch.'}
 $m=Convert-GitHubJson $bytes
 Assert-GitHubManifest $m $Release $Sources
 return $m
}
function Assert-GitHubManifest($Manifest,$Release,[bool]$Sources){
 $kind=if($Sources){'Bacterial RNA Analysis matching-source split ZIP'}else{'Bacterial RNA Analysis Core-only split ZIP'}
 if($Manifest.schema-ne1-or$Manifest.kind-cne$kind-or$Manifest.release-cnotmatch'^BRA-Portable-[0-9]{8}-[a-f0-9]{12}$'-or
    $Manifest.archive-cnotmatch'^[A-Za-z0-9._-]+\.zip$'-or$Manifest.archive_sha256-cnotmatch'^[a-f0-9]{64}$'-or
    [long]$Manifest.archive_bytes-le0-or[long]$Manifest.unpacked_bytes-le0){throw 'Unsupported release manifest.'}
 $suffix=$Manifest.release.Substring('BRA-Portable-'.Length)
 $expected='portable-'+$(if($Sources){'sources-'})+$suffix
 if($Release.tag_name-cne$expected){throw 'Release and manifest versions differ.'}
 $parts=@($Manifest.parts);if($parts.Count-lt1-or$parts.Count-gt999){throw 'Invalid release part count.'}
 $total=0L;$names=@{}
 foreach($part in $parts){
  if($part.name-cne[IO.Path]::GetFileName($part.name)-or$part.name-cnotmatch'^[A-Za-z0-9._-]+\.zip\.[0-9]{3}$'-or$names.ContainsKey($part.name)-or
     [long]$part.bytes-le0-or[long]$part.bytes-ge2147483648-or$part.sha256-cnotmatch'^[a-f0-9]{64}$'){throw 'Invalid release part.'}
  $asset=Get-GitHubAsset $Release $part.name
  if([long]$asset.size-ne[long]$part.bytes-or$asset.digest-cne('sha256:'+$part.sha256)){throw 'Part manifest and GitHub digest differ.'}
  $names[$part.name]=$true;$total+=[long]$part.bytes
 }
 if($total-ne[long]$Manifest.archive_bytes){throw 'Release part sizes differ.'}
 $members=@(Get-GitHubMembers $Manifest)
 if($members.Count-lt1-or$members.Count-gt10000){throw 'Invalid release file inventory.'}
 $inventory=Read-Inventory $members;$bytes=0L
 foreach($row in $inventory.Values){
  $valid=if($Sources){$row.path.StartsWith('Software Sources/',[StringComparison]::Ordinal)}else{$row.path-ceq'Bacterial RNA Analysis.exe'-or$row.path.StartsWith('Software Core/',[StringComparison]::Ordinal)}
  if(-not$valid){throw 'Release includes a protected or unrelated path.'}
  $bytes+=[long]$row.bytes
 }
 if($bytes-ne[long]$Manifest.unpacked_bytes){throw 'Unpacked release sizes differ.'}
}
function Get-GitHubMembers($Manifest){
 if($Manifest.PSObject.Properties['members']){return @($Manifest.members)}
 return @($Manifest.files)
}
function Get-GitHubUpdatePlan([string]$Root,$Shared=$null){
 $root=Resolve-UpdateInstallRoot $Root
 $receipt=Get-SafePath $root 'Software Core/Application/Runtime/portable-release.json'
 if(-not[IO.File]::Exists($receipt)){throw 'This older installation needs the complete Portable download before automatic updates can be used.'}
 if(([IO.FileInfo]$receipt).Length-gt65536){throw 'Installed release metadata is too large.'}
 $installed=Get-Content -LiteralPath $receipt -Encoding UTF8 -Raw|ConvertFrom-Json
 if($installed.schema-ne1-or$installed.tag-cnotmatch'^portable-[0-9]{8}-[a-f0-9]{12}$'-or$installed.package_id-cne('BRA-Portable-'+$installed.tag.Substring(9))){throw 'Installed release metadata is invalid.'}
 Publish-GitHubProgress $Shared 'Checking the published Portable release'
 $latest=Get-GitHubRelease -Shared $Shared
 if($latest.tag_name.StartsWith('portable-sources-',[StringComparison]::Ordinal)){throw 'Latest release is a source download, not runnable software.'}
 $target=Get-GitHubManifest $latest -Shared $Shared
 if($target.release-ceq$installed.package_id){return [pscustomobject]@{Available=$false;Message='The latest published software is already installed.';Installed=$installed.package_id;Latest=$target.release}}
 if([DateTime]::Parse($latest.published_at).ToUniversalTime()-le[DateTime]::Parse($installed.built_utc).ToUniversalTime()){return [pscustomobject]@{Available=$false;Message='This installed build is newer than the latest published release.';Installed=$installed.package_id;Latest=$target.release}}
 $previous=Get-GitHubRelease $installed.tag $Shared;$base=Get-GitHubManifest $previous -Shared $Shared
 if($base.release-cne$installed.package_id){throw 'Installed release and published base inventory differ.'}
 $bundles=@([pscustomobject]@{Release=$latest;Target=$target;Base=$base;Sources=$false})
 if([IO.Directory]::Exists((Join-Path $root 'Software Sources'))){
  $oldSources=Get-GitHubRelease ('portable-sources-'+$installed.tag.Substring(9)) $Shared
  $newSources=Get-GitHubRelease ('portable-sources-'+$latest.tag_name.Substring(9)) $Shared
  $bundles+=,[pscustomobject]@{Release=$newSources;Target=(Get-GitHubManifest $newSources $true $Shared);Base=(Get-GitHubManifest $oldSources $true $Shared);Sources=$true}
 }
 $archive=0L;$unpacked=0L
 foreach($bundle in $bundles){$archive+=[long]$bundle.Target.archive_bytes;$unpacked+=[long]$bundle.Target.unpacked_bytes}
 return [pscustomobject]@{Available=$true;Root=$root;Installed=$installed.package_id;Latest=$target.release;Bundles=$bundles;RequiredBytes=($archive*3+$unpacked+2GB);Message=('Update available: '+$target.release+'. Download '+[Math]::Round($archive/1GB,2)+' GiB; allow '+[Math]::Ceiling(($archive*3+$unpacked+2GB)/1GB)+' GiB working space. Includes qualified bundled packages'+$(if($bundles.Count-gt1){' and matching sources'}else{''})+'.')}
}
function Receive-GitHubAsset($Asset,[string]$Target,$Shared){
 Assert-GitHubContinue $Shared
 if([IO.File]::Exists($Target)){
  if(([IO.FileInfo]$Target).Length-eq[long]$Asset.size-and(Get-FileSha $Target)-ceq$Asset.digest.Substring(7)){return}
  throw 'An existing cached update file differs; preserve it and use a fresh update attempt.'
 }
 $client=[Net.Http.HttpClient]::new();$temporary=$Target+'.partial';$output=$null;$stream=$null;$response=$null
 try{
  $client.Timeout=[Threading.Timeout]::InfiniteTimeSpan;$client.DefaultRequestHeaders.UserAgent.ParseAdd('Bacterial-RNA-Analysis-Portable')
  $pending=$client.GetAsync([Uri]$Asset.browser_download_url,[Net.Http.HttpCompletionOption]::ResponseHeadersRead)
  $watch=[Diagnostics.Stopwatch]::StartNew()
  while(-not$pending.Wait(200)){Assert-GitHubContinue $Shared;if($watch.Elapsed.TotalSeconds-gt60){throw 'The update server did not respond in time.'}}
  $response=$pending.GetAwaiter().GetResult();[void]$response.EnsureSuccessStatusCode();if($response.RequestMessage.RequestUri.Scheme-cne'https'){throw 'Insecure update redirect refused.'}
  $stream=$response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
  $output=[IO.File]::Open($temporary,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None);$buffer=New-Object byte[] (1MB);$done=0L
  while($true){
   Assert-GitHubContinue $Shared;$read=$stream.ReadAsync($buffer,0,$buffer.Length);$watch.Restart()
   while(-not$read.Wait(200)){Assert-GitHubContinue $Shared;if($watch.Elapsed.TotalSeconds-gt90){throw 'Update transfer stopped responding; installed software is unchanged.'}}
   $count=$read.GetAwaiter().GetResult();if(-not$count){break};$done+=$count
   if($done-gt[long]$Asset.size){throw 'The downloaded release file exceeds its expected size.'}
   $output.Write($buffer,0,$count)
   Publish-GitHubProgress $Shared ($Asset.name+' | '+[Math]::Round($done/1GB,2)+' / '+[Math]::Round([long]$Asset.size/1GB,2)+' GiB') (100.0*$done/[long]$Asset.size)
  }
  $output.Dispose();$output=$null
  if($done-ne[long]$Asset.size-or(Get-FileSha $temporary)-cne$Asset.digest.Substring(7)){throw 'Downloaded update checksum mismatch; installed software is unchanged.'}
  [IO.File]::Move($temporary,$Target)
 }finally{if($output){$output.Dispose()};if($stream){$stream.Dispose()};if($response){$response.Dispose()};$client.Dispose()}
}
function Join-GitHubBundle($Bundle,[string]$Folder,$Shared){
 [void][IO.Directory]::CreateDirectory($Folder);$m=$Bundle.Target
 foreach($part in $m.parts){Receive-GitHubAsset (Get-GitHubAsset $Bundle.Release $part.name) (Join-Path $Folder $part.name) $Shared}
 $archive=Join-Path $Folder $m.archive;$output=[IO.File]::Open($archive,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
 try{
  foreach($part in $m.parts){Assert-GitHubContinue $Shared;Publish-GitHubProgress $Shared ('Joining verified '+$part.name);$input=[IO.File]::OpenRead((Join-Path $Folder $part.name));try{$buffer=New-Object byte[] (1MB);while(($count=$input.Read($buffer,0,$buffer.Length))-gt0){Assert-GitHubContinue $Shared;$output.Write($buffer,0,$count)}}finally{$input.Dispose()}}
 }finally{$output.Dispose()}
 if(([IO.FileInfo]$archive).Length-ne[long]$m.archive_bytes-or(Get-FileSha $archive)-cne$m.archive_sha256){throw 'Combined update archive checksum differs.'}
 return $archive
}
function New-GitHubVerifiedUpdate($Plan,$Shared=$null){
 if(-not$Plan.Available){throw 'No newer update is selected.'}
 $root=$Plan.Root;$workRoot=Get-UpdateWorkRoot $root
 if(([IO.DriveInfo]::new([IO.Path]::GetPathRoot($workRoot))).AvailableFreeSpace-lt[long]$Plan.RequiredBytes){throw 'Not enough free space to download, verify and retain rollback copies. Existing software is unchanged.'}
 $baseRows=@();$targetRows=@()
 foreach($bundle in $Plan.Bundles){$baseRows+=@(Get-GitHubMembers $bundle.Base);$targetRows+=@(Get-GitHubMembers $bundle.Target)}
 $base=Read-Inventory $baseRows;$target=Read-Inventory $targetRows;$index=0
 foreach($row in $base.Values){$index++;Publish-GitHubProgress $Shared ('Checking installed file '+$index+' / '+$base.Count) (100.0*$index/$base.Count);if(-not(Test-FilePin (Get-SafePath $root $row.path) $row)){throw ('Installed release differs: '+$row.path+'. No update was installed.')}}
 $science='Software Core/Application/Runtime/Assets/linux-science/scientific.qcow2'
 if($base.ContainsKey($science)-and$target.ContainsKey($science)-and$base[$science].sha256-cne$target[$science].sha256){
  $state=Join-Path $root 'User Data/RuntimeData'
  if([IO.Directory]::Exists($state)){
   foreach($file in [IO.Directory]::EnumerateFiles($state,'active.json',[IO.SearchOption]::AllDirectories)){
    if($file-match'[\\/]packages[\\/]active\.json$'){throw 'A locally activated package generation is present. Roll it back in Package updates before replacing its base runtime. Its settings and files were preserved.'}
   }
  }
 }
 $work=Join-Path $workRoot ('github-'+[Guid]::NewGuid().ToString('N'));[void][IO.Directory]::CreateDirectory($work)
 $payload=Join-Path $work 'payload';$verified=0
 foreach($bundle in $Plan.Bundles){
  $archive=Join-GitHubBundle $bundle (Join-Path $work $(if($bundle.Sources){'sources'}else{'core'})) $Shared
  $inventory=Read-Inventory @(Get-GitHubMembers $bundle.Target);$seen=@{}
  $zip=[IO.Compression.ZipFile]::OpenRead($archive)
  try{
   foreach($entry in $zip.Entries){
    Assert-GitHubContinue $Shared
    if($entry.FullName.EndsWith('/')){throw 'Unexpected directory member in release archive.'}
    $name=$entry.FullName
    if(-not$inventory.ContainsKey($name)-or$seen.ContainsKey($name)-or(($entry.ExternalAttributes-shr16)-band0xf000)-eq0xa000){throw 'Unexpected, duplicate or linked release member.'}
    $row=$inventory[$name];if($entry.Length-ne[long]$row.bytes){throw 'Release member length differs.'}
    $stream=$entry.Open();$hash=[Security.Cryptography.SHA256]::Create();$output=$null
    try{
     $changed=-not$base.ContainsKey($name)-or$base[$name].sha256-cne$row.sha256-or[long]$base[$name].bytes-ne[long]$row.bytes
     if($changed){$dest=Get-SafePath $payload $name;[void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest));$output=[IO.File]::Open($dest,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)}
     $buffer=New-Object byte[] (1MB);$counted=0L
     while(($count=$stream.Read($buffer,0,$buffer.Length))-gt0){Assert-GitHubContinue $Shared;$counted+=$count;[void]$hash.TransformBlock($buffer,0,$count,$null,0);if($output){$output.Write($buffer,0,$count)}}
     [void]$hash.TransformFinalBlock([byte[]]@(),0,0)
     $actual=[BitConverter]::ToString($hash.Hash).Replace('-','').ToLowerInvariant()
     if($actual-cne$row.sha256-or$counted-ne[long]$row.bytes){throw 'Release member checksum differs.'}
    }finally{if($output){$output.Dispose()};$hash.Dispose();$stream.Dispose()}
    $seen[$name]=$true;$verified++;Publish-GitHubProgress $Shared ('Verified release file '+$verified+' / '+$target.Count) (100.0*$verified/$target.Count)
   }
   if($seen.Count-ne$inventory.Count){throw 'Release archive is incomplete.'}
  }finally{$zip.Dispose()}
 }
 $manifest=[ordered]@{Schema='bra-local-update-1';Kind='full';Release=('release'+([DateTime]::UtcNow.ToString('yyyyMMddHHmmss')));BaseRelease=$Plan.Installed;PayloadPrefix='payload/';BaseFiles=$baseRows;TargetFiles=$targetRows}
 Write-DurableJson (Join-Path $work 'UPDATE-MANIFEST.json') $manifest
 $update=Join-Path $work 'verified-update.zip';$zip=[IO.Compression.ZipFile]::Open($update,[IO.Compression.ZipArchiveMode]::Create)
 try{
  [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,(Join-Path $work 'UPDATE-MANIFEST.json'),'UPDATE-MANIFEST.json',[IO.Compression.CompressionLevel]::Optimal)
  if([IO.Directory]::Exists($payload)){
   foreach($file in [IO.Directory]::EnumerateFiles($payload,'*',[IO.SearchOption]::AllDirectories)){
    Assert-GitHubContinue $Shared;$name=$file.Substring($payload.Length+1).Replace('\','/')
    [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,$file,('payload/'+$name),[IO.Compression.CompressionLevel]::Optimal)
   }
  }
 }finally{$zip.Dispose()}
 return [pscustomobject]@{Archive=$update;Sha256=(Get-FileSha $update);Root=$root;Release=$Plan.Latest;VerifiedFiles=$verified}
}
function Start-GitHubUpdaterTask($State,[string]$Action){
 $shared=[hashtable]::Synchronized(@{Message='Starting';Percent=0;Cancel=$false;Done=$false;Error='';Result=$null})
 $worker=[PowerShell]::Create()
 $script={param($Path,$Action,$Root,$Plan,$Prepared,$Shared)
  try{
   . $Path
   $Shared.Result=switch($Action){
    'check'{Get-GitHubUpdatePlan $Root $Shared}
    'download'{New-GitHubVerifiedUpdate $Plan $Shared}
    'install'{Install-LocalUpdate $Root $Prepared.Archive $Prepared.Sha256}
   }
  }catch{$Shared.Error=$_.Exception.Message}finally{$Shared.Done=$true}
 }
 [void]$worker.AddScript($script.ToString()).AddArgument((Get-Command Start-GitHubUpdaterTask).ScriptBlock.File).AddArgument($Action).AddArgument($State.Root).AddArgument($State.Plan).AddArgument($State.Prepared).AddArgument($shared)
 $State.Shared=$shared;$State.Worker=$worker;$State.Action=$Action;$State.Async=$worker.BeginInvoke()
}
function Show-GitHubUpdater{
 Add-Type -AssemblyName System.Windows.Forms
 Add-Type -AssemblyName System.Drawing
 $form=[Windows.Forms.Form]::new();$form.Text='Update whole software from GitHub';$form.Size=[Drawing.Size]::new(690,360);$form.StartPosition='CenterScreen'
 $label=[Windows.Forms.Label]::new();$label.SetBounds(18,18,638,62);$label.Text='Checks your published Portable release, including its bundled scientific packages. User Data and result folders are preserved. Close the main application normally before installing.';$form.Controls.Add($label)
 $text=[Windows.Forms.TextBox]::new();$text.Multiline=$true;$text.ReadOnly=$true;$text.ScrollBars='Vertical';$text.SetBounds(18,86,638,112);$form.Controls.Add($text)
 $progress=[Windows.Forms.ProgressBar]::new();$progress.SetBounds(18,210,638,22);$form.Controls.Add($progress)
 $check=[Windows.Forms.Button]::new();$check.Text='Check GitHub';$check.SetBounds(18,250,150,34);$form.Controls.Add($check)
 $apply=[Windows.Forms.Button]::new();$apply.Text='Download update';$apply.Enabled=$false;$apply.SetBounds(180,250,180,34);$form.Controls.Add($apply)
 $cancel=[Windows.Forms.Button]::new();$cancel.Text='Cancel';$cancel.Enabled=$false;$cancel.SetBounds(372,250,120,34);$form.Controls.Add($cancel)
 $state=[pscustomobject]@{Root=(Resolve-UpdateInstallRoot $InstallRoot);Form=$form;Text=$text;Progress=$progress;Check=$check;Apply=$apply;Cancel=$cancel;Plan=$null;Prepared=$null;Shared=$null;Worker=$null;Async=$null;Action=''}
 $form.Tag=$state
 $check.Add_Click({$s=$this.FindForm().Tag;$s.Check.Enabled=$false;$s.Apply.Enabled=$false;$s.Prepared=$null;$s.Cancel.Enabled=$true;Start-GitHubUpdaterTask $s 'check'})
 $apply.Add_Click({
  $s=$this.FindForm().Tag
  if($s.Prepared){
   try{Assert-Idle $s.Root}catch{$s.Text.Text=$_.Exception.Message;return}
   $s.Action='install';$s.Cancel.Enabled=$false
  }else{$s.Action='download';$s.Cancel.Enabled=$true}
  $s.Check.Enabled=$false;$s.Apply.Enabled=$false;Start-GitHubUpdaterTask $s $s.Action
 })
 $cancel.Add_Click({$s=$this.FindForm().Tag;if($s.Shared){$s.Shared.Cancel=$true;$s.Text.Text='Cancelling; the installed software is unchanged.'}})
 $timer=[Windows.Forms.Timer]::new();$timer.Interval=200;$timer.Tag=$state
 $timer.Add_Tick({
  $s=$this.Tag
  if(-not$s.Shared){return}
  $s.Text.Text=$s.Shared.Message;$s.Progress.Value=[int]$s.Shared.Percent
  if(-not$s.Shared.Done){return}
  try{[void]$s.Worker.EndInvoke($s.Async)}finally{$s.Worker.Dispose();$s.Worker=$null}
  $s.Cancel.Enabled=$false;$s.Check.Enabled=$true
  if($s.Shared.Error){$s.Text.Text=$s.Shared.Error;$s.Apply.Enabled=($null-ne$s.Prepared)}
  elseif($s.Action-ceq'check'){$s.Plan=$s.Shared.Result;$s.Prepared=$null;$s.Text.Text=$s.Plan.Message;$s.Apply.Text='Download update';$s.Apply.Enabled=$s.Plan.Available}
  elseif($s.Action-ceq'download'){$s.Prepared=$s.Shared.Result;$s.Text.Text='Download and every release file verified. Save your work and close Portable normally, then install. Verified backups and rollback are retained.';$s.Apply.Text='Install verified update';$s.Apply.Enabled=$true}
  else{$s.Text.Text='Software update verified. Close this window and reopen Bacterial RNA Analysis.exe.';$s.Apply.Enabled=$false;$s.Prepared=$null}
  $s.Shared=$null
 })
 $form.Add_FormClosing({param($sender,$eventArgs)if($sender.Tag.Worker){$eventArgs.Cancel=$true;$sender.Tag.Text.Text='Wait for the operation to finish, or cancel the download first. Do not interrupt installation.'}})
 $timer.Start()
 try{[void]$form.ShowDialog()}finally{$timer.Stop();$timer.Dispose();$form.Dispose()}
}
if($MyInvocation.InvocationName-ne'.'){
 if($CheckOnly){Get-GitHubUpdatePlan $InstallRoot|ConvertTo-Json -Depth 30}
 else{Show-GitHubUpdater}
}
