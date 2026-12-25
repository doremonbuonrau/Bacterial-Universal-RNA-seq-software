# Launch/poll/stop are Windows-only; image hashing and guest startup stay in the worker.
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bundled_runtime_client.ps1')
function Start-BraNativeAnalysisJob {
    param([string]$ProductRoot,[string]$StateRoot,
        [ValidateSet('core','de','enrichment','network','combined','pathway_map','gene-range','manual-input','pathway-offline','pathway','kegg-species','string','string-species','opdetect','rseqtu')][string]$Mode,
        [object]$Configuration,[ValidateSet('analysis','check')][string]$Action='analysis',
        [ValidateSet('short','long','both')][string]$AnalysisType='short',[switch]$DryRun,[switch]$Development)
    $product=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\')
    $root=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\')
    $sdkProduct=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
    if($product -ine $sdkProduct){throw 'Native caller product identity mismatch'}
    if(-not $Development){
        . (Join-Path $PSScriptRoot 'qualified_runtime_admission.ps1')
        [void](Get-BraQualifiedExecutionProfile -ProductRoot $product)
    }
    . (Join-Path $product 'Application\Runtime\Support\runtime_job_request_prototype.ps1')
    Assert-BraNativeStateDirectory $root $product
    Assert-BraNoReparsePath $root
    $storage=Get-BraNativeStorageRoot $root
    $id=[Guid]::NewGuid().ToString('N');$job=Join-Path $storage ('gui-jobs\'+$id)
    [void][IO.Directory]::CreateDirectory($job)
    $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl=New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true,$false)
    foreach ($identity in @($sid,'S-1-5-18')) {
        $principal=New-Object Security.Principal.SecurityIdentifier($identity)
        $rule=New-Object Security.AccessControl.FileSystemAccessRule($principal,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
        $acl.AddAccessRule($rule)
    }
    [IO.Directory]::SetAccessControl($job,$acl)
    $owner=[Diagnostics.Process]::GetCurrentProcess()
    try { $ownerTicks=$owner.StartTime.ToUniversalTime().Ticks } finally { $owner.Dispose() }
    $request=[ordered]@{schema=1;job_id=$id;owner_pid=$PID;owner_started_ticks=$ownerTicks;product_root=$product;state_root=$root;mode=$Mode;action=$Action;analysis_type=$AnalysisType;dry_run=[bool]$DryRun;configuration=$Configuration}
    $path=Join-Path $job 'request.json'
    [IO.File]::WriteAllText($path,($request|ConvertTo-Json -Depth 50 -Compress),(New-Object Text.UTF8Encoding($false)))
    $worker=Join-Path $PSScriptRoot 'native_analysis_worker.ps1'
    $text="& '"+$worker.Replace("'","''")+"' -RequestPath '"+$path.Replace("'","''")+"'"
    if($Development){$text+=' -Development'}
    # -EncodedCommand otherwise maps a script's nonzero exit (including 130) to 1.
    $text+='; exit $LASTEXITCODE'
    $start=New-Object Diagnostics.ProcessStartInfo
    $start.FileName=Join-Path $PSHOME 'powershell.exe'
    $start.Arguments='-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand '+[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($text))
    $start.UseShellExecute=$false;$start.CreateNoWindow=$true
    $start.RedirectStandardOutput=$true;$start.RedirectStandardError=$true
    $start.StandardOutputEncoding=New-Object Text.UTF8Encoding($false);$start.StandardErrorEncoding=New-Object Text.UTF8Encoding($false)
    $process=New-Object Diagnostics.Process;$process.StartInfo=$start
    try { if (-not $process.Start()) { throw 'Native analysis worker did not start' } }
    catch { $process.Dispose();throw }
    return [pscustomobject]@{JobId=$id;Directory=$job;Process=$process;Stdout=$process.StandardOutput.ReadToEndAsync();Stderr=$process.StandardError.ReadToEndAsync();LastStatus=$null}
}
function Get-BraNativeAnalysisStatus([object]$Job) {
    $path=Join-Path $Job.Directory 'live-state.json'
    if ([IO.File]::Exists($path)) {
        $stream=$null;$reader=$null
        try {
            # Permit the worker's atomic File.Replace while this snapshot is read.
            $stream=[IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
            $reader=New-Object IO.StreamReader($stream);$status=$reader.ReadToEnd() | ConvertFrom-Json
            if ($status.job_id -cne $Job.JobId) { throw 'Native job status identity mismatch' }
            $Job.LastStatus=$status
        } catch [IO.IOException] { } # A transient sharing conflict must not abort a running job.
        finally { if ($null -ne $reader) { $reader.Dispose() } elseif ($null -ne $stream) { $stream.Dispose() } }
    }
    if ($null -ne $Job.LastStatus -and (-not $Job.Process.HasExited -or $Job.LastStatus.state -cin @('Succeeded','Failed','Cancelled'))) { return $Job.LastStatus }
    if ($Job.Process.HasExited) {
        $errorText=if ($Job.Stderr.IsCompleted) { $Job.Stderr.Result } else { 'Worker diagnostic stream is still closing' }
        return [pscustomobject]@{job_id=$Job.JobId;state='Failed';message=('Worker ended before a readable terminal checkpoint; staged data retained. '+$errorText);percent=0;shutdown_clean=$false}
    }
    return [pscustomobject]@{job_id=$Job.JobId;state='Preparing';message='Starting background worker';percent=0}
}
function Stop-BraNativeAnalysisJob([object]$Job) {
    if ($Job.Process.HasExited) { return }
    $path=Join-Path $Job.Directory 'STOP_REQUESTED'
    try { $stream=[IO.File]::Open($path,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::Read);$stream.Dispose() }
    catch [IO.IOException] { if (-not [IO.File]::Exists($path)) { throw } }
}

function Invoke-BraNativeManualInput {
    param([string]$ProductRoot,[string]$StateRoot,
        [ValidateSet('editor-use','editor-import','editor-export')][string]$Action,
        [ValidateSet('de','combined','network','pathway','ppi')][string]$Profile,
        [string]$Source,[string]$Destination,[scriptblock]$PumpEvents=$null,
        [scriptblock]$OnJob=$null,[switch]$OverwriteApproved)
    . (Join-Path $ProductRoot 'Application\Runtime\Support\bundled_runtime_client.ps1')
    $destinationPath=[IO.Path]::GetFullPath($Destination);Assert-BraNoReparsePath $destinationPath
    if($Action-ceq'editor-use'){
        [void](Assert-BraManagedManualOutput $destinationPath $StateRoot)
    }
    $privateImport=($Action-ceq'editor-import')-and([IO.Path]::GetDirectoryName($destinationPath)-ieq(Join-Path $StateRoot 'tmp'))-and([IO.Path]::GetFileName($destinationPath)-cmatch'^bra-import-[0-9a-f]{32}\.json$')
    foreach ($root in @((Get-BraNativeInstallationRoot $ProductRoot),$StateRoot)) {
        $protected=[IO.Path]::GetFullPath($root).TrimEnd('\')
        if ($Action-cne'editor-use'-and-not$privateImport-and($destinationPath -ieq $protected -or $destinationPath.StartsWith($protected+'\',[StringComparison]::OrdinalIgnoreCase))) { throw 'Manual inputs must be saved outside the software and runtime state' }
    }
    if ($destinationPath -ieq [IO.Path]::GetFullPath($Source)) { throw 'Preserve the original manual input file' }
    $priorHash=$null
    if ([IO.File]::Exists((ConvertTo-BraIoPath $destinationPath))) {
        if ($Action -cne 'editor-export' -or -not $OverwriteApproved) { throw 'Existing manual input output is preserved' }
        $priorHash=Get-BraFileSha256 $destinationPath
    }
    $output=$destinationPath
    if ($Action -cne 'editor-use') {
        $cache=Join-Path $StateRoot 'manual-helper-results'
        Assert-BraNoReparsePath $cache;[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $cache))
        $acl=New-Object Security.AccessControl.DirectorySecurity;$acl.SetAccessRuleProtection($true,$false)
        foreach ($sid in @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,'S-1-5-18')) {
            $rule=New-Object Security.AccessControl.FileSystemAccessRule((New-Object Security.Principal.SecurityIdentifier($sid)),'FullControl','ContainerInherit,ObjectInherit','None','Allow')
            $acl.AddAccessRule($rule)
        }
        [IO.Directory]::SetAccessControl((ConvertTo-BraIoPath $cache),$acl)
        $output=Join-Path $cache ([Guid]::NewGuid().ToString('N'))
    }
    Assert-BraNoReparsePath ([IO.Path]::GetDirectoryName($output))
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath ([IO.Path]::GetDirectoryName($output))))
    $configuration=[pscustomobject]@{helper_action=$Action;helper_profile=$Profile;input_file=$Source;output_dir=$output}
    $job=Start-BraNativeAnalysisJob -ProductRoot $ProductRoot -StateRoot $StateRoot -Mode manual-input -Configuration $configuration
    try {
        if ($OnJob) { & $OnJob $job }
        $watch=[Diagnostics.Stopwatch]::StartNew()
        while (-not $job.Process.HasExited) {
            if ($PumpEvents) { & $PumpEvents }
            if ($watch.Elapsed.TotalSeconds -gt 900) { throw 'Manual helper timed out; stop requested and draft preserved' }
            [void]$job.Process.WaitForExit(200)
        }
        $status=Get-BraNativeAnalysisStatus $job
        if ($status.state -ceq 'Cancelled') { throw [OperationCanceledException]::new('Manual input action stopped; draft preserved') }
        if ($job.Process.ExitCode -ne 0 -or $status.state -cne 'Succeeded' -or -not $status.shutdown_clean) { throw $status.message }
        if ($Action -ceq 'editor-use') { return $status.output }
        $name=if ($Action -ceq 'editor-import') { 'import.json' } else { 'manual_input.xlsx' }
        $verified=Join-Path $status.output $name;Assert-BraNoReparsePath $verified
        $hash=Get-BraFileSha256 $verified
        $parent=[IO.Path]::GetDirectoryName($destinationPath);Assert-BraNoReparsePath $parent
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $parent))
        $temporary=Join-Path $parent ('.bra-manual-'+[Guid]::NewGuid().ToString('N')+'.tmp')
        [IO.File]::Copy((ConvertTo-BraIoPath $verified),(ConvertTo-BraIoPath $temporary),$false)
        if ((Get-BraFileSha256 $temporary) -cne $hash) { throw 'Manual input copy identity mismatch; verified output retained' }
        Assert-BraNoReparsePath $destinationPath
        if ($priorHash) {
            if ((Get-BraFileSha256 $destinationPath) -cne $priorHash) { throw 'Selected output changed meanwhile; preserve both files' }
            $backup=Join-Path $status.output 'previous-destination.bin'
            # Retain the exact before-file even if an edit races the last hash check.
            $atomicBackup=Join-Path $parent ('.bra-manual-before-'+[Guid]::NewGuid().ToString('N')+'.tmp')
            [IO.File]::Replace((ConvertTo-BraIoPath $temporary),(ConvertTo-BraIoPath $destinationPath),(ConvertTo-BraIoPath $atomicBackup))
            [IO.File]::Copy((ConvertTo-BraIoPath $atomicBackup),(ConvertTo-BraIoPath $backup),$false)
            if ((Get-BraFileSha256 $backup) -cne (Get-BraFileSha256 $atomicBackup)) { throw 'Previous destination backup identity mismatch; atomic before-file retained' }
        } else { [IO.File]::Move((ConvertTo-BraIoPath $temporary),(ConvertTo-BraIoPath $destinationPath)) }
        return $destinationPath
    } finally {
        if (-not $job.Process.HasExited) {
            Stop-BraNativeAnalysisJob $job
            if (-not $job.Process.WaitForExit(180000)) { throw 'Manual helper is still stopping; keep the application open and retain its job state' }
        }
        $job.Process.Dispose()
        if ($OnJob) { & $OnJob $null }
    }
}
