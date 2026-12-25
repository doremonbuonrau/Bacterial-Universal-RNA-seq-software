[CmdletBinding()]
param([string]$ProductRoot,[string]$StateRoot,[ValidateSet('UI','Check','Build','Activate','Rollback')][string]$Action='UI',[string]$JobRoot,[string]$RequestPath)
$ErrorActionPreference='Stop'
foreach($module in @('Microsoft.PowerShell.Utility','Microsoft.PowerShell.Management','Microsoft.PowerShell.Security','CimCmdlets')){Import-Module (Join-Path $env:SystemRoot ('System32\WindowsPowerShell\v1.0\Modules\'+$module+'\'+$module+'.psd1'))}
if(-not $ProductRoot){$ProductRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))}
if(-not $StateRoot -and $env:BRA_NATIVE_STATE_ROOT){$StateRoot=$env:BRA_NATIVE_STATE_ROOT}
$ProductRoot=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
$script:PackageToolRoot=$PSScriptRoot
$script:PackageOfflineHosts=@{}
$script:ApprovedPackages=@('ca-certificates','certifi','tzdata','pip','setuptools','wheel','packaging','requests','urllib3','idna','charset-normalizer','r-askpass','r-cli','r-crayon','r-pkgconfig','r-prettyunits','r-rappdirs')
function Package-Sha([string]$Path){$s=[IO.File]::OpenRead($Path);$h=[Security.Cryptography.SHA256]::Create();try{return ([BitConverter]::ToString($h.ComputeHash($s))).Replace('-','').ToLowerInvariant()}finally{$s.Dispose();$h.Dispose()}}
function Write-PackageJson([string]$Path,$Value){
 Assert-PackagePath $Path
 [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path))
 $tmp=$Path+'.'+[Guid]::NewGuid().ToString('N')+'.new'
 $b=[Text.Encoding]::UTF8.GetBytes(($Value|ConvertTo-Json -Depth 50))
 $s=[IO.File]::Open($tmp,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
 try {
  try {$s.Write($b,0,$b.Length);$s.Flush($true)} finally {$s.Dispose()}
  if(-not [IO.File]::Exists($Path)){
   try {[IO.File]::Move($tmp,$Path);return}
   catch [IO.IOException] {if(-not [IO.File]::Exists($Path)){throw}}
  }
  [IO.File]::Replace($tmp,$Path,[NullString]::Value)
 } finally {[IO.File]::Delete($tmp)}
}
function Read-PackageJson([string]$Path){Assert-PackagePath $Path;if(([IO.FileInfo]$Path).Length -gt 48MB){throw 'Package record exceeds limit'};return ([IO.File]::ReadAllText($Path)|ConvertFrom-Json)}
function Assert-PackagePath([string]$Path){
 $walk=[IO.Path]::GetFullPath($Path)
 while($walk){if(([IO.File]::Exists($walk)-or[IO.Directory]::Exists($walk))-and([IO.File]::GetAttributes($walk)-band[IO.FileAttributes]::ReparsePoint)){throw 'Linked package workspace refused'};$walk=[IO.Path]::GetDirectoryName($walk)}
}
function Quote-PackageArgument([AllowEmptyString()][string]$Value){if($null-eq$Value-or$Value.Contains([char]0)){throw 'Invalid argument'};if($Value-cmatch'^[A-Za-z0-9_./:\\=+-]+$'){return $Value};$v=[regex]::Replace($Value,'(\\*)"','$1$1\"');return '"'+[regex]::Replace($v,'(\\+)$','$1$1')+'"'}
function Invoke-PackageProcess([string]$Exe,[string[]]$Arguments,[int]$Timeout=1800000){
 $i=[Diagnostics.ProcessStartInfo]::new();$i.FileName=$Exe;$i.Arguments=($Arguments|ForEach-Object{Quote-PackageArgument $_})-join' ';$i.UseShellExecute=$false;$i.CreateNoWindow=$true;$i.RedirectStandardOutput=$true;$i.RedirectStandardError=$true;$i.StandardOutputEncoding=[Text.UTF8Encoding]::new($false);$i.StandardErrorEncoding=$i.StandardOutputEncoding
 $p=[Diagnostics.Process]::new();$p.StartInfo=$i
 try{if(-not$p.Start()){throw 'Package process failed to start'};$o=$p.StandardOutput.ReadToEndAsync();$e=$p.StandardError.ReadToEndAsync();if(-not$p.WaitForExit($Timeout)){$p.Kill();$p.WaitForExit();throw 'Owned package process timed out'};if($p.ExitCode){throw ($e.Result+$o.Result)};return $o.Result}finally{$p.Dispose()}
}
function Package-Progress([string]$Message){if($JobRoot){Write-PackageJson (Join-Path $JobRoot 'progress.json') @{message=$Message;utc=[DateTime]::UtcNow.ToString('o')}}}
function Assert-PackageContinue{if($JobRoot-and[IO.File]::Exists((Join-Path $JobRoot 'CANCEL'))){throw 'Package operation cancelled; active runtime preserved'}}
function Get-PackageNativeProduct {
 if([IO.File]::Exists((Join-Path $ProductRoot 'Application\Runtime\runtime-manifest.json'))){return $ProductRoot}
 $candidate=Join-Path (Split-Path -Parent $ProductRoot) 'Bacterial RNA Analysis - Portable Polished'
 if([IO.File]::Exists((Join-Path $candidate 'Application\Runtime\runtime-manifest.json'))){return $candidate}
 return ''
}
function Initialize-PackageNative {
 $selectedProduct=$ProductRoot
 $native=Get-PackageNativeProduct;if(-not$native){throw 'Bundled runtime is not installed beside this reference edition'}
 if((Package-Sha (Join-Path $native 'Application\Runtime\Support\qualified_runtime_admission.ps1'))-cne'2d64ad95465d7875b75bb50fd05779e71d3fd1835ceec1eae3b902ce50ad175a'){throw 'Qualified package runtime loader identity differs'}
 . (Join-Path $native 'Application\Runtime\Support\native_runtime_bootstrap.ps1') -StateRoot $StateRoot
 $ProductRoot=$selectedProduct
 Assert-BraPackageWorker (Join-Path $script:PackageToolRoot 'package_worker.py')
 return $native
}
function Get-PackageRegisteredDistros {
 $key='HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
 if(Test-Path -LiteralPath $key){Get-ChildItem -LiteralPath $key|ForEach-Object{[string](Get-ItemProperty -LiteralPath $_.PSPath).DistributionName}}
}
function Test-PackageReferenceAvailable([string]$ReferenceProduct){
 return ([IO.File]::Exists((Join-Path $ReferenceProduct 'Application\App\environment\run_in_environment.sh'))-and@(Get-PackageRegisteredDistros).Count-gt0)
}
function Get-PackageDistro {
 $rows=@(Get-PackageRegisteredDistros)
 if($rows -contains 'OpDetect-Ubuntu'){return 'OpDetect-Ubuntu'}
 if(@($rows).Count -eq 1){return [string]$rows[0]}
 throw 'Select the reference WSL distribution deliberately; no unique existing distribution was found'
}
function Convert-PackageWslPath([string]$Distro,[string]$Path){return (Invoke-PackageProcess 'wsl.exe' @('-d',$Distro,'-u','root','--','wslpath','-u',$Path) 30000).Trim()}
function Invoke-PackageReference([string]$Distro,[string[]]$Arguments){
 if((Package-Sha (Join-Path $script:PackageToolRoot 'package_worker.py'))-cne'26694486733e34c5c615ae320f524dbcf31788ba47de1d9e656acd557c2b9671'){throw 'Package worker identity differs'}
 $worker=Convert-PackageWslPath $Distro (Join-Path $script:PackageToolRoot 'package_worker.py')
 return Invoke-PackageProcess 'wsl.exe' (@('-d',$Distro,'-u','root','--','/root/.local/share/prok-rnaseq/miniforge3/envs/prok-rnaseq/bin/python','-B',$worker)+$Arguments)
}
function Get-PackageCatalog([switch]$LocalOnly) {
 $catalog=Read-PackageJson (Join-Path $script:PackageToolRoot 'package-catalog.json')
 if(-not[IO.File]::Exists((Join-Path $ProductRoot 'Application\Runtime\runtime-manifest.json'))){
  if($LocalOnly){return @($catalog.packages)}
  $distro=Get-PackageDistro;$live=(Invoke-PackageReference $distro @('inventory','--mode','reference'))|ConvertFrom-Json
  $entries=@();foreach($env in $live){foreach($p in $env.packages){$owner='';if([string]$p.url -match '^https://conda\.anaconda\.org/(conda-forge|bioconda)/'){$owner=$Matches[1]};$entries+=,[pscustomobject]@{environment=$env.environment;name=$p.name;version=$p.version;provider='conda';owner=$owner;build=$p.build}}}
  return @($entries)+@($catalog.packages|Where-Object{$_.provider -ne 'conda'})
 }
 $active=Join-Path $StateRoot 'packages\active.json'
 if([IO.File]::Exists($active)){
  $r=Read-PackageJson $active;if($r.generation -cnotmatch '^[a-f0-9]{32}$'){throw 'Invalid active package record'}
  $qpath=if($r.PSObject.Properties['receipt_path']){[string]$r.receipt_path}else{Join-Path $StateRoot ('packages\generations\'+$r.generation+'\qualified.json')}
  if((Package-Sha $qpath)-cne$r.receipt_sha256){throw 'Active package record changed'}
  $q=Read-PackageJson $qpath
  foreach($env in $q.environments){foreach($pkg in $env.packages){foreach($row in $catalog.packages){if($row.environment -ceq $env.name -and $row.name -ceq $pkg.name){$row.version=$pkg.version;if($pkg.PSObject.Properties['build']){$row|Add-Member NoteProperty build $pkg.build -Force}}}}}
 }
 return @($catalog.packages)
}
function New-PackageMetadataRequest([Uri]$Url){return [Net.HttpWebRequest]::Create($Url)}
function Register-PackageNetworkFailure([Uri]$Url,$ErrorRecord){
 $failure=$ErrorRecord.Exception
 while($failure -and $failure -isnot [Net.WebException]){$failure=$failure.InnerException}
 if($failure -and $failure.Status -cin @([Net.WebExceptionStatus]::NameResolutionFailure,[Net.WebExceptionStatus]::ProxyNameResolutionFailure,[Net.WebExceptionStatus]::ConnectFailure,[Net.WebExceptionStatus]::Timeout,[Net.WebExceptionStatus]::ConnectionClosed,[Net.WebExceptionStatus]::ReceiveFailure,[Net.WebExceptionStatus]::SendFailure)){$script:PackageOfflineHosts[$Url.Host]=$failure.Message}
}
function Get-OfficialPackageMetadata([string]$Url,[ValidateSet('Json','Text','Gzip','CondaVersion')][string]$Format='Json'){
 $uri=[Uri]$Url;$allowed=@('api.anaconda.org','pypi.org','cloud.r-project.org','bioconductor.org')
 if($uri.Scheme -cne 'https'-or$uri.Host -cnotin$allowed-or$uri.UserInfo-or$uri.Port-ne443){throw 'Unapproved package metadata source'}
 $cache=Join-Path $StateRoot 'packages\metadata';Assert-PackagePath $cache;[void][IO.Directory]::CreateDirectory($cache)
 $h=[Security.Cryptography.SHA256]::Create();try{$key=([BitConverter]::ToString($h.ComputeHash([Text.Encoding]::UTF8.GetBytes($Url)))).Replace('-','').ToLowerInvariant()}finally{$h.Dispose()}
 $path=Join-Path $cache ($key+'.json')
 Assert-PackagePath $path
 if([IO.File]::Exists($path)){
  try {
   $old=Read-PackageJson $path
   $timestamp=[DateTimeOffset]::MinValue
   $parsed=[DateTimeOffset]::TryParse([string]$old.utc,[Globalization.CultureInfo]::InvariantCulture,[Globalization.DateTimeStyles]::AssumeUniversal,[ref]$timestamp)
   $age=([DateTimeOffset]::UtcNow-$timestamp).TotalHours
   $formatMatches=-not $old.PSObject.Properties['format'] -or $old.format -ceq $Format
   $shapeMatches=$false
   if($Format -ceq 'CondaVersion'){$shapeMatches=$null -ne $old.value -and $old.value.PSObject.Properties['latest_version'] -and $old.value.latest_version -is [string] -and $old.value.latest_version -cmatch '^[A-Za-z0-9_.+~-]{1,128}$'}
   elseif($Format -in @('Text','Gzip')){$shapeMatches=$old.value -is [string]}
   else{$shapeMatches=$old.value -is [pscustomobject] -or $old.value -is [array]}
   if($old.url -ceq$Url -and $parsed -and $age -ge 0 -and $age -lt 6 -and $formatMatches -and $shapeMatches){return $old.value}
  } catch { } # Damaged or incomplete cache is refreshed from the official source.
 }
 if($script:PackageOfflineHosts.ContainsKey($uri.Host)){throw ('Package source unavailable during this check; retry later: '+$script:PackageOfflineHosts[$uri.Host])}
 try{
 [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12
 $request=New-PackageMetadataRequest $uri;$request.AllowAutoRedirect=$false;$request.Timeout=30000;$request.ReadWriteTimeout=30000;$request.UserAgent='Bacterial-RNA-Package-Maintenance/1'
 $response=$request.GetResponse();$stream=$response.GetResponseStream();$memory=[IO.MemoryStream]::new()
 try{
  if([int]$response.StatusCode-ne200){throw 'Package metadata response was not successful'};if($Format-ceq'Gzip'){$stream=[IO.Compression.GzipStream]::new($stream,[IO.Compression.CompressionMode]::Decompress)};$buffer=New-Object byte[] 65536;$value=$null
  while(($n=$stream.Read($buffer,0,$buffer.Length))-gt0){
   Assert-PackageContinue;if($memory.Length+$n-gt32MB){throw 'Package metadata exceeds limit'};$memory.Write($buffer,0,$n)
   if($Format-ceq'CondaVersion'){
    $header=[Text.Encoding]::UTF8.GetString($memory.ToArray())
    if($header-match'"latest_version"\s*:\s*"([A-Za-z0-9_.+~-]{1,128})"'){$value=@{latest_version=$Matches[1]};break}
    if($memory.Length-gt4MB){throw 'Package version missing from bounded metadata header'}
   }
  }
  if($Format-ceq'CondaVersion'){if(-not$value){throw 'Package version was not supplied by the official index'}}
  else{$value=[Text.Encoding]::UTF8.GetString($memory.ToArray());if($Format-ceq'Json'){$value=$value|ConvertFrom-Json}}
 }
 finally{$stream.Dispose();$memory.Dispose();$response.Dispose()}
 Write-PackageJson $path @{url=$Url;utc=[DateTimeOffset]::UtcNow.ToString('o');format=$Format;value=$value}
 return $value
 }catch{Register-PackageNetworkFailure $uri $_;throw}
}
function Get-RPackageIndex([string]$Url){
 $text=Get-OfficialPackageMetadata $Url 'Gzip';$index=@{}
 foreach($block in ($text -split '\r?\n\r?\n')){if($block-match'(?m)^Package: ([^\r\n]+)\r?$'){$name=$Matches[1];if($block-match'(?m)^Version: ([^\r\n]+)\r?$'){$index[$name]=$Matches[1]}}}
 return $index
}
function Compare-PackageVersion([string]$Latest,[string]$Current){
 $a=$null;$b=$null
 if([version]::TryParse($Latest,[ref]$a)-and[version]::TryParse($Current,[ref]$b)){return $a.CompareTo($b)}
 if($Latest -match '^(20\d\d)([a-z])$'){$ay=[int]$Matches[1];$al=[int][char]$Matches[2];if($Current -match '^(20\d\d)([a-z])$'){return (($ay*100+$al).CompareTo(([int]$Matches[1]*100+[int][char]$Matches[2])))}}
 if($Latest -ceq$Current){return 0};return $null
}
function Get-PackageInventoryStamp {
 $catalog=Join-Path $script:PackageToolRoot 'package-catalog.json'
 $manifest=Join-Path $ProductRoot 'Application\Runtime\runtime-manifest.json'
 $active=Join-Path $StateRoot 'packages\active.json'
 $pins=foreach($file in $catalog,$manifest,$active){
  Assert-PackagePath $file
  if([IO.File]::Exists($file)){Package-Sha $file}else{'missing'}
 }
 return ($ProductRoot.ToUpperInvariant()+'|'+($pins -join '|'))
}
function Get-OnlinePackageUpdates {
 $inventoryStamp=Get-PackageInventoryStamp
 $script:PackageOfflineHosts=@{}
 $rows=Get-PackageCatalog;$lookup=@{};$result=@();$index=0
 foreach($p in $rows){
  Assert-PackageContinue;$index++;Package-Progress ("Checking package $index/$($rows.Count): $($p.name)")
  $latest='';$status='';$note='';$source='';$eligible=$false
  try{
   if($p.name -cnotmatch '^[A-Za-z0-9_.-]+$'){throw 'Invalid installed package name'}
   if($p.provider -ceq'conda'){
    if($p.owner -cnotin@('conda-forge','bioconda')){throw 'Package origin requires manual review'}
    $source='https://api.anaconda.org/package/'+$p.owner+'/'+$p.name
    if(-not$lookup.ContainsKey($source)){$lookup[$source]=Get-OfficialPackageMetadata $source 'CondaVersion'};$latest=[string]$lookup[$source].latest_version
   }elseif($p.provider -ceq'pypi'){
    $source='https://pypi.org/pypi/'+$p.name+'/json'
    if(-not$lookup.ContainsKey($source)){$lookup[$source]=Get-OfficialPackageMetadata $source};$latest=[string]$lookup[$source].info.version
   }elseif($p.provider-cin@('cran','bioconductor')){
    if($p.provider-ceq'cran'){$source='https://cloud.r-project.org/src/contrib/PACKAGES.gz'}
    else{
     $config='https://bioconductor.org/config.yaml';if(-not$lookup.ContainsKey($config)){$lookup[$config]=Get-OfficialPackageMetadata $config 'Text'}
     if($lookup[$config]-notmatch'(?m)^release_version:\s*[^0-9]*(3\.\d+)'){throw 'Bioconductor release metadata missing'}
     $source='https://bioconductor.org/packages/'+$Matches[1]+'/bioc/src/contrib/PACKAGES.gz'
    }
    if(-not$lookup.ContainsKey($source)){$lookup[$source]=Get-RPackageIndex $source};$latest=[string]$lookup[$source][[string]$p.name]
    if(-not$latest){throw 'Package is absent from the current upstream index; preserve its pinned version'}
   }else{$status='Source contract held';$note='This source package has no compatible public package-index update';$source=[string]$p.provider}
   if($p.provider-cin@('conda','pypi')-and-not$latest){throw 'Upstream metadata did not provide a version'}
   if($latest){
    $cmp=Compare-PackageVersion $latest ([string]$p.version)
    if($null-eq$cmp){$status='Version review required';$note='Upstream version uses a different version scheme'}
    elseif($cmp-le0){$status=if($cmp-eq0){'Version current'}else{'Installed version newer than index'};$note='Solver still checks dependency/build compatibility before installation'}
    elseif($p.provider -ceq'conda'-and$p.name -cin$script:ApprovedPackages){$status='Update candidate';$note='Compatibility and unchanged scientific files checked in an isolated copy';$eligible=$true}
    else{$status='Scientific qualification required';$note='Newer version found; numerical/model packages stay pinned for reliable results'}
   }
  }catch{$status='Check failed';$note=$_.Exception.Message}
  $result+=,[pscustomobject]@{environment=$p.environment;name=$p.name;installed=[string]$p.version;latest=$latest;status=$status;eligible=$eligible;note=$note;source=$source}
 }
 if($inventoryStamp -cne (Get-PackageInventoryStamp)){throw 'The installed package inventory changed during the check. Check online again.'}
 return @{schema=1;status='checked';utc=[DateTime]::UtcNow.ToString('o');packages=$result;inventory_stamp=$inventoryStamp;scientific_analyses=0}
}
function Assert-PackageIdle([string]$NativeProduct){
 $roots=@($NativeProduct,(Join-Path (Split-Path -Parent $NativeProduct) 'Bacterial RNA Analysis - Polished'))
 foreach($p in @(Get-CimInstance Win32_Process)){
  if($p.ProcessId-eq$PID-or($p.Name-match'^(powershell|pwsh)\.exe$'-and$p.CommandLine-and$p.CommandLine.Contains((Join-Path $script:PackageToolRoot 'Package-Maintenance.ps1')))){continue}
  foreach($root in $roots){if(($p.ExecutablePath-and$p.ExecutablePath.StartsWith($root+'\',[StringComparison]::OrdinalIgnoreCase))-or($p.Name-match'^(powershell|pwsh)\.exe$'-and$p.CommandLine-and$p.CommandLine.Contains($root))){throw 'Close the application and analysis workers normally before activating packages'}}
 }
}
function Get-PackageDistroStoragePath([string]$Distro){
 $rows=@(Get-ChildItem -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'|ForEach-Object{Get-ItemProperty -LiteralPath $_.PSPath}|Where-Object{$_.DistributionName-ceq$Distro})
 if($rows.Count-ne1-or-not$rows[0].BasePath){throw 'Cannot verify the Windows drive storing the reference WSL disk'}
 $path=[string]$rows[0].BasePath
 if($path.StartsWith('\\?\')){$path=$path.Substring(4)}
 return [IO.Path]::GetFullPath($path)
}
function Assert-PackageReferenceSpace([string]$Distro){
 $estimate=(Invoke-PackageReference $Distro @('reference-space'))|ConvertFrom-Json
 if($estimate.schema-ne1-or[long]$estimate.copy_bytes-lt0-or[long]$estimate.copy_bytes-gt1TB){throw 'Invalid reference storage estimate'}
 $path=Get-PackageDistroStoragePath $Distro
 $drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($path))
 $required=[long]$estimate.copy_bytes*2+2GB
 if($drive.AvailableFreeSpace-lt$required){throw 'Insufficient Windows-host free space for paired reference maintenance. Original environments are unchanged; no candidate will be started.'}
 return @{host_drive=$drive.Name;required_bytes=$required;available_bytes=$drive.AvailableFreeSpace}
}

function Build-PackageCandidate($Request){
 $native=. Initialize-PackageNative;$runtime=$null
 $referenceProduct=if($ProductRoot-cne$native){$ProductRoot}else{Join-Path (Split-Path -Parent $native) 'Bacterial RNA Analysis - Polished'}
 $paired=Test-PackageReferenceAvailable $referenceProduct;$distro=''
 if($paired){$distro=Get-PackageDistro;[void](Assert-PackageReferenceSpace $distro)}
 try{
  Package-Progress 'Copying and verifying the current runtime. The working installation stays unchanged.'
  $runtime=Start-BraNativeRuntimeWorker -DedicatedWorker -CpuProfile core -NetworkProfile online -PackageBuild -AssertContinue {Assert-PackageContinue}
  $build=$runtime.PackageBuild;$base=$runtime.PackageBaseSha;$local=Join-Path $StateRoot ('package-requests\'+$build.Generation);[void][IO.Directory]::CreateDirectory($local)
  Copy-Item -LiteralPath (Join-Path $script:PackageToolRoot 'package_worker.py') -Destination (Join-Path $local 'package_worker.py')
  Write-PackageJson (Join-Path $local 'request.json') @{mode='native';generation=$build.Generation;selected=$Request.selected}
  $r=Invoke-BraRuntimeScript $runtime.Session "mkdir -p /home/bra/work/files`n";if($r.ExitCode){throw $r.Stderr}
  foreach($p in @((Join-Path $local 'package_worker.py'),(Join-Path $local 'request.json'))){$r=Send-BraRuntimeFile $runtime.Session $p '/home/bra/work/files' {Assert-PackageContinue};if($r.ExitCode){throw $r.Stderr}}
  Package-Progress 'Resolving dependencies, downloading verified packages and validating the isolated runtime.'
  $r=Invoke-BraRuntimeScript -Session $runtime.Session -Script "/home/bra/bra-build/envs/prok-rnaseq/bin/python -B /home/bra/work/files/package_worker.py install --request /home/bra/work/files/request.json`n" -TimeoutMilliseconds 3600000 -AssertContinue {Assert-PackageContinue}
  [IO.File]::WriteAllText((Join-Path $JobRoot 'native.stdout.log'),$r.Stdout);[IO.File]::WriteAllText((Join-Path $JobRoot 'native.stderr.log'),$r.Stderr)
  if($r.ExitCode){throw ('Package installation stopped; candidate retained. '+$r.Stderr)}
  $resultPath=Join-Path (Get-BraNativeStorageRoot) ('transfers\packages-'+$build.Generation+'.json');[void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($resultPath))
  [void](Receive-BraRuntimeFile $runtime.Session ('/home/bra/work/package-maintenance/'+$build.Generation+'/result.json') $resultPath {Assert-PackageContinue})
  $validation=Read-PackageJson $resultPath;$clean=Stop-BraNativeRuntimeWorker $runtime -DiscardScratch;$runtime=$null
  $qualified=Complete-BraPackageBuild $build $base $validation $clean
  if($paired){
   Package-Progress 'Preparing the matching Polished reference package set.'
   $referenceRequest=Join-Path $local 'reference-request.json';Write-PackageJson $referenceRequest @{mode='reference';generation=$build.Generation;selected=$Request.selected;expected=$qualified.environments}
   $linuxRequest=Convert-PackageWslPath $distro $referenceRequest
   [void](Invoke-PackageReference $distro @('install','--request',$linuxRequest))
  }
  return @{schema=1;status='validated';generation=$build.Generation;base_sha256=$base;paired_reference=$paired;distro=$distro;native_product=$native;qualified_receipt=(Join-Path $build.Folder 'qualified.json');scientific_analyses=0}
 }finally{if($runtime){[void](Stop-BraNativeRuntimeWorker $runtime -DiscardScratch)}}
}
function Activate-PackageCandidate($Request){
 $native=. Initialize-PackageNative;Assert-PackageIdle $native;$lease=Enter-BraNativeRuntimeLease;$refActive=$false;$nativeActive=$false
 $journal=Join-Path (Get-BraPackageDirectory) 'activation-journal.json'
 try{
  if([IO.File]::Exists($journal)){$old=Read-PackageJson $journal;if($old.phase-cnotin@('complete','rolled-back')){throw 'Interrupted activation requires recovery; keep previous runtime and logs'}}
  $current=Get-BraActivePackageImage $Request.base_sha256
  $beforeNative=if($current){$current.Generation}else{$null};$beforeReference=$null
  if($Request.paired_reference){$beforeReference=(Invoke-PackageReference $Request.distro @('state')|ConvertFrom-Json).generation;if($beforeReference-cne$beforeNative){throw 'Polished and Portable package generations differ. Restore the previous update before activation'}}
  $transaction=@{schema=1;generation=$Request.generation;phase='preparing';request=$Request;before_native=$beforeNative;before_reference=$beforeReference}
  Write-PackageJson $journal $transaction
  if($Request.paired_reference){[void](Invoke-PackageReference $Request.distro @('activate-reference','--generation',$Request.generation));$refActive=$true}
  $transaction.phase='reference-active';Write-PackageJson $journal $transaction
  $r=Set-BraActivePackageGeneration $Request.generation $Request.base_sha256;$nativeActive=$true
  $transaction.phase='complete';Write-PackageJson $journal $transaction
  return $r
 }catch{
  $failure=$_
  if(Get-Variable transaction -ErrorAction SilentlyContinue){
   try{[void](Restore-PackageTransaction $transaction);$transaction.phase='rolled-back'}catch{$transaction.phase='recovery-required';$transaction.error=$_.Exception.Message}
   Write-PackageJson $journal $transaction
  }
  throw $failure
 }finally{$lease.Dispose()}
}
function Restore-PackageTransaction($Transaction){
 $active=Join-Path (Get-BraPackageDirectory) 'active.json';$nativeGeneration=if([IO.File]::Exists($active)){(Read-PackageJson $active).generation}else{$null}
 if($nativeGeneration-cne$Transaction.generation-and$nativeGeneration-cne$Transaction.before_native){throw 'A later Portable package update is active; preserve it'}
 $ref=$null
 if($Transaction.request.paired_reference){
  $ref=(Invoke-PackageReference $Transaction.request.distro @('state')|ConvertFrom-Json).generation
  if($ref-cne$Transaction.generation-and$ref-cne$Transaction.before_reference){throw 'A later Polished package update is active; preserve it'}
 }
 if($nativeGeneration-ceq$Transaction.generation){[void](Restore-BraPackageGeneration $Transaction.generation)}
 if($Transaction.request.paired_reference-and$ref-ceq$Transaction.generation){[void](Invoke-PackageReference $Transaction.request.distro @('rollback-reference','--generation',$Transaction.generation))}
 return @{status='rolled-back';generation=$Transaction.generation}
}
function Rollback-PackageCandidate($Request){
 $native=. Initialize-PackageNative;Assert-PackageIdle $native;$lease=Enter-BraNativeRuntimeLease
 try{$journal=Join-Path (Get-BraPackageDirectory) 'activation-journal.json';$transaction=Read-PackageJson $journal;if($transaction.generation-cne$Request.generation){throw 'Rollback request does not match the activation journal'};$result=Restore-PackageTransaction $transaction;$transaction.phase='rolled-back';Write-PackageJson $journal $transaction;return $result}finally{$lease.Dispose()}
}
function Show-PackageMaintenance {
 Add-Type -AssemblyName System.Windows.Forms;Add-Type -AssemblyName System.Drawing;[Windows.Forms.Application]::EnableVisualStyles()
 $form=[Windows.Forms.Form]::new();$form.Text='Package updates';$form.ClientSize=[Drawing.Size]::new(1120,680);$form.MinimumSize=[Drawing.Size]::new(960,600);$form.StartPosition='CenterScreen';$form.AutoScaleMode='Dpi';$form.Font=[Drawing.Font]::new('Segoe UI',9)
 $title=[Windows.Forms.Label]::new();$title.Text='Check online package versions and prepare compatible updates';$title.SetBounds(16,12,1080,28);$title.Font=[Drawing.Font]::new('Segoe UI',13,[Drawing.FontStyle]::Bold);$form.Controls.Add($title)
 $intro=[Windows.Forms.Label]::new();$intro.Text='The current runtime stays available. Numerical/model packages remain pinned; newer scientific versions are listed for separate qualification.';$intro.SetBounds(16,48,1080,42);$intro.Anchor='Top,Left,Right';$form.Controls.Add($intro)
 $grid=[Windows.Forms.DataGridView]::new();$grid.SetBounds(16,96,1088,452);$grid.Anchor='Top,Bottom,Left,Right';$grid.AllowUserToAddRows=$false;$grid.AllowUserToDeleteRows=$false;$grid.RowHeadersVisible=$false;$grid.AutoSizeColumnsMode='Fill'
 $check=[Windows.Forms.DataGridViewCheckBoxColumn]::new();$check.Name='Select';$check.HeaderText='Select';$check.FillWeight=35;[void]$grid.Columns.Add($check)
 foreach($name in @('Environment','Package','Installed','Latest','Status','Details')){$c=[Windows.Forms.DataGridViewTextBoxColumn]::new();$c.Name=$name;$c.HeaderText=$name;$c.ReadOnly=$true;[void]$grid.Columns.Add($c)};$form.Controls.Add($grid)
 $buttons=@();foreach($definition in @(@('Check online',16,135),@('Prepare selected updates',160,205),@('Activate validated update',374,205),@('Restore previous runtime',588,205),@('Open update guide',802,160))){$b=[Windows.Forms.Button]::new();$b.Text=$definition[0];$b.SetBounds($definition[1],562,$definition[2],36);$b.Anchor='Bottom,Left';$form.Controls.Add($b);$buttons+=,$b}
 $buttons[1].Enabled=$false;$buttons[2].Enabled=$false;$buttons[3].Enabled=$false
 $status=[Windows.Forms.Label]::new();$status.SetBounds(16,612,1088,50);$status.Anchor='Bottom,Left,Right';$form.Controls.Add($status)
 try {
  $catalog=@(Get-PackageCatalog -LocalOnly)
  if(-not $catalog.Count){throw 'The managed package catalog is empty.'}
  $reference=-not [IO.File]::Exists((Join-Path $ProductRoot 'Application/Runtime/runtime-manifest.json'))
  $versionSource=if($reference){'Bundled reference catalog'}else{'Local package inventory'}
  if($reference){$grid.Columns['Installed'].HeaderText='Version (reference)'}
  foreach($p in $catalog){
   $n=$grid.Rows.Add($false,$p.environment,$p.name,$p.version,'','Not checked',$p.build)
   $grid.Rows[$n].Cells['Select'].ReadOnly=$true
  }
  $status.Text="$versionSource ($($catalog.Count) packages). Choose Check online to compare versions."
 } catch {$status.Text="Could not load the local package list. $($_.Exception.Message)"}
 $renderCheck={param($result,[bool]$current)
  $grid.Rows.Clear()
  $grid.Columns['Installed'].HeaderText=if($current){'Installed'}else{'Installed at check'}
  foreach($p in $result.packages){
   $n=$grid.Rows.Add($false,$p.environment,$p.name,$p.installed,$p.latest,$p.status,$p.note)
   $grid.Rows[$n].Cells['Select'].ReadOnly=-not ($current -and $p.eligible)
  }
  $buttons[1].Enabled=$current -and @(($result.packages) | Where-Object eligible).Count -gt 0
  $when=([DateTimeOffset]::Parse($result.utc)).LocalDateTime.ToString('g')
  $status.Text=if($current){"Last checked $when. Select compatible update candidates."}
   else{"Saved check from $when. Check online again before preparing updates."}
 }
 $lastCheck=Join-Path $StateRoot 'packages\last-check.json'
 if([IO.File]::Exists($lastCheck)){
  try{
   $result=Read-PackageJson $lastCheck
   if($result.status -ceq 'checked' -and $result.inventory_stamp -ceq (Get-PackageInventoryStamp)){
    $age=[DateTimeOffset]::UtcNow-[DateTimeOffset]::Parse($result.utc)
    & $renderCheck $result (-not $reference -and $age.TotalHours -ge 0 -and $age.TotalHours -le 6)
   } else {$status.Text='The saved check does not match this installation. Check online to refresh.'}
  }catch{$status.Text="Could not load the saved package check: $($_.Exception.Message)"}
 }
 $ui=[pscustomobject]@{Process=$null;Job='';Request=$null;Action='';Candidate=$null;Closing=$false}
 $startJob={param([string]$kind,$request)
  $job=Join-Path $StateRoot ('packages\jobs\'+[Guid]::NewGuid().ToString('N'));Assert-PackagePath $job;[void][IO.Directory]::CreateDirectory($job);$requestFile=Join-Path $job 'request.json';Write-PackageJson $requestFile $request
  $arguments=@('-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',(Join-Path $script:PackageToolRoot 'Package-Maintenance.ps1'),'-ProductRoot',$ProductRoot,'-StateRoot',$StateRoot,'-Action',$kind,'-JobRoot',$job,'-RequestPath',$requestFile)
  $i=[Diagnostics.ProcessStartInfo]::new();$i.FileName=Join-Path $PSHOME 'powershell.exe';$i.Arguments=($arguments|ForEach-Object{Quote-PackageArgument $_})-join' ';$i.UseShellExecute=$false;$i.CreateNoWindow=$true
  $p=[Diagnostics.Process]::new();$p.StartInfo=$i;if(-not$p.Start()){throw 'Package job did not start'};$ui.Process=$p;$ui.Job=$job;$ui.Request=$request;$ui.Action=$kind;foreach($b in $buttons){$b.Enabled=$false};$status.Text='Working. Downloads and runtime verification can take several minutes.'
 }
 $buttons[0].Add_Click({try{& $startJob 'Check' @{}}catch{$status.Text=$_.Exception.Message}})
 $buttons[1].Add_Click({
  try{[void]$grid.EndEdit();$selected=@();foreach($row in $grid.Rows){if($row.Cells['Select'].Value-eq$true){$selected+=,@{environment=[string]$row.Cells['Environment'].Value;name=[string]$row.Cells['Package'].Value;version=[string]$row.Cells['Latest'].Value}}};if(-not$selected.Count){throw 'Select an available compatible update first'};& $startJob 'Build' @{selected=$selected}}catch{$status.Text=$_.Exception.Message}
 })
 $buttons[2].Add_Click({try{& $startJob 'Activate' $ui.Candidate}catch{$status.Text=$_.Exception.Message}})
 $buttons[3].Add_Click({try{& $startJob 'Rollback' $ui.Candidate}catch{$status.Text=$_.Exception.Message}})
 $buttons[4].Add_Click({$guide=Join-Path $ProductRoot 'Application\Documentation\Package Updates.html';if([IO.File]::Exists($guide)){Start-Process -FilePath $guide}})
 $timer=[Windows.Forms.Timer]::new();$timer.Interval=500
 $timer.Add_Tick({
  if(-not$ui.Process){return};$progress=Join-Path $ui.Job 'progress.json';if([IO.File]::Exists($progress)){try{$status.Text=[string](Read-PackageJson $progress).message}catch{}}
  if(-not$ui.Process.HasExited){return}
  try{
   $resultPath=Join-Path $ui.Job 'result.json';if(-not[IO.File]::Exists($resultPath)){throw 'Package worker ended without a result; its candidate/logs are retained'};$result=Read-PackageJson $resultPath;if($result.status-ceq'failed'){throw $result.error}
   switch($ui.Action){
    'Check'{& $renderCheck $result ($result.inventory_stamp -ceq (Get-PackageInventoryStamp))}
    'Build'{$ui.Candidate=$result;Write-PackageJson (Join-Path $StateRoot 'packages\last-candidate.json') $result;$buttons[2].Enabled=$true;$status.Text='Candidate validated; the working runtime is unchanged. Activate when the application and workers are closed.'}
    'Activate'{$buttons[3].Enabled=$true;$status.Text='Updated runtime activated. Restart the application normally. Previous runtime is retained for rollback.'}
    'Rollback'{$status.Text='Previous runtime restored. Restart the application normally.'}
   }
  }catch{$status.Text=$_.Exception.Message}
  finally{$ui.Process.Dispose();$ui.Process=$null;$buttons[0].Enabled=$true;$buttons[4].Enabled=$true}
 })
 $saved=Join-Path $StateRoot 'packages\last-candidate.json';$journal=Join-Path $StateRoot 'packages\activation-journal.json'
 if([IO.File]::Exists($saved)){try{$ui.Candidate=Read-PackageJson $saved;$buttons[2].Enabled=$true}catch{$status.Text=$_.Exception.Message}}
 if([IO.File]::Exists($journal)){try{$j=Read-PackageJson $journal;if($j.phase-cne'rolled-back'){$ui.Candidate=$j.request;$buttons[2].Enabled=$false;$buttons[3].Enabled=$true;$status.Text=if($j.phase-ceq'complete'){'An update is active. Restore previous runtime is available.'}else{'Interrupted activation detected. Restore previous runtime before continuing.'}}}catch{$status.Text=$_.Exception.Message}}
 $timer.Start();$form.Add_FormClosing({if($ui.Process-and-not$ui.Process.HasExited){if($ui.Action-cin@('Activate','Rollback')){$_.Cancel=$true;$status.Text='Finishing the activation or recovery transaction. Please wait.';return};$answer=[Windows.Forms.MessageBox]::Show($form,'Keep the check or preparation running in the background and close? The current runtime stays active. Reopen Package updates later to see the completed candidate.','Package operation running','YesNo','Question');if($answer-ne'Yes'){$_.Cancel=$true;return}};$timer.Stop()})
 try{[void]$form.ShowDialog()}finally{if($ui.Process){$ui.Process.Dispose()};$timer.Dispose();$form.Dispose()}
}
if(-not$StateRoot){
 $native=Get-PackageNativeProduct;if(-not$native){throw 'Install the bundled runtime before package maintenance'}
 . (Join-Path $native 'Application\Runtime\Support\bundled_runtime_client.ps1')
 $StateRoot=Get-BraNativeDefaultStateRoot
 Initialize-BraNativeLocalState $StateRoot
 Import-BraLegacyNativeState $StateRoot
}
$StateRoot=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\');Assert-PackagePath $StateRoot
$native=Get-PackageNativeProduct
if($native){
 . (Join-Path $native 'Application\Runtime\Support\bundled_runtime_client.ps1')
 Assert-BraNativeStateDirectory $StateRoot $native
}elseif([IO.Path]::GetFileName($StateRoot)-cnotmatch'^native-runtime-data(?:-[a-f0-9]{32})?$'-or$StateRoot-ceq$ProductRoot){throw 'Use dedicated runtime state'}
if($MyInvocation.InvocationName-ne'.'){
 if($Action-ceq'UI'){Show-PackageMaintenance}
 else{
  if(-not$JobRoot){throw 'Package operations require an owned job directory'};$JobRoot=[IO.Path]::GetFullPath($JobRoot);$expected=(Join-Path $StateRoot 'packages\jobs')+'\';if(-not$JobRoot.StartsWith($expected,[StringComparison]::OrdinalIgnoreCase)){throw 'Unmanaged package job directory'};Assert-PackagePath $JobRoot
  if([IO.Path]::GetFullPath($RequestPath)-cne(Join-Path $JobRoot 'request.json')){throw 'Unmanaged package request'}
  try{$request=Read-PackageJson $RequestPath;$result=switch($Action){'Check'{Get-OnlinePackageUpdates}'Build'{Build-PackageCandidate $request}'Activate'{Activate-PackageCandidate $request}'Rollback'{Rollback-PackageCandidate $request}};if($Action-ceq'Build'){Write-PackageJson (Join-Path $StateRoot 'packages\last-candidate.json') $result};if($Action-ceq'Check'){Write-PackageJson (Join-Path $StateRoot 'packages\last-check.json') $result};Write-PackageJson (Join-Path $JobRoot 'result.json') $result}
  catch{Write-PackageJson (Join-Path $JobRoot 'result.json') @{status='failed';error=$_.Exception.Message};throw}
 }
}
