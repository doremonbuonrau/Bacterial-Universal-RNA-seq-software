# Development SDK: runtime assets are read-only; all mutable state is external.
Set-StrictMode -Version Latest
function Get-BraNativeStateRoot {
    if (-not (Get-Variable -Scope Script -Name BraNativeStateRoot -ErrorAction SilentlyContinue)) { throw 'Initialize the runtime with an explicit external state directory first' }
    return $script:BraNativeStateRoot
}
function Get-BraNativeAssetRoot {
    if (-not (Get-Variable -Scope Script -Name BraNativeAssetRoot -ErrorAction SilentlyContinue)) { throw 'Runtime asset scope is not initialized' }
    return $script:BraNativeAssetRoot
}

function Get-BraNativeInstallationRoot([string]$ProductRoot) {
    $root=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
    if([IO.Path]::GetFileName($root)-ieq'Software Core'){return [IO.Path]::GetDirectoryName($root)}
    return $root
}

function Assert-BraManagedManualOutput([string]$Path,[string]$StateRoot) {
    $full=[IO.Path]::GetFullPath($Path).TrimEnd('\')
    $parent=[IO.Path]::GetDirectoryName($full);$name=[IO.Path]::GetFileName($full)
    $state=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\')
    $input=($parent-ieq(Join-Path $state 'manual-inputs'))-and($name-cmatch'^(de|combined|network|pathway|ppi)-[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$')
    $helper=($parent-ieq(Join-Path $state 'manual-helper-results'))-and($name-cmatch'^[0-9a-f]{32}$')
    if(-not($input-or$helper)){throw 'Use a new dedicated private manual-input directory'}
    Assert-BraNoReparsePath $full
    if([IO.Directory]::Exists((ConvertTo-BraIoPath $full))-or[IO.File]::Exists((ConvertTo-BraIoPath $full))){throw 'Existing manual input is preserved'}
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $parent))
    return $full
}

function Get-BraNativeUserDataRoot([string]$ProductRoot='') {
    if(-not $ProductRoot){$ProductRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..'))}
    $ProductRoot=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
    if([IO.Path]::GetFileName($ProductRoot) -ieq 'Software Core'){return (Join-Path ([IO.Path]::GetDirectoryName($ProductRoot)) 'User Data')}
    return $ProductRoot
}

function Get-BraNativeStorageRoot([string]$StateRoot='') {
    if(-not $StateRoot){$StateRoot=Get-BraNativeStateRoot}
    $state=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\')
    $product=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
    $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $hash=[Security.Cryptography.SHA256]::Create()
    try{$scope=[BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($sid+"`0"+$state.ToUpperInvariant()))).Replace('-','').ToLowerInvariant().Substring(0,32)}finally{$hash.Dispose()}
    $root=Join-Path (Get-BraNativeUserDataRoot $product) ('RuntimeData\'+$scope)
    Assert-BraNoReparsePath $root
    try {
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $root))
        $acl=New-Object Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true,$false)
        foreach($identity in @($sid,'S-1-5-18')){
            $principal=New-Object Security.Principal.SecurityIdentifier($identity)
            $rule=New-Object Security.AccessControl.FileSystemAccessRule($principal,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
            $acl.AddAccessRule($rule)
        }
        [IO.Directory]::SetAccessControl((ConvertTo-BraIoPath $root),$acl)
        $path=Join-Path $root 'runtime-owner.json'
        if(-not [IO.File]::Exists((ConvertTo-BraIoPath $path))){
            $temp=Join-Path $root ([Guid]::NewGuid().ToString('N')+'.tmp')
            [IO.File]::WriteAllText((ConvertTo-BraIoPath $temp),(@{schema=1;sid=$sid;state_root=$state}|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
            try{[IO.File]::Move((ConvertTo-BraIoPath $temp),(ConvertTo-BraIoPath $path))}
            catch [IO.IOException]{if(-not [IO.File]::Exists((ConvertTo-BraIoPath $path))){throw}}
            finally{if([IO.File]::Exists((ConvertTo-BraIoPath $temp))){[IO.File]::Delete((ConvertTo-BraIoPath $temp))}}
        }
        Assert-BraNoReparsePath $path
        if(([IO.FileInfo](ConvertTo-BraIoPath $path)).Length-gt4096){throw 'Oversized runtime storage owner record'}
        $owner=[IO.File]::ReadAllText((ConvertTo-BraIoPath $path))|ConvertFrom-Json
        if($owner.schema-ne1-or$owner.sid-cne$sid-or$owner.state_root-ine$state){throw 'Runtime storage belongs to another state directory or user'}
    } catch {throw ('Cannot initialize private RuntimeData in User Data. Use a writable local NTFS installation folder. '+$_.Exception.Message)}
    return $root
}

function Get-BraNativeWorkRoot {
    if (Get-Variable -Scope Script -Name BraNativeWorkRoot -ErrorAction SilentlyContinue) {
        Assert-BraNoReparsePath $script:BraNativeWorkRoot
        return $script:BraNativeWorkRoot
    }
    return Get-BraNativeStorageRoot
}

function Get-BraJobWorkspacePath([string]$Output,[string]$JobId) {
    if ($JobId -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid workspace job identity' }
    return Join-Path ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($Output))) ('.bra-work-'+$JobId)
}

function Initialize-BraJobWorkspace([string]$Output,[string]$JobId) {
    $root=Get-BraJobWorkspacePath $Output $JobId
    Assert-BraNoReparsePath $root
    $drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($root))
    if ($drive.DriveType -notin @('Fixed','Removable') -or $drive.DriveFormat -ine 'NTFS') {
        throw 'Choose a results folder on a writable local NTFS drive for temporary analysis files.'
    }
    if ([IO.Directory]::Exists($root) -or [IO.File]::Exists($root)) { throw 'The analysis workspace already exists; existing data preserved' }
    $acl=New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true,$false)
    foreach($sid in @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,'S-1-5-18')){
        $principal=New-Object Security.Principal.SecurityIdentifier($sid)
        $rule=New-Object Security.AccessControl.FileSystemAccessRule($principal,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
        $acl.AddAccessRule($rule)
    }
    # Windows PowerShell 5.1 creates the private directory with its ACL in one operation.
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $root),$acl)
    Assert-BraNoReparsePath $root
    $script:BraNativeWorkRoot=$root
}

function Remove-BraPublishedJobWorkspace([string]$Output,[string]$JobId) {
    $root=Get-BraJobWorkspacePath $Output $JobId
    if ($root -ine (Get-BraNativeWorkRoot)) { throw 'Workspace identity changed; retaining files' }
    $pending=[Collections.Generic.Queue[string]]::new()
    $directories=[Collections.Generic.Stack[string]]::new()
    $files=[Collections.Generic.List[string]]::new()
    $pending.Enqueue($root)
    while($pending.Count){
        $directory=$pending.Dequeue()
        Assert-BraNoReparsePath $directory
        $directories.Push($directory)
        foreach($entry in [IO.Directory]::EnumerateFileSystemEntries((ConvertTo-BraIoPath $directory))){
            $path=$entry.Substring(4)
            Assert-BraNoReparsePath $path
            if([IO.Directory]::Exists($entry)){$pending.Enqueue($path)}else{$files.Add($path)}
        }
    }
    $bytes=0L
    foreach($file in $files){$bytes+=Remove-BraNativeScratchFile $file}
    while($directories.Count){
        $directory=$directories.Pop()
        Assert-BraNoReparsePath $directory
        [IO.Directory]::Delete((ConvertTo-BraIoPath $directory),$false)
    }
    return $bytes
}

function Assert-BraNativeStoragePath([string]$Path,[string]$Category,[string]$Id) {
    if($Category-cnotin@('instances','gui-jobs','transfers','results','packages')-or$Id-cnotmatch'^[a-f0-9]{32}$'){throw 'Invalid private storage identity'}
    $root=if($Category -in @('instances','transfers','results')){Get-BraNativeWorkRoot}else{Get-BraNativeStorageRoot}
    $expected=[IO.Path]::GetFullPath((Join-Path $root ($Category+'\'+$Id))).TrimEnd('\')
    if([IO.Path]::GetFullPath($Path).TrimEnd('\')-ine$expected){throw 'Storage target escaped its exact owned directory'}
    Assert-BraNoReparsePath $expected
    return $expected
}

function Remove-BraNativeScratchFile([string]$Path) {
    Assert-BraNoReparsePath $Path
    if(-not [IO.File]::Exists((ConvertTo-BraIoPath $Path))){return 0L}
    # Exclusive DeleteOnClose refuses a live QEMU handle and binds deletion to the opened file.
    $stream=[IO.FileStream]::new((ConvertTo-BraIoPath $Path),[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None,4096,[IO.FileOptions]::DeleteOnClose)
    try{return $stream.Length}finally{$stream.Dispose()}
}

function Remove-BraNativeRuntimeScratch([string]$Stage,[string]$JobId='',[switch]$PackageBuild) {
    $id=[IO.Path]::GetFileName($Stage)
    $stagePath=Assert-BraNativeStoragePath $Stage 'instances' $id
    $ownerPath=Join-Path $stagePath 'runtime-owner.json';Assert-BraNoReparsePath $ownerPath
    if(([IO.FileInfo](ConvertTo-BraIoPath $ownerPath)).Length-gt4096){throw 'Oversized runtime disk owner record'}
    $owner=[IO.File]::ReadAllText((ConvertTo-BraIoPath $ownerPath))|ConvertFrom-Json
    if($owner.schema-ne1-or$owner.instance-cne$id-or$owner.state_root-ine(Get-BraNativeStateRoot)-or$owner.sid-cne[Security.Principal.WindowsIdentity]::GetCurrent().User.Value){throw 'Unowned runtime disk; retain it'}
    $livePath=Join-Path $stagePath 'live-state.json';Assert-BraNoReparsePath $livePath
    $live=[IO.File]::ReadAllText((ConvertTo-BraIoPath $livePath))|ConvertFrom-Json
    if($live.running-isnot[bool]-or$live.running-or$live.shutdown_clean-isnot[bool]-or-not$live.shutdown_clean){throw 'Runtime has not stopped cleanly; disk retained'}
    $process=$null
    try {
        try{$process=[Diagnostics.Process]::GetProcessById([int]$owner.vm_pid)}catch [ArgumentException]{}
        if($process-and-not$process.HasExited-and$process.StartTime.ToUniversalTime().Ticks-eq[long]$owner.vm_started_ticks){throw 'Runtime process is still active; disk retained'}
    }finally{if($process){$process.Dispose()}}
    if($PackageBuild){
        if($owner.kind-cne'package-build'){throw 'Only a package-preparation disk may use package cleanup'}
    } else {
        $job=Assert-BraNativeStoragePath (Join-Path (Get-BraNativeStorageRoot) ('gui-jobs\'+$JobId)) 'gui-jobs' $JobId
        $statusPath=Join-Path $job 'live-state.json';$requestPath=Join-Path $job 'request.json'
        Assert-BraNoReparsePath $statusPath;Assert-BraNoReparsePath $requestPath
        $status=[IO.File]::ReadAllText((ConvertTo-BraIoPath $statusPath))|ConvertFrom-Json
        $request=[IO.File]::ReadAllText((ConvertTo-BraIoPath $requestPath))|ConvertFrom-Json
        $query=$request.PSObject.Properties['mode'] -and $request.mode-cin@('kegg-species','string-species')
        if($status.job_id-cne$JobId-or$status.state-cne'Succeeded'-or$status.shutdown_clean-isnot[bool]-or-not$status.shutdown_clean-or$status.runtime_stage-ine$stagePath-or$request.schema-ne1-or$request.job_id-cne$JobId-or$request.action-cnotin@('analysis','check')-or$request.state_root-ine(Get-BraNativeStateRoot)-or($request.action-cne'check'-and-not$query-and[string]::IsNullOrEmpty([string]$status.output))){throw 'Successful checked/published job proof missing; disk retained'}
    }
    $bytes=Remove-BraNativeScratchFile (Join-Path $stagePath 'candidate.qcow2')
    $receipt=@{schema=1;instance=$id;job_id=$JobId;removed_bytes=$bytes;shutdown_clean=$true;utc=[DateTime]::UtcNow.ToString('o')}
    $live|Add-Member NoteProperty scratch_removed $true -Force
    $live|Add-Member NoteProperty cleanup $receipt -Force
    Save-BraRuntimeState $stagePath $live
    return $bytes
}

function Remove-BraCompletedNativeJobScratch([string]$JobId) {
    $root=Get-BraNativeStorageRoot
    $job=Assert-BraNativeStoragePath (Join-Path $root ('gui-jobs\'+$JobId)) 'gui-jobs' $JobId
    $status=[IO.File]::ReadAllText((ConvertTo-BraIoPath (Join-Path $job 'live-state.json')))|ConvertFrom-Json
    if($status.state-cne'Succeeded'-or$status.shutdown_clean-isnot[bool]-or-not$status.shutdown_clean){throw 'Incomplete job data is retained'}
    if($status.PSObject.Properties['cache_warning']-and$status.cache_warning){throw 'Cache recovery warning; workspace retained'}
    $bytes=0L
    if($status.output){
        $manifestPath=Join-Path $job 'retrieval.manifest.json';Assert-BraNoReparsePath $manifestPath
        $manifest=[IO.File]::ReadAllText((ConvertTo-BraIoPath $manifestPath))|ConvertFrom-Json
        $output=[IO.Path]::GetFullPath([string]$status.output).TrimEnd('\');Assert-BraNoReparsePath $output
        $verified=Assert-BraNativeStoragePath (Join-Path (Get-BraNativeWorkRoot) ('results\'+$JobId)) 'results' $JobId
        foreach($row in $manifest.files){
            $target=[IO.Path]::GetFullPath((Join-Path $output ([string]$row.path)))
            if(-not$target.StartsWith($output+'\',[StringComparison]::OrdinalIgnoreCase)-or$row.sha256-cnotmatch'^[a-f0-9]{64}$'){throw 'Unsafe publication receipt; retained result copies'}
            Assert-BraNoReparsePath $target
        }
        # Reuse the existing bounded verifier; every published file is still
        # fully hashed before any owned workspace or runtime disk is removed.
        [BraNative.FileIO]::VerifyFiles($output,[string[]]$manifest.files.path,[long[]]$manifest.files.bytes,[string[]]$manifest.files.sha256,$null,4)
        $bytes+=Remove-BraNativeRuntimeScratch $status.runtime_stage $JobId
        foreach($row in $manifest.files){
            $file=[IO.Path]::GetFullPath((Join-Path $verified ([string]$row.path)))
            if(-not$file.StartsWith($verified+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Result scratch escaped its directory'}
            if([IO.File]::Exists((ConvertTo-BraIoPath $file))){
                if((Get-BraFileSha256 $file)-cne$row.sha256){throw 'Verified scratch changed; retain it'}
                $bytes+=Remove-BraNativeScratchFile $file
            }
        }
        $transfers=Assert-BraNativeStoragePath (Join-Path (Get-BraNativeWorkRoot) ('transfers\'+$JobId)) 'transfers' $JobId
        $archive=Join-Path $transfers 'results.zip'
        if([IO.File]::Exists((ConvertTo-BraIoPath $archive))){
            if((Get-BraFileSha256 $archive)-cne$manifest.sha256){throw 'Result archive changed; retain it'}
            $bytes+=Remove-BraNativeScratchFile $archive
        }
    }else{$bytes+=Remove-BraNativeRuntimeScratch $status.runtime_stage $JobId}
    if ($status.output -and (Get-Variable -Scope Script -Name BraNativeWorkRoot -ErrorAction SilentlyContinue)) {
        $bytes+=Remove-BraPublishedJobWorkspace $status.output $JobId
        return $bytes
    }
    foreach($name in @('app.zip','opdetect-private.zip')){$bytes+=Remove-BraNativeScratchFile (Join-Path $job $name)}
    $transfers=Assert-BraNativeStoragePath (Join-Path (Get-BraNativeWorkRoot) ('transfers\'+$JobId)) 'transfers' $JobId
    foreach($pair in @(@('cache-input\cache.zip','cache-input\cache.manifest.json'),@('cache-output\cache-export.zip','cache-output\cache-export.manifest.json'))){
        $archive=Join-Path $transfers $pair[0];$manifestPath=Join-Path $transfers $pair[1]
        if([IO.File]::Exists((ConvertTo-BraIoPath $archive))){
            Assert-BraNoReparsePath $manifestPath
            $receipt=[IO.File]::ReadAllText((ConvertTo-BraIoPath $manifestPath))|ConvertFrom-Json
            if((Get-BraFileSha256 $archive)-cne$receipt.sha256){throw 'Cache transfer archive changed; retain it'}
            $bytes+=Remove-BraNativeScratchFile $archive
        }
    }
    return $bytes
}

function Get-BraNativeDefaultStateRoot {
    $product=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
    $hash=[Security.Cryptography.SHA256]::Create()
    try{$key=[BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes([Security.Principal.WindowsIdentity]::GetCurrent().User.Value))).Replace('-','').ToLowerInvariant()}finally{$hash.Dispose()}
    return (Join-Path (Get-BraNativeUserDataRoot $product) ('RuntimeData\state-'+$key.Substring(0,32)+'\native-runtime-data'))
}

function Write-BraLocalStateRecord([string]$Path,$Value){
    Assert-BraNoReparsePath $Path;$temp=$Path+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
    $stream=[IO.File]::Open($temp,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try{$bytes=[Text.Encoding]::UTF8.GetBytes(($Value|ConvertTo-Json -Depth 30));$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)}finally{$stream.Dispose()}
    try{if([IO.File]::Exists($Path)){[IO.File]::Replace($temp,$Path,[NullString]::Value)}else{[IO.File]::Move($temp,$Path)}}finally{if([IO.File]::Exists($temp)){[IO.File]::Delete($temp)}}
}

function Assert-BraNativeStateDirectory([string]$StateRoot,[string]$ProductRoot) {
    $root=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\');$product=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
    if($root-ieq$product-or[IO.Path]::GetFileName($root)-cnotmatch'^native-runtime-data(?:-[0-9a-f]{32})?$'){throw 'Use a dedicated private native-runtime-data directory'}
    if($root.StartsWith($(if([IO.Path]::GetFileName($product)-ieq'Software Core'){[IO.Path]::GetDirectoryName($product)}else{$product})+'\',[StringComparison]::OrdinalIgnoreCase)-and$root-ine(Get-BraNativeDefaultStateRoot)){throw 'Only the private per-user runtime-state directory is allowed inside this installation'}
    Assert-BraNoReparsePath $root
}

function Initialize-BraNativeLocalState([string]$StateRoot) {
    $product=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
    Assert-BraNativeStateDirectory $StateRoot $product
    if($StateRoot-ieq(Get-BraNativeDefaultStateRoot)){
        $private=[IO.Path]::GetDirectoryName($StateRoot);[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $private))
        $acl=New-Object Security.AccessControl.DirectorySecurity;$acl.SetAccessRuleProtection($true,$false)
        foreach($id in @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,'S-1-5-18')){
            $rule=New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier($id)),'FullControl','ContainerInherit,ObjectInherit','None','Allow');$acl.AddAccessRule($rule)
        }
        [IO.Directory]::SetAccessControl((ConvertTo-BraIoPath $private),$acl)
    }
    foreach($relative in @('','tmp','profile\local','profile\roaming')){[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath (Join-Path $StateRoot $relative)))}
    $env:TEMP=Join-Path $StateRoot 'tmp';$env:TMP=$env:TEMP
    $env:LOCALAPPDATA=Join-Path $StateRoot 'profile\local';$env:APPDATA=Join-Path $StateRoot 'profile\roaming'
}

function Get-BraLegacyImportConflicts([object[]]$Processes,[int]$CallerId,[string]$LauncherPath) {
    # Exempt only the verified direct parent from this installation. Other copies,
    # workers and guests still block migration, including an unverified parent.
    $ownLauncher=0
    $callers=@($Processes|Where-Object {[int]$_.ProcessId -eq $CallerId})
    if($callers.Count-eq1){
        $caller=$callers[0]
        $parents=@($Processes|Where-Object {[int]$_.ProcessId -eq [int]$caller.ParentProcessId})
        if($parents.Count-eq1){
            $parent=$parents[0]
            if($parent.Name-ieq'Bacterial RNA Analysis.exe' -and
                $parent.ExecutablePath -and
                [string]::Equals([IO.Path]::GetFullPath([string]$parent.ExecutablePath),[IO.Path]::GetFullPath($LauncherPath),[StringComparison]::OrdinalIgnoreCase) -and
                $caller.CreationDate -is [DateTime] -and $parent.CreationDate -is [DateTime] -and
                $parent.CreationDate.ToUniversalTime() -le $caller.CreationDate.ToUniversalTime()){
                $ownLauncher=[int]$parent.ProcessId
            }
        }
    }
    return @($Processes|Where-Object {
        [int]$_.ProcessId-ne$CallerId-and[int]$_.ProcessId-ne$ownLauncher-and(
            $_.Name-ieq'Bacterial RNA Analysis.exe'-or
            $_.Name-match'^(qemu-system-|GuiHost[0-9]+\.exe$)'-or(
                $_.Name-match'^(powershell|pwsh)\.exe$'-and
                $_.CommandLine-match'native_analysis_worker|Launch-PortableDevelopment|Launch-OpDetectPrivateDevelopment'))
    })
}

function Import-BraLegacyNativeState([string]$StateRoot,[string]$LegacyRoot='',[string]$LegacyProfileRoot='') {
    if($StateRoot-ine(Get-BraNativeDefaultStateRoot)){return}
    if(-not$LegacyRoot){$LegacyProfileRoot=[Environment]::GetFolderPath('LocalApplicationData');$LegacyRoot=Join-Path $LegacyProfileRoot 'Bacterial RNA Analysis\native-runtime-data'}
    $LegacyRoot=[IO.Path]::GetFullPath($LegacyRoot).TrimEnd('\');Assert-BraNoReparsePath $LegacyRoot
    $marker=Join-Path $StateRoot 'legacy-import.json'
    if([IO.File]::Exists($marker)){return}
    $sources=@{native=@{source=$LegacyRoot;target=$StateRoot}}
    if($LegacyProfileRoot){
        $sources.manual=@{source=(Join-Path $LegacyProfileRoot 'BacterialRNAAnalysis\Manual inputs');target=(Join-Path $StateRoot 'manual-inputs')}
        $sources.session=@{source=(Join-Path $LegacyProfileRoot 'Operon Prediction Suite\Session');target=(Join-Path $StateRoot 'profile\local\Operon Prediction Suite\Session')}
        $sources.opdetect=@{source=(Join-Path $LegacyProfileRoot 'OpDetect');target=(Join-Path $StateRoot 'profile\local\OpDetect')}
    }
    if(-not@($sources.Values|Where-Object{[IO.Directory]::Exists($_.source)}).Count){return}
    $lease=$null;$importLock=$null
    try {
        $importLock=[IO.File]::Open((Join-Path $StateRoot 'legacy-import.lock'),[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
        if([IO.File]::Exists($marker)){return}
        $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $lock=Join-Path $LegacyRoot ('leases\'+$sid+'\worker.lock');Assert-BraNoReparsePath $lock
        if([IO.File]::Exists($lock)){$lease=[IO.File]::Open($lock,[IO.FileMode]::Open,[IO.FileAccess]::ReadWrite,[IO.FileShare]::Read)}
        $processes=@(Get-CimInstance Win32_Process -ErrorAction Stop)
        $launcher=Join-Path (Get-BraNativeInstallationRoot ([IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')))) 'Bacterial RNA Analysis.exe'
        $active=@(Get-BraLegacyImportConflicts $processes $PID $launcher)
        if($active.Count){throw 'Close the other application/runtime before importing legacy settings'}
        $journal=Join-Path $StateRoot 'legacy-copy.json';$files=0;$bytes=0L;$copied=@()
        $queue=New-Object 'Collections.Generic.Queue[object]'
        if([IO.File]::Exists($journal)){
            $copy=[IO.File]::ReadAllText($journal)|ConvertFrom-Json
            if($copy.schema-ne1-or$copy.source-cne$LegacyRoot){throw 'Legacy copy journal belongs to another source'}
            foreach($row in $copy.files){
                if(-not$sources.ContainsKey([string]$row.origin)){throw 'Unknown legacy source in import journal'}
                $base=$sources[[string]$row.origin].source;$source=[IO.Path]::GetFullPath((Join-Path $base $row.path))
                if(-not$source.StartsWith($base+'\',[StringComparison]::OrdinalIgnoreCase)-or(Get-BraFileSha256 $source)-cne$row.sha256){throw 'Legacy source changed after initial import; both copies retained'}
                $copied+=@{origin=[string]$row.origin;path=[string]$row.path;sha256=[string]$row.sha256;bytes=[long]$row.bytes};$files++;$bytes+=[long]$row.bytes
            }
        }else{foreach($name in $sources.Keys){if([IO.Directory]::Exists($sources[$name].source)){$queue.Enqueue(@{origin=$name;folder=$sources[$name].source})}}}
        while($queue.Count){
            $item=$queue.Dequeue();$mapping=$sources[$item.origin];$folder=[string]$item.folder;Assert-BraNoReparsePath $folder
            foreach($directory in [IO.Directory]::EnumerateDirectories((ConvertTo-BraIoPath $folder))){
                $plain=$directory.Replace('\\?\','');Assert-BraNoReparsePath $plain
                if($plain-ieq(Join-Path $LegacyRoot 'leases')){continue};$queue.Enqueue(@{origin=$item.origin;folder=$plain})
            }
            foreach($file in [IO.Directory]::EnumerateFiles((ConvertTo-BraIoPath $folder))){
                $source=$file.Replace('\\?\','');Assert-BraNoReparsePath $source
                $relative=$source.Substring($mapping.source.Length+1);$target=Join-Path $mapping.target $relative;Assert-BraNoReparsePath $target
                [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath ([IO.Path]::GetDirectoryName($target))))
                $expected=Get-BraFileSha256 $source
                if(-not[IO.File]::Exists((ConvertTo-BraIoPath $target))){
                    $size=([IO.FileInfo]$file).Length;$drive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($target))
                    if($drive.AvailableFreeSpace-lt($size+2GB)){throw 'Insufficient installation-drive space to preserve legacy state'}
                    [IO.File]::Copy($file,(ConvertTo-BraIoPath $target),$false)
                }
                if((Get-BraFileSha256 $target)-cne$expected){throw 'Conflicting migrated state; both copies retained'}
                $files++;$bytes+=([IO.FileInfo]$file).Length;$copied+=@{origin=$item.origin;path=$relative;sha256=$expected;bytes=([IO.FileInfo]$file).Length}
            }
        }
        Write-BraLocalStateRecord $journal @{schema=1;source=$LegacyRoot;files=$copied}
        # Package images already inside RuntimeData keep their namespace; only their control-state owner changes.
        $generations=Join-Path $StateRoot 'packages\generations'
        if([IO.Directory]::Exists($generations)){
            $hash=[Security.Cryptography.SHA256]::Create()
            try{$scope=[BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($sid+"`0"+$LegacyRoot.ToUpperInvariant()))).Replace('-','').ToLowerInvariant().Substring(0,32)}finally{$hash.Dispose()}
            $oldStorage=Join-Path (Get-BraNativeUserDataRoot $product) ('RuntimeData\'+$scope)
            foreach($folder in [IO.Directory]::EnumerateDirectories($generations)){
                $location=Join-Path $folder 'location.json';if(-not[IO.File]::Exists($location)){continue}
                Assert-BraNoReparsePath $location;$record=[IO.File]::ReadAllText($location)|ConvertFrom-Json
                if($record.product_root-ine$product){throw 'Legacy package images belong to another installation; preserve both state copies'}
                $ownerPath=Join-Path $oldStorage 'runtime-owner.json';Assert-BraNoReparsePath $ownerPath;$owner=[IO.File]::ReadAllText($ownerPath)|ConvertFrom-Json
                if($owner.sid-cne$sid-or$owner.state_root-cnotin@($LegacyRoot,$StateRoot)){throw 'Legacy package owner differs'}
                $owner.state_root=$StateRoot
                Write-BraLocalStateRecord $ownerPath $owner
                $record|Add-Member NoteProperty storage_scope ([IO.Path]::GetFileName($oldStorage)) -Force
                Write-BraLocalStateRecord $location $record
            }
        }
        foreach($name in @('active.json','previous.json')){
            $path=Join-Path $StateRoot ('packages\'+$name);if(-not[IO.File]::Exists($path)){continue}
            $record=[IO.File]::ReadAllText($path)|ConvertFrom-Json
            if($record-and$record.PSObject.Properties['receipt_path']-and([string]$record.receipt_path).StartsWith($LegacyRoot+'\',[StringComparison]::OrdinalIgnoreCase)){
                $record.receipt_path=Join-Path $StateRoot ([string]$record.receipt_path).Substring($LegacyRoot.Length+1)
                if((Get-BraFileSha256 $record.receipt_path)-cne$record.receipt_sha256){throw 'Migrated package receipt differs'}
                Write-BraLocalStateRecord $path $record
            }
        }
        Write-BraLocalStateRecord $marker @{schema=1;source=$LegacyRoot;files=$files;bytes=$bytes;source_deleted=$false;utc=[DateTime]::UtcNow.ToString('o')}
    }finally{if($lease){$lease.Dispose()};if($importLock){$importLock.Dispose()}}
}
