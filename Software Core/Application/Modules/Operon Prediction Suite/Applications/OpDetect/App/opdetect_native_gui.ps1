# Engineering-only adapter; the original controls and scientific caller are unchanged.
Set-StrictMode -Version Latest
foreach($module in @('Microsoft.PowerShell.Utility','Microsoft.PowerShell.Management')) { Import-Module (Join-Path $env:SystemRoot ('System32\WindowsPowerShell\v1.0\Modules\'+$module+'\'+$module+'.psd1')) }
$script:OpDetectNative = $env:BRA_RUNTIME_BACKEND -ceq 'bundled-development'
$script:EnvironmentReady = $false
if (-not $script:OpDetectNative) { throw 'Launch OpDetect from the Portable suite with its qualified bundled runtime.' }
$script:OpDetectProduct = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..\..\..\..')).TrimEnd('\')
$script:OpDetectSupport = Join-Path $script:OpDetectProduct 'Application\Runtime\Support'
. (Join-Path $script:OpDetectProduct 'Application/App/environment/result_output_guard.ps1')
$script:OpDetectNativeState = [string]$env:BRA_NATIVE_STATE_ROOT
if ([string]::IsNullOrEmpty($script:OpDetectNativeState)) { throw 'Launch bundled OpDetect from the suite with its external runtime state' }
$nativeRoot = [IO.Path]::GetFullPath($script:OpDetectNativeState).TrimEnd('\')


function Assert-OpDetectNativeAdmission {
    if(-not $script:OpDetectNative){throw 'Select the bundled runtime for qualified OpDetect execution'}
    $qualifiedAdmission=(Join-Path $script:OpDetectSupport 'qualified_runtime_admission.ps1')
    $qualifiedHash=[Security.Cryptography.SHA256]::Create()
    try{$qualifiedBytes=[IO.File]::ReadAllBytes($(if($qualifiedAdmission.StartsWith('\\')){'\\?\UNC\'+$qualifiedAdmission.Substring(2)}else{'\\?\'+$qualifiedAdmission}));$qualifiedDigest=[BitConverter]::ToString($qualifiedHash.ComputeHash($qualifiedBytes)).Replace('-','').ToLowerInvariant()}finally{$qualifiedHash.Dispose()}
    if($qualifiedDigest -cne '2d64ad95465d7875b75bb50fd05779e71d3fd1835ceec1eae3b902ce50ad175a'){throw 'Qualified admission loader identity changed'}
    . $qualifiedAdmission
    [void](Get-BraQualifiedExecutionProfile -ProductRoot $script:OpDetectProduct)
}

if ($script:OpDetectNative) {
    Assert-OpDetectNativeAdmission
    . (Join-Path $script:OpDetectSupport 'runtime_job_request_prototype.ps1')
    . (Join-Path $script:OpDetectSupport 'native_analysis_client.ps1')
    Assert-BraNativeStateDirectory $nativeRoot $script:OpDetectProduct
}

function New-OpDetectNativeConfiguration {
    if ($sampleTable.Rows.Count -lt 1 -or $sampleTable.Rows.Count -gt 6) { throw 'Add between one and six biological RNA-seq replicates.' }
    if ([string]::IsNullOrWhiteSpace($projectBox.Text)) { throw 'Enter a project name.' }
    if ([string]::IsNullOrWhiteSpace($outputBox.Text)) { throw 'Choose a results folder.' }
    foreach ($path in @($referenceBox.Text, $annotationBox.Text)) {
        if (-not [IO.File]::Exists($path)) { throw 'Choose valid reference FASTA and GFF, GFF3, or GTF annotation files.' }
    }
    $exportNames=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
    foreach($row in $sampleTable.Rows){
        $sampleName=[string]$row['Sample']
        $displayName=Get-DisplayFileStem -Value $sampleName -Fallback 'sample'
        if($sampleName -ceq 'replicate'){throw "Choose a biological replicate name other than 'replicate', which is the sample-sheet header."}
        if(-not $exportNames.Add($displayName)){throw "Replicate names produce the same export filename. Rename '$sampleName' so each replicate has a distinct name."}
    }
    $samples = @(
        foreach ($row in $sampleTable.Rows) {
            $r1 = [string]$row['Read 1 / single-end FASTQ']; $r2 = [string]$row['Read 2 FASTQ (NA for single-end)']
            if ($r2 -ieq 'NA') { $r2='NA' }
            if (-not [IO.File]::Exists($r1) -or ($r2 -cne 'NA' -and -not [IO.File]::Exists($r2))) { throw 'A selected FASTQ file was not found.' }
            [pscustomobject]@{replicate=[string]$row['Sample']; r1=$r1; r2=$r2}
        }
    )
    $project = Get-SafeProjectName $projectBox.Text
    $target = Join-Path $outputBox.Text ($project + '-' + (Get-Date -Format 'yyyyMMdd_HHmmss'))
    if (-not (Test-BraNewResultsDirectory $target)) { [void]$projectBox.Focus(); return $null }
    $topology = switch ([string]$topologyBox.SelectedItem) { 'Circular' {'circular'} 'Linear' {'linear'} default {'auto'} }
    $config = [pscustomobject][ordered]@{
        PROJECT_ID=$project; REFERENCE_FA=[string]$referenceBox.Text; ANNOTATION_GFF=[string]$annotationBox.Text
        SAMPLES=$samples; THREADS=[int]$threadsBox.Value; ANNOTATION_FEATURE=[string]$featureBox.SelectedItem
        HISAT2_EXTRA='--no-spliced-alignment'; PREDICTION_THRESHOLD=[double]$thresholdBox.Value
        MIN_REPLICATE_SUPPORT=0.60; REPLICON_TOPOLOGY=$topology; COPY_BAM_BAI_TO_IGV=[bool]$copyBamBaiToIgvCheckBox.Checked
        OUTPUT=$target
    }
    . (Join-Path $script:OpDetectSupport 'native_operon_plan.ps1')
    Assert-BraOperonConfiguration $config opdetect
    return $config
}

function Start-OpDetectNativeJob {
    param([ValidateSet('check','analysis')][string]$Action)
    if ($script:RunState -and -not $script:RunState.Finished) { throw 'An OpDetect job is already running. Use STOP RUN before starting another.' }
    Assert-OpDetectNativeAdmission
    $config = if ($Action -ceq 'analysis') { New-OpDetectNativeConfiguration } else { [pscustomobject]@{} }
    if ($Action -ceq 'analysis' -and $null -eq $config) { return }
    $job = Start-BraNativeAnalysisJob -ProductRoot $script:OpDetectProduct -StateRoot $script:OpDetectNativeState -Mode opdetect -Action $Action -Configuration $config
    Reset-RunProgressUI
    $script:RunState = @{
        NativeJob=$job; Action=$Action; Process=$job.Process; Finished=$false; ExitCode=$null
        ProjectId=''; SampleNames=@(); ResultPath=''; SessionHistoryAdded=$false
        StopRequested=$false; CompletionMarkerSeen=$false; CompletionVisibilityNoteShown=$false
        ElapsedWatch=[Diagnostics.Stopwatch]::StartNew(); NativeReaders=@{}; MonitorErrorReported=$false; LastNativeState=''
        LiveLogFile=(Join-Path $job.Directory 'stdout.log')
    }
    if ($Action -ceq 'analysis') {
        $script:RunState.ProjectId=$config.PROJECT_ID; $script:RunState.SampleNames=@($config.SAMPLES.replicate)
        $script:RunState.ResultPath=$config.OUTPUT
        $runProgressGroup.Text='Run progress - '+$config.PROJECT_ID
    } else {
        $script:EnvironmentReady=$false
        $environmentSummaryLabel.Text='Checking the qualified bundled runtime...'
        $runProgressBar.Style=[Windows.Forms.ProgressBarStyle]::Marquee
        $runPercentLabel.Text='...'
    }
    $runButton.Enabled=$false; $resetRunButton.Enabled=$false; $refreshEnvironmentButton.Enabled=$false
    $repairEnvironmentButton.Enabled=$false; $copyBamBaiToIgvCheckBox.Enabled=$false; $stopRunButton.Enabled=$true
    $statusLabel.Text='Qualified bundled OpDetect '+$Action+' started; original source and notices accompany the scoped release.'
    $statusLabel.ForeColor=[Drawing.Color]::FromArgb(25,70,120)
    $form.UseWaitCursor=$false
    if ($script:RunTimer) { $script:RunTimer.Stop(); $script:RunTimer.Dispose() }
    $script:RunTimer=New-Object Windows.Forms.Timer
    $script:RunTimer.Interval=250
    $script:RunTimer.Add_Tick({ Update-OpDetectNativeJob })
    $script:RunTimer.Start()
}

function Read-OpDetectNativeLogs {
    # Keep a decoder per stream and bound each UI tick; the complete logs stay outside the product.
    $unread=$false
    foreach ($name in @('stdout','stderr')) {
        $readers=$script:RunState.NativeReaders
        if (-not $readers.ContainsKey($name)) {
            $path=Join-Path $script:RunState.NativeJob.Directory ($name+'.log')
            if (-not [IO.File]::Exists($path)) { continue }
            $stream=[IO.File]::Open($path,[IO.FileMode]::Open,[IO.FileAccess]::Read,([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
            $readers[$name]=New-Object IO.StreamReader($stream,(New-Object Text.UTF8Encoding($false)), $true,4096)
        }
        $buffer=New-Object char[] 16384
        $count=$readers[$name].Read($buffer,0,$buffer.Length)
        if ($count -gt 0) { $runLogBox.AppendText((-join $buffer[0..($count-1)])); Limit-RunLogDisplay }
        if (-not $readers[$name].EndOfStream) { $unread=$true }
    }
    return $unread
}

function Test-OpDetectNativeExport([object]$Status) {
    if ($Status.state -cne 'Succeeded' -or -not $Status.shutdown_clean -or
        $Status.output -cne $script:RunState.ResultPath) { return $false }
    $display=Get-DisplayFileStem -Value $script:RunState.ProjectId
    foreach ($relative in @("$display gene pair predictions.xlsx", "$display predicted operons.xlsx", 'OpDetect Run Report.docx', "IGV\$display predicted operons.bedgraph")) {
        if (-not [IO.File]::Exists((ConvertTo-BraIoPath (Join-Path $Status.output $relative)))) { return $false }
    }
    return $true
}

function Stop-OpDetectNativeJob {
    if (-not $script:RunState -or $script:RunState.Finished -or $script:RunState.StopRequested) { return }
    Stop-BraNativeAnalysisJob $script:RunState.NativeJob
    $script:RunState.StopRequested=$true; $stopRunButton.Enabled=$false
    $statusLabel.Text='Stop requested. Waiting for owned runtime cleanup; draft and existing results are preserved.'
    $currentStepLabel.Text='Stopping the bundled OpDetect job...'
}

function Finish-OpDetectNativeJob([object]$Status) {
    $state=$script:RunState; $job=$state.NativeJob
    if (-not $job.Process.HasExited) { return }
    $state.Finished=$true; $state.ExitCode=$job.Process.ExitCode
    $script:RunTimer.Stop()
    $state.ElapsedWatch.Stop()
    $runProgressBar.Style=[Windows.Forms.ProgressBarStyle]::Continuous
    foreach ($reader in $state.NativeReaders.Values) { $reader.Dispose() }
    $state.NativeReaders.Clear()
    $success=$Status.state -ceq 'Succeeded' -and $Status.shutdown_clean -eq $true -and $state.ExitCode -eq 0
    if ($state.Action -ceq 'analysis') { $success=$success -and (Test-OpDetectNativeExport $Status) }
    if ($success -and $state.Action -ceq 'analysis') {
        $script:EnvironmentReady=$true
        $publishedLog=Join-Path $state.ResultPath 'Analysis log.log'
        if ([IO.File]::Exists($publishedLog)) { $state.LiveLogFile=$publishedLog }
        $state.CompletionMarkerSeen=$true; $state.Finished=$false
        [void](Complete-RunAfterVerifiedExport -ProjectId $state.ProjectId)
    } elseif ($success) {
        $script:EnvironmentReady=$true
        $runProgressBar.Value=100; $runPercentLabel.Text='100%'
        $detail='Qualified frozen native runtime and all ten model folds verified. Original source, model files and notices are included in the scoped release.'
        foreach ($item in @(@($linuxBadge,'Linux'),@($condaBadge,'Conda'),@($gitBadge,'Git'),@($fastpBadge,'fastp'),@($hisat2Badge,'HISAT2'),@($samtoolsBadge,'SAMtools'),@($bedtoolsBadge,'BEDtools'),@($pythonBadge,'Python'))) {
            Set-StatusBadge -Badge $item[0] -Name $item[1] -Record (New-EnvironmentStatusRecord -Ready $true -Detail $detail) -ToolTip $environmentToolTip
        }
        $environmentSummaryLabel.Text='Qualified bundled runtime ready. See the included source, notices and release scope.'
        $environmentSummaryLabel.ForeColor=[Drawing.Color]::DarkGreen
        $statusLabel.Text='Readiness check completed and the owned runtime stopped cleanly.'
    } else {
        if ($state.Action -ceq 'check') { $script:EnvironmentReady=$false }
        $result=if ($Status.state -ceq 'Succeeded') { 'verification failed' } else { $Status.state }
        $prefix=if ($Status.state -ceq 'GuiError') { 'GUI completion error' } else { 'Native '+$result }
        $statusLabel.Text=$prefix+': '+$Status.message+' Logs: '+$job.Directory
        $statusLabel.ForeColor=[Drawing.Color]::DarkRed
        $currentStepLabel.Text='Job ended without verified success. Existing results and selected inputs were preserved.'
    }
    $runButton.Enabled=$true; $resetRunButton.Enabled=$true; $refreshEnvironmentButton.Enabled=$true
    $repairEnvironmentButton.Enabled=$true; $copyBamBaiToIgvCheckBox.Enabled=$true; $stopRunButton.Enabled=$false
    $form.UseWaitCursor=$false
    $job.Process.Dispose()
}

function Update-OpDetectNativeJob {
    if (-not $script:RunState -or $script:RunState.Finished) { return }
    $status=$null
    try {
        $job=$script:RunState.NativeJob
        $unread=Read-OpDetectNativeLogs
        $status=Get-BraNativeAnalysisStatus $job
        if ($script:RunState.LastNativeState -cne $status.state) {
            $script:RunState.LastNativeState=[string]$status.state
            $runLogBox.AppendText("[Native $($status.state)] $($status.message)`r`n")
            Limit-RunLogDisplay
        }
        if ($script:RunState.Action -ceq 'check') { $environmentSummaryLabel.Text=[string]$status.message }
        if ($status.PSObject.Properties['progress'] -and $null -ne $status.progress) {
            $progress=$status.progress
            if ($progress.PSObject.Properties['workflow_step']) {
                $step=[int]$progress.workflow_step
                for ($n=1; $n -lt $step; $n++) { Set-RunStepStatus -Step $n -Status 'Finished' }
                $label=switch ([string]$progress.state) { 'done' {'Finished'} 'finished' {'Finished'} 'failed' {'Failed'} default {'Running'} }
                Set-RunStepStatus -Step $step -Status $label
                $currentStepLabel.Text="Step $step of 10 - $($progress.message)"
            }
        }
        $percent=[Math]::Max(0,[Math]::Min(99,[int]$status.percent))
        if ($script:RunState.Action -ceq 'analysis') { $runProgressBar.Value=$percent; $runPercentLabel.Text=[string]$percent+'%' }
        if ($status.state -cne 'Running' -or -not $status.PSObject.Properties['progress'] -or $null -eq $status.progress) { $currentStepLabel.Text=[string]$status.message }
        $statusLabel.Text=('Elapsed {0:hh\:mm\:ss} | {1}' -f $script:RunState.ElapsedWatch.Elapsed,$status.message)
        if ($job.Process.HasExited -and -not $unread) { Finish-OpDetectNativeJob $status }
    } catch {
        if (-not $script:RunState.MonitorErrorReported) {
            $script:RunState.MonitorErrorReported=$true
            Write-StartupLog ('Native monitor error: '+$_.Exception.Message)
            $runLogBox.AppendText("Native monitor error; requesting safe shutdown: $($_.Exception.Message)`r`n")
        }
        if ($script:RunState.NativeJob.Process.HasExited) {
            if ($null -ne $status -and $status.PSObject.Properties['shutdown_clean']) {
                Finish-OpDetectNativeJob ([pscustomobject]@{state='GuiError';message=('GUI monitor/completion failed: '+$_.Exception.Message+'. Last native state: '+$status.state+'; clean shutdown: '+$status.shutdown_clean);shutdown_clean=$status.shutdown_clean;output=$null})
            } else {
                Finish-OpDetectNativeJob ([pscustomobject]@{state='Failed';message='Worker ended with unreadable status; runtime cleanup is UNVERIFIED. Inspect the retained private job logs.';shutdown_clean=$false;output=$null})
            }
        } else { Stop-OpDetectNativeJob }
    }
}
