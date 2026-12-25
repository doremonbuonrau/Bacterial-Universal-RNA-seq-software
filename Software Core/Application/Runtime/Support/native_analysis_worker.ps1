param([Parameter(Mandatory=$true)][string]$RequestPath,[switch]$Development)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
$request=[IO.File]::ReadAllText($RequestPath) | ConvertFrom-Json
if ($request.schema -ne 1 -or $request.job_id -cnotmatch '^[0-9a-f]{32}$' -or
    $request.mode -cnotin @('core','de','enrichment','network','combined','pathway_map','gene-range','manual-input','pathway-offline','pathway','kegg-species','string','string-species','opdetect','rseqtu') -or
    $request.action -cnotin @('analysis','check')) { throw 'Invalid native request' }
if (-not $request.PSObject.Properties['owner_pid'] -or -not $request.PSObject.Properties['owner_started_ticks']) { throw 'Missing native caller lifetime identity' }
if ($request.mode -ceq 'manual-input' -and $request.action -cne 'analysis') { throw 'Manual workbook jobs require an explicit helper action' }
if($request.mode -cin @('opdetect','rseqtu') -and $request.dry_run){throw 'This fresh operon route has no dry-run analysis; use its explicit environment check'}
$stateRoot=[IO.Path]::GetFullPath([string]$request.state_root).TrimEnd('\')
. (Join-Path $PSScriptRoot 'bundled_runtime_client.ps1')
$storage=Get-BraNativeStorageRoot $stateRoot
$job=Join-Path $storage ('gui-jobs\'+$request.job_id)
if ([IO.Path]::GetFullPath($RequestPath) -ine (Join-Path $job 'request.json')) { throw 'Request path identity mismatch' }
$product=[IO.Path]::GetFullPath([string]$request.product_root).TrimEnd('\')
$support=$PSScriptRoot
if($product -ine [IO.Path]::GetFullPath((Join-Path $support '..\..\..')).TrimEnd('\')){throw 'Native worker product identity mismatch'}
. (Join-Path $support 'native_runtime_bootstrap.ps1') -StateRoot $stateRoot -Development:$Development
$script:BraNativeAssetRoot=Join-Path $product 'Application\Runtime\Assets'
. (Join-Path $support 'receive_native_results.ps1')
. (Join-Path $PSScriptRoot 'native_analysis_bridge.ps1')
if($request.mode -cin @('opdetect','rseqtu')){. (Join-Path $support 'native_operon_plan.ps1')}
. (Join-Path $support 'native_database_library.ps1')
Assert-BraNoReparsePath $job
$utf8=New-Object Text.UTF8Encoding($false)
$runtime=$null;$client=$null;$stdout=$null;$stderr=$null;$cancelled=$false;$failure=$null;$logOutput=$null
$status=[ordered]@{schema=1;job_id=$request.job_id;state='Preparing';message='Preparing bundled runtime';percent=0;progress=$null;development_only=[bool]$Development;output=$null;runtime_stage=$null;shutdown_clean=$null;network_profile='isolated';cache_generation=$null;cache_warning=$null;cleanup_warning=$null;scratch_bytes_removed=0L}
function Write-WorkerStatus([string]$State,[string]$Message,[int]$Percent) {
    if ($status.state -cne $State -or $status.message -cne $Message) {
        $line=[DateTime]::UtcNow.ToString('o')+"`t"+$State+"`t"+$Message+[Environment]::NewLine
        [IO.File]::AppendAllText((Join-Path $job 'runtime-timings.log'),$line,$utf8)
    }
    $status.state=$State;$status.message=$Message;$status.percent=$Percent;Save-BraRuntimeState $job $status
}
function Check-Response([object]$Response,[string]$Stage) {
    if ($Response.ExitCode -ne 0) { throw ($Stage+': '+$Response.Stderr) };return $Response.Stdout
}
function Test-LiveLogSshTimeout([object]$Response) {
    # OpenSSH reports early connection failures with exit 255, before the log command runs.
    return ($Response.ExitCode -eq 255 -and $Response.Stderr -match
        '(?im)^(?:Connection timed out during banner exchange|Connection to 127\.0\.0\.1 port \d+ timed out|ssh: connect to host 127\.0\.0\.1 port \d+: Connection timed out)[ \t]*\r?$')
}
function Test-Stop { return ([IO.File]::Exists((Join-Path $script:job 'STOP_REQUESTED')) -or -not (Test-BraNativeOwner ([int]$script:request.owner_pid) ([long]$script:request.owner_started_ticks))) }
function Test-PartialAnalysisOutput {
    if ($request.mode -cnotin @('de','enrichment','network','combined') -or -not $status.output) { return $false }
    $receipt=Join-Path ([string]$status.output) 'Intermediate files\Metadata\Analysis completion.json'
    if ([IO.File]::Exists($receipt)) {
        try {
            $record=[IO.File]::ReadAllText($receipt) | ConvertFrom-Json
            if ($record.schema -ne 1 -or $record.mode -cne $request.mode -or $record.partial -isnot [bool]) { throw 'Invalid analysis completion receipt' }
            return [bool]$record.partial
        } catch {
            $status.analysis_status_warning='Analysis completion metadata could not be verified: '+$_.Exception.Message
            return $true
        }
    }
    # Compatibility for prior results: scan the full log with bounded memory.
    $log=Join-Path ([string]$status.output) 'Analysis log.log'
    if (-not [IO.File]::Exists($log)) { return $false }
    $reader=$null
    try {
        $reader=New-Object IO.StreamReader([IO.File]::Open($log,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite))
        $partial=$false
        while ($null -ne ($line=$reader.ReadLine())) {
            if ($line -match '^RUN END\t[^\r\n]*\tstatus=(completed|partial)\t') { $partial=$Matches[1] -ceq 'partial' }
        }
        return $partial
    } catch {
        $status.analysis_status_warning='Could not inspect Analysis log.log for partial-stage status: '+$_.Exception.Message
        return $true
    } finally { if ($null -ne $reader) { $reader.Dispose() } }
}
function Assert-Continue { if (Test-Stop) { throw [OperationCanceledException]::new('Stopped; staged files retained and existing results preserved') } }
try {
    Write-WorkerStatus 'Preparing' 'Validating selected files in the background' 0;Assert-Continue
    if ($request.mode -ceq 'core' -and $request.action -ceq 'analysis') {
        $logOutput=Assert-BraNewOutput ([string]$request.configuration.project.output_dir) $product $stateRoot
    }
    $plan=$null
    if ($request.action -ceq 'analysis') { $plan=New-BraNativeAnalysisPlan $request.configuration $request.mode $request.job_id $product $stateRoot { Assert-Continue } -UseResultsWorkspace;$status.network_profile=$plan.NetworkProfile }
    $work=Get-BraNativeWorkRoot
    $staging=$job
    if ($work -ine $storage) {
        $status.workspace=$work
        $staging=Join-Path $work 'staging'
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $staging))
    }
    $sourceOverrides=$null
    if($request.mode -ceq 'opdetect'){
        $relative='Application/Modules/Operon Prediction Suite/Applications/OpDetect/App/run_opdetect_pipeline.sh'
        $opdetectContractName=if($Development){'opdetect-private-contract.json'}else{'opdetect-release-contract.json'}
        $privateContract=Get-Content -Encoding UTF8 -Raw -LiteralPath (Join-Path $support $opdetectContractName)|ConvertFrom-Json
        if($privateContract.development_only -ne [bool]$Development -or ($Development -and $privateContract.redistribution_approved) -or (-not $Development -and -not $privateContract.execution_approved) -or (Get-BraFileSha256 (Join-Path $product ($relative.Replace('/','\'))) { Assert-Continue }) -cne $privateContract.reference_pipeline_sha256){throw 'Private OpDetect reference setup changed'}
        $nativePipeline=Join-Path $support 'opdetect-pipeline-native.sh'
        if((Get-BraFileSha256 $nativePipeline { Assert-Continue }) -cne $privateContract.native_pipeline_sha256){throw 'Private OpDetect native setup changed'}
        $sourceOverrides=@{$relative=$nativePipeline}
    }
    if($request.mode -ceq 'rseqtu'){
        $relative='Application/Modules/Operon Prediction Suite/Applications/rSeqTU/Application Files/rSeqTU backend.R'
        $reference=Join-Path $product ($relative.Replace('/','\'))
        $text=[IO.File]::ReadAllText($reference,(New-Object Text.UTF8Encoding($false,$true)))
        if(([regex]::Matches($text,'(?m)^INSTALL_PACKAGES <- TRUE\r?$')).Count -ne 1 -or $text.Contains('INSTALL_PACKAGES <- !identical(Sys.getenv("BRA_BUNDLED_RUNTIME"), "1")')){throw 'Reference rSeqTU package-install flag changed'}
        $nativeBackend=Join-Path $staging 'rseqtu-backend-native.R'
        [IO.File]::WriteAllText((ConvertTo-BraIoPath $nativeBackend),$text.Replace('INSTALL_PACKAGES <- TRUE','INSTALL_PACKAGES <- !identical(Sys.getenv("BRA_BUNDLED_RUNTIME"), "1")'),$utf8)
        $sourceOverrides=@{$relative=$nativeBackend}
    }
    $bundle=New-BraNativeSourceBundle $product (Join-Path $staging 'app.zip') { Assert-Continue } $sourceOverrides
    $manifestPath=Join-Path $staging 'app.manifest.json'
    [IO.File]::WriteAllText((ConvertTo-BraIoPath $manifestPath),(@{sha256=$bundle.Sha256;files=$bundle.Files}|ConvertTo-Json -Depth 10 -Compress),$utf8)
    $useLibrary=$request.action -ceq 'analysis' -and $request.mode -cnotin @('core','manual-input','gene-range','opdetect','rseqtu')
    $cache=$null;$previousCacheSha=''
    if($useLibrary){
        Write-WorkerStatus 'Preparing' 'Preparing the existing shared database cache' 0
        $cache=New-BraNativeDatabaseArchive (Join-Path $work ('transfers\'+$request.job_id+'\cache-input')) { Assert-Continue }
        if($null -ne $cache){$previousCacheSha=$cache.PreviousPointerSha256}
    }
    $inputBytes=0L
    if($plan){foreach($input in $plan.Inputs){$inputBytes+=[long]$input.Bytes}}
    $bundleBytes=([IO.FileInfo]$bundle.Archive).Length
    $cacheBytes=if($cache){([IO.FileInfo]$cache.Archive).Length}else{0L}
    $requiredWork=2GB+2*($inputBytes+$bundleBytes+$cacheBytes)
    # The virtual size is a ceiling; qcow2 allocates blocks as the guest writes them.
    $workspaceGiB=[long][Math]::Max(32,[Math]::Ceiling((8GB+3*$inputBytes+2*($bundleBytes+$cacheBytes))/1GB))
    $workDrive=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($work))
    if($workDrive.AvailableFreeSpace -lt $requiredWork){
        throw "Insufficient temporary analysis space on $($workDrive.Name): at least $([Math]::Ceiling($requiredWork/1GB)) GiB required. Existing data preserved."
    }
    Assert-Continue;Write-WorkerStatus 'Starting' 'Verifying and starting the bundled runtime; no downloads' 0
    $profile=if ($request.mode -cin @('core','opdetect','de','enrichment','network','combined')) { 'core' } else { 'scientific' }
    $params=@{DedicatedWorker=$true;CpuProfile=$profile;NetworkProfile=$status.network_profile;WorkspaceGiB=$workspaceGiB;AssertContinue={ Assert-Continue }}
    if ($request.mode -ceq 'rseqtu') { $params.Component='rseqtu' }
    $runtime=Start-BraNativeRuntimeWorker @params
    $status.resources=$runtime.Resources
    $status.runtime_stage=$runtime.Stage
    if ($inputBytes -gt 24GB) {
        $capacity=(Check-Response (Invoke-BraRuntimeScript $runtime.Session "df -B1 --output=avail /home/bra/work | tail -n 1" -AssertContinue { Assert-Continue }) 'Guest workspace capacity').Trim()
        $guestFree=0L
        if (-not [long]::TryParse($capacity,[ref]$guestFree) -or $guestFree -lt (2GB+$inputBytes)) {
            throw 'The guest workspace did not grow enough to hold the selected inputs. No analysis started.'
        }
    }
    Assert-Continue;$remote='/home/bra/work/runs/'+$request.job_id
    $directories=@('/home/bra/work/files',$remote)
    if ($request.mode -ceq 'manual-input') { $directories+=@($remote+'/output') }
    if ($null -ne $plan) { $directories+=@($plan.Inputs | Where-Object { -not $_.PSObject.Properties['ReferenceContext'] } | ForEach-Object { $_.Directory }) }
    $setup="set -e`n"+(($directories | ForEach-Object { 'mkdir -p '+$_ }) -join "`n")+"`n"
    [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session $setup -AssertContinue { Assert-Continue }) 'Managed directories')
    $bridge=Join-Path $staging 'runtime_file_bridge.py';[IO.File]::Copy((Join-Path $PSScriptRoot 'runtime_file_bridge.py'),(ConvertTo-BraIoPath $bridge),$false)
    foreach ($path in @((Join-Path $support 'guest_job_runner.py'),$bridge)) {
        [void](Check-Response (Send-BraRuntimeFile $runtime.Session $path '/home/bra/work/files' -AssertContinue { Assert-Continue }) 'Trusted helpers')
    }
    if($request.mode -cin @('opdetect','rseqtu')){
        $operonHelpers=@('native_operon_guest.py','operon-reference-contract.json')
        if($request.mode -ceq 'rseqtu'){$operonHelpers+=@('rseqtu_runtime.py')}
        if($request.mode -ceq 'opdetect'){$operonHelpers+=@('opdetect_private_runtime.py',$opdetectContractName)}
        foreach($name in $operonHelpers){
            $operonHelper=Join-Path $staging $name;[IO.File]::Copy((Join-Path $support $name),(ConvertTo-BraIoPath $operonHelper),$false)
            [void](Check-Response (Send-BraRuntimeFile $runtime.Session $operonHelper '/home/bra/work/files' -AssertContinue { Assert-Continue }) 'Operon environment adapter')
        }
    }
    foreach ($path in @($bundle.Archive,$manifestPath)) { [void](Check-Response (Send-BraRuntimeFile $runtime.Session $path $remote -AssertContinue { Assert-Continue }) 'Source transfer') }
    [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session ('python3 /home/bra/work/files/runtime_file_bridge.py unpack '+$remote+'/app.zip '+$remote+'/app.manifest.json '+$remote+'/source'+"`n") 120000 -AssertContinue { Assert-Continue }) 'Authenticated unpack')
    if($useLibrary){
        if($null -ne $cache){
            foreach($path in @($cache.Archive,$cache.Manifest)){[void](Check-Response (Send-BraRuntimeFile $runtime.Session $path $remote -AssertContinue { Assert-Continue }) 'Shared cache transfer')}
            [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session ('python3 /home/bra/work/files/runtime_file_bridge.py unpack-cache '+$remote+'/cache.zip '+$remote+'/cache.manifest.json /home/bra/work/database-library'+"`n") 1800000 -AssertContinue { Assert-Continue }) 'Authenticated cache import')
        }else{[void](Check-Response (Invoke-BraRuntimeScript $runtime.Session "mkdir -p /home/bra/work/database-library`n" -AssertContinue { Assert-Continue }) 'New shared cache')}
    }
    $source=$remote+'/source/Application'
    if($request.mode -ceq 'opdetect'){
        $privateAssets=Join-Path $product 'Application\Runtime\Assets\opdetect'
        foreach($name in @('opdetect-private.zip','opdetect-private.manifest.json')){
            $asset=Join-Path $privateAssets $name;$stagedAsset=Join-Path $staging $name
            Copy-BraNativeFile $asset $stagedAsset { Assert-Continue }
            if((Get-BraFileSha256 $stagedAsset { Assert-Continue }) -cne (Get-BraFileSha256 $asset { Assert-Continue })){throw 'Private asset changed during owned staging'}
            [void](Check-Response (Send-BraRuntimeFile $runtime.Session $stagedAsset '/home/bra/work/files' -AssertContinue { Assert-Continue }) 'Pinned private model transfer')
        }
        [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session "python3 /home/bra/work/files/runtime_file_bridge.py unpack /home/bra/work/files/opdetect-private.zip /home/bra/work/files/opdetect-private.manifest.json /home/bra/work/files/opdetect-private`n" 120000 -AssertContinue { Assert-Continue }) 'Pinned private model unpack')
        [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session ('/bin/bash -n "'+$source+'/Modules/Operon Prediction Suite/Applications/OpDetect/App/run_opdetect_pipeline.sh"'+"`n") -AssertContinue { Assert-Continue }) 'Private native setup syntax')
    }
    if ($request.action -ceq 'analysis') {
        Write-WorkerStatus 'Staging' 'Staging inputs; originals remain unchanged' 0
        if($plan.PSObject.Properties['ReferenceContexts']){Send-BraDEReferenceContexts $plan $runtime.Session { Assert-Continue }}
        $stageInputs=@($plan.Inputs | Where-Object {-not $_.PSObject.Properties['ReferenceContext']})
        $stageTotal=[long]0;foreach($item in $stageInputs){$stageTotal+=[long]$item.Bytes}
        $stageDone=[long]0;$stageIndex=0;$stageWatch=[Diagnostics.Stopwatch]::StartNew()
        function Publish-InputStage([string]$Phase,[long]$Bytes,[bool]$Force=$false) {
            if(-not $Force -and $stageWatch.ElapsedMilliseconds -lt 1000){return}
            $stageWatch.Restart()
            $fileBytes=[long]$stageInput.Bytes;$fileDone=[Math]::Min($fileBytes,[Math]::Max(0L,$Bytes))
            $phaseDone=if($Phase -ceq 'Copying and verifying'){0.5*$fileDone}else{0.5*$fileBytes+0.5*$fileDone}
            $sent=$stageDone+$(if($Phase -ceq 'Transferring and verifying'){$fileDone}else{0L})
            $overall=if($stageTotal -gt 0){100.0*($stageDone+$phaseDone)/$stageTotal}else{0.0}
            $status.staging=[ordered]@{phase=$Phase;file_name=[IO.Path]::GetFileName($stageInput.Host);file_index=$stageIndex;files_total=$stageInputs.Count;files_completed=($stageIndex-1);file_bytes=$fileBytes;file_bytes_done=$fileDone;transfer_bytes_done=$sent;bytes_total=$stageTotal;percent=[Math]::Min(100.0,$overall);updated_utc=[DateTime]::UtcNow.ToString('o')}
            $message=('{0}: file {1}/{2} - {3} | current {4:N2}/{5:N2} GB | transferred {6:N2}/{7:N2} GB | staging {8:N0}%' -f $Phase,$stageIndex,$stageInputs.Count,$status.staging.file_name,($fileDone/1e9),($fileBytes/1e9),($sent/1e9),($stageTotal/1e9),$overall)
            Write-WorkerStatus 'Staging' $message ([int][Math]::Min(4,[Math]::Floor($overall*4/100)))
        }
        foreach ($stageInput in $stageInputs) {
            $stageIndex++
            Assert-Continue;$directory=Join-Path $staging ('inputs\'+[IO.Path]::GetFileName($stageInput.Directory));[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $directory))
            $copy=Join-Path $directory ([IO.Path]::GetFileName($stageInput.Host))
            Publish-InputStage 'Copying and verifying' 0 $true
            Copy-BraNativeFile $stageInput.Host $copy { Assert-Continue } -ExpectedSha256 $stageInput.Sha256 -Progress {param($done,$total) Publish-InputStage 'Copying and verifying' $done}
            Publish-InputStage 'Transferring and verifying' 0 $true
            [void](Check-Response (Send-BraRuntimeFile $runtime.Session $copy $stageInput.Directory -AssertContinue { Assert-Continue } -ExpectedSha256 $stageInput.Sha256 -Progress {param($done,$total) Publish-InputStage 'Transferring and verifying' $done}) 'Verified input transfer')
            $stageDone+=[long]$stageInput.Bytes
            $status.staging.files_completed=$stageIndex;$status.staging.transfer_bytes_done=$stageDone
        }
        $status.staging=$null
        $config=Join-Path $staging 'configuration.json';[IO.File]::WriteAllText((ConvertTo-BraIoPath $config),($plan.Configuration|ConvertTo-Json -Depth 50 -Compress),$utf8)
        [void](Check-Response (Send-BraRuntimeFile $runtime.Session $config $remote -AssertContinue { Assert-Continue }) 'Configuration transfer')
        if($request.mode -ceq 'opdetect'){
            . (Join-Path $support 'native_opdetect_launch.ps1')
            $launch=New-BraOpDetectLaunch $plan.Configuration $request.job_id (Join-Path $product 'Application') (Join-Path $staging 'opdetect-launch.sh')
            [void](Check-Response (Send-BraRuntimeFile $runtime.Session $launch $remote -AssertContinue { Assert-Continue }) 'Original OpDetect export orchestration')
            [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session ('/bin/bash -n '+$remote+'/opdetect-launch.sh'+"`n") -AssertContinue { Assert-Continue }) 'Original OpDetect launch syntax')
        }
        if ($request.mode -ceq 'manual-input') {
            $helperOutput=if ($plan.Configuration.helper_action -ceq 'editor-use') { $plan.Configuration.output_dir } elseif ($plan.Configuration.helper_action -ceq 'editor-import') { $plan.Configuration.output_dir+'/import.json' } else { $plan.Configuration.output_dir+'/manual_input.xlsx' }
            $arguments=@(($source+'/Modules/Shared Downstream Components/Python/manual_input_workbook.py'),
                [string]$plan.Configuration.helper_action,'--profile',[string]$plan.Configuration.helper_profile,
                '--input',[string]$plan.Configuration.input_file,'--output',$helperOutput)
        } elseif ($request.mode -ceq 'kegg-species') {
            $arguments=@(($source+'/Modules/Scientific Expansion/Backend/scientific_expansion.py'),'kegg-species','--organism',[string]$plan.Configuration.organism)
        } elseif ($request.mode -ceq 'string-species') {
            $arguments=@(($source+'/Modules/Scientific Expansion/Backend/scientific_expansion.py'),'string-species','--taxid',[string]$plan.Configuration.taxid)
        } elseif ($request.mode -ceq 'string') {
            $arguments=@(($source+'/Modules/Scientific Expansion/Backend/scientific_expansion.py'),'string','--gene-list',[string]$plan.Configuration.gene_list,'--taxid',[string]$plan.Configuration.taxid,'--output-dir',[string]$plan.Configuration.output_dir)
            foreach($key in @('identifier_aliases','gene_column','expression_edges','network_type','required_score','add_nodes')){
                if($plan.Configuration.PSObject.Properties[$key] -and -not [string]::IsNullOrEmpty([string]$plan.Configuration.$key)){$arguments+=@(('--'+$key.Replace('_','-')),[string]$plan.Configuration.$key)}
            }
        } elseif ($request.mode -cin @('pathway-offline','pathway')) {
            $arguments=@(($source+'/Modules/Scientific Expansion/Backend/scientific_expansion.py'),'pathway',
                '--gene-list',[string]$plan.Configuration.gene_list,'--universe',[string]$plan.Configuration.universe,
                '--output-dir',[string]$plan.Configuration.output_dir)
            foreach ($key in @('term2gene','biocyc_mapping','metacyc_mapping','gene_column','universe_column')) {
                if ($plan.Configuration.PSObject.Properties[$key] -and $plan.Configuration.$key) {
                    $arguments+=@(('--'+$key.Replace('_','-')),[string]$plan.Configuration.$key)
                }
            }
            if($request.mode -ceq 'pathway' -and $plan.Configuration.PSObject.Properties['kegg_organism'] -and $plan.Configuration.kegg_organism){
                $arguments+=@('--kegg-organism',[string]$plan.Configuration.kegg_organism,'--kegg-confirmed')
            }
        } elseif ($request.mode -cin @('opdetect','rseqtu')) {
            $arguments=@('/home/bra/work/files/native_operon_guest.py','run',$request.mode,$source,($remote+'/configuration.json'))
        } elseif ($request.mode -ceq 'core') {
            $arguments=@(($source+'/App/backend/scripts/run_pipeline.py'),'--config',($remote+'/configuration.json'))
            if ($request.dry_run) { $arguments+=@('--dry-run') }
        } else {
            $arguments=@('-c','import subprocess,sys; sys.exit(subprocess.call(["/bin/bash",sys.argv[1],sys.argv[2],sys.argv[3]]))',($source+'/Modules/Shared Downstream Components/App/run_downstream.sh'),$request.mode,($remote+'/configuration.json'))
        }
    } else {
        if ($request.mode -cin @('opdetect','rseqtu')) {
            $arguments=@('/home/bra/work/files/native_operon_guest.py','check',$request.mode,$source)
        } elseif ($request.mode -ceq 'core') {
            if ($request.analysis_type -cnotin @('short','long','both')) { throw 'Invalid processing check type' }
            $arguments=@(($source+'/App/backend/scripts/check_environment.py'),'--analysis-type',[string]$request.analysis_type)
        } else {
            $checker=if ($request.mode -ceq 'de') { 'check_de.sh' } else { 'check_downstream.sh' }
            $arguments=@('-c','import subprocess,sys; sys.exit(subprocess.call(["/bin/bash",sys.argv[1]]))',($source+'/Modules/Shared Downstream Components/App/'+$checker))
        }
    }
    if($useLibrary){
        # Same scientific argv and options; only the writable shared library is relocated.
        $launch='import os,subprocess,sys;os.environ["BRA_DATABASE_LIBRARY"]=sys.argv[1];sys.exit(subprocess.call([sys.executable,*sys.argv[2:]]))'
        $arguments=@('-c',$launch,'/home/bra/work/database-library')+$arguments
    }
    $environment=if ($request.mode -ceq 'core') { 'core' } elseif($request.mode -ceq 'opdetect'){'opdetect'} elseif($request.mode -ceq 'rseqtu'){'rseqtu'} else { 'downstream' }
    $nativeRequest=New-BraGuestJobRequest $environment python $arguments;$nativeRequest.job_id=$request.job_id
    $requests=Join-Path $stateRoot 'requests';[void][IO.Directory]::CreateDirectory($requests)
    $requestFile=Join-Path $requests ($request.job_id+'.json');Write-BraGuestJobRequest $nativeRequest $requestFile
    [void](Check-Response (Send-BraRuntimeFile $runtime.Session $requestFile '/home/bra/work/requests' -AssertContinue { Assert-Continue }) 'Typed request')
    Assert-Continue
    $known='UserKnownHostsFile="'+(Join-Path $runtime.Stage 'known_hosts').Replace('\','/')+'"'
    $values=@('-F','none','-i',(Join-Path $runtime.Stage 'private\client_ed25519'),'-p',[string]$runtime.Session.Port,
        '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
        '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','bra@127.0.0.1','bash -s')
$localTimeZone=[Windows.Globalization.Calendar,Windows.Globalization,ContentType=WindowsRuntime]::new().GetTimeZone()
if($localTimeZone.Length -gt 128 -or $localTimeZone -cnotmatch '^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$'){throw 'Windows local IANA time zone could not be admitted; no job started'}
$zoneDirectory='/home/bra/bra-build/envs/prok-rnaseq-downstream/share/zoneinfo'
$zoneCheck="PYTHONTZPATH='"+$zoneDirectory+"' python3 -c 'from zoneinfo import ZoneInfo; ZoneInfo(`""+$localTimeZone+"`")'`n"
[void](Check-Response (Invoke-BraRuntimeScript $runtime.Session $zoneCheck -AssertContinue { Assert-Continue }) 'Windows local time zone')
$status['time_zone']=$localTimeZone
$status['time_zone_data']=$zoneDirectory
$command="TZ='"+$localTimeZone+"' TZDIR='"+$zoneDirectory+"' PYTHONTZPATH='"+$zoneDirectory+"' python3 /home/bra/work/files/guest_job_runner.py run /home/bra/work/requests/"+$request.job_id+".json`n"
    $client=Start-BraNativeClientProcess (Join-Path $runtime.Session.Clients 'ssh.exe') $values $utf8.GetBytes($command)
    $stdout=[IO.File]::Open((Join-Path $job 'stdout.log'),[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::Read)
    $stderr=[IO.File]::Open((Join-Path $job 'stderr.log'),[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::Read)
    $offsets=@{stdout=0L;stderr=0L};Write-WorkerStatus 'Running' 'Bundled job running; live logs available' 0
    $logOutage=$null
    while ($true) {
        if ((Test-Stop) -and -not $cancelled) {
            Write-WorkerStatus 'Stopping' 'Stopping owned guest job; staged files retained' 0
            [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session ('python3 /home/bra/work/files/guest_job_runner.py cancel '+$request.job_id+"`n") 30000) 'Guest cancellation');$cancelled=$true
        }
        $progressArgument=if ($request.mode -cin @('manual-input','pathway-offline','pathway','kegg-species','string','string-species')) { '' } else { ' '+$request.mode }
        $command='python3 /home/bra/work/files/runtime_file_bridge.py logs '+$request.job_id+' '+$offsets.stdout+' '+$offsets.stderr+$progressArgument+"`n"
        $logResponse=$null
        $transportError=$null
        try {
            $logResponse=Invoke-BraRuntimeScript $runtime.Session $command
        } catch {
            if ($_.Exception.Message -cne 'Owned client timed out') { throw }
            $transportError=$_.Exception.Message
        }
        if ($null -ne $logResponse -and (Test-LiveLogSshTimeout $logResponse)) {
            $transportError=$logResponse.Stderr.Trim()
        }
        if ($transportError) {
            if ($runtime.Process.HasExited) { throw ('Bundled runtime exited during live-log polling: '+$transportError) }
            if ($null -eq $logOutage) { $logOutage=[Diagnostics.Stopwatch]::StartNew() }
            if ($logOutage.Elapsed.TotalMinutes -ge 5) {
                throw ('Bundled runtime did not answer live-log requests for five minutes. Last error: '+$transportError)
            }
            # Retry the read at the same offsets without restarting the scientific job.
            if (-not $cancelled -and -not (Test-Stop)) {
                Write-WorkerStatus 'Running' 'Waiting for the bundled runtime to answer. Reconnecting to live logs.' $status.percent
            }
            Start-Sleep -Seconds 3
            continue
        }
        $logs=(Check-Response $logResponse 'Live logs') | ConvertFrom-Json
        if ($null -ne $logOutage -and -not $cancelled -and -not (Test-Stop)) {
            Write-WorkerStatus 'Running' 'Bundled job running; live logs reconnected' $status.percent
        }
        $logOutage=$null
        $received=0
        foreach ($name in @('stdout','stderr')) {
            $data=[Convert]::FromBase64String($logs.streams.$name.base64);$target=if ($name -ceq 'stdout') { $stdout } else { $stderr }
            $target.Write($data,0,$data.Length);$target.Flush($true);$offsets[$name]=[long]$logs.streams.$name.next;$received+=$data.Length
        }
        if ($logs.PSObject.Properties['progress'] -and $null -ne $logs.progress -and -not $cancelled) {
            $status.progress=$logs.progress
            $field=if ($logs.progress.PSObject.Properties['overall_percent']) { 'overall_percent' } else { 'percent' }
            if ($logs.progress.PSObject.Properties[$field]) {
                $percent=0.0
                if ([double]::TryParse([string]$logs.progress.$field,[Globalization.NumberStyles]::Float,[Globalization.CultureInfo]::InvariantCulture,[ref]$percent) -and -not [double]::IsNaN($percent) -and -not [double]::IsInfinity($percent)) {
                    Write-WorkerStatus 'Running' 'Bundled job running; genuine pipeline progress available' ([Math]::Max(0,[Math]::Min(94,[int]$percent)))
                }
            }
        }
        $running=-not $client.Process.HasExited;if ($running) { [Threading.Thread]::Sleep(500) }
        if (-not $running -and $received -eq 0) { break }
    }
    $result=Complete-BraNativeClientProcess $client;$client=$null
    Assert-Continue
    if($useLibrary){
        Write-WorkerStatus 'Retrieving' 'Saving the shared database cache before result retrieval' 95
        try{
            $selected=Receive-BraNativeDatabaseLibrary $runtime.Session $remote (Join-Path $work ('transfers\'+$request.job_id+'\cache-output')) $previousCacheSha { Assert-Continue }
            if($null -ne $selected){$status.cache_generation=$selected.Generation}
        }catch [OperationCanceledException]{throw}
        catch{
            # Cache persistence is reported independently; never lose valid scientific outputs.
            $status.cache_warning=$_.Exception.Message
            [IO.File]::WriteAllText((Join-Path $job 'cache-warning.log'),$status.cache_warning,$utf8)
        }
    }
    $guest=(Check-Response $result 'Guest job') | ConvertFrom-Json
    if ($cancelled -or (Test-Stop) -or $guest.state -ceq 'Cancelled') { throw [OperationCanceledException]::new('Stopped; staged results retained') }
    if ($guest.state -cne 'Succeeded') { throw ('Native job '+$guest.state+'; inspect retained stdout/stderr') }
    if ($null -ne $plan -and $plan.HostOutput) {
        Write-WorkerStatus 'Retrieving' 'Verifying results; existing directories never overwritten' 95
        $component=if($runtime.PSObject.Properties['Component'] -and $null -ne $runtime.Component){@{id=$runtime.Component.Id;sha256=$runtime.Component.Sha256;prefix=$runtime.Component.Prefix}}else{$null}
        $provenance=@{storage_root=$work;runtime_stage=$runtime.Stage;development_only=[bool]$Development;science_sha256=$runtime.Science;base_sha256=$runtime.Base;component=$component;cpu=$runtime.Cpu;resources=$runtime.Resources;network_profile=$status.network_profile;cache_generation=$status.cache_generation;cache_warning=$status.cache_warning;application_sha256=$bundle.Sha256;bridge_sha256=(Get-BraFileSha256 $bridge);inputs=$plan.Inputs;request=$nativeRequest;original_windows_configuration=$request.configuration}
        $path=Join-Path $job 'native-runtime.json';[IO.File]::WriteAllText($path,($provenance|ConvertTo-Json -Depth 20 -Compress),$utf8)
        [void](Check-Response (Send-BraRuntimeFile $runtime.Session $path $remote -AssertContinue { Assert-Continue }) 'Provenance transfer')
        Write-WorkerStatus 'Retrieving' 'Packaging completed results; large files can take time. Stop remains available.' 95
        $finish=@"
set -e
python3 - <<'PY'
import json,pathlib,shutil,sys
root=pathlib.Path('$remote');out=root/'output'
meta=out/'Intermediate files/Provenance';meta.mkdir(parents=True,exist_ok=True)
shutil.copy2(root/'native-runtime.json',meta/'Native runtime.json')
if '$($request.mode)' == 'core':
    sys.path.insert(0,'$source/App/backend')
    from rnaseq_suite.paths import processing_log_folder_name
    from rnaseq_suite.report import refresh_checksum_entries
    config=json.loads((root/'configuration.json').read_text(encoding='utf-8-sig'))
    log_directory=out/processing_log_folder_name(str(config['project']['name']))
    log_directory.mkdir(parents=True,exist_ok=True)
    logs=pathlib.Path('/home/bra/work/jobs/$($request.job_id)')
    for name in ('stdout.log','stderr.log'):
        shutil.copy2(logs/name,log_directory/name)
    checksum=next(path for path in (out/'intermediate/Checksums.sha256',out/'Intermediate files/Checksums.sha256') if path.is_file())
    updated=[log_directory/'stdout.log',log_directory/'stderr.log',meta/'Native runtime.json']
mode='$($request.mode)'
if mode in ('de','enrichment','network','combined'):
    import re
    logs=pathlib.Path('/home/bra/work/jobs/$($request.job_id)')
    completion=None
    with (logs/'stdout.log').open(encoding='utf-8',errors='replace') as stream:
        for line in stream:
            match=re.match(r'^RUN END\t[^\r\n]*\tstatus=(completed|partial)\t',line)
            if match:completion=match.group(1)
    reports={'de':'Differential expression interactive.html','enrichment':'GO enrichment interactive.html',
             'network':'Network analysis interactive.html','combined':'Functional enrichment and co-expression interactive.html'}
    reasons=[]
    if not (out/reports[mode]).is_file():reasons.append('html_report_unavailable')
    if mode=='combined' and (out/'Functional run status.json').is_file():reasons.append('go_mapping_unavailable')
    if completion=='partial' and not reasons:reasons.append('pipeline_partial')
    if completion is None:reasons.append('completion_status_unavailable')
    metadata=out/'Intermediate files/Metadata';metadata.mkdir(parents=True,exist_ok=True)
    (metadata/'Analysis completion.json').write_text(
        json.dumps({'schema':1,'mode':mode,'partial':bool(reasons),'reasons':reasons},sort_keys=True)+'\n',encoding='utf-8')
if '$($request.mode)' in ('opdetect','rseqtu','de','enrichment','network','combined'):
    logs=pathlib.Path('/home/bra/work/jobs/$($request.job_id)')
    with (out/'Analysis log.log').open('ab') as target:
        for name in ('stdout.log','stderr.log'):
            with (logs/name).open('rb') as incoming:shutil.copyfileobj(incoming,target)
mode='$($request.mode)'
if mode in ('core','de','enrichment','network','combined'):
    sys.path.insert(0,'$source/Modules/Shared Downstream Components/Python')
    try:
        from analysis_files_map import generate_map, MANIFEST_PATH
        config=json.loads((root/'configuration.json').read_text(encoding='utf-8-sig'))
        page=generate_map(out,'processing' if mode=='core' else mode,config)
        if mode=='core':
            updated.extend([page,out/MANIFEST_PATH])
    except Exception as error:
        print('WARNING: Final analysis map could not be refreshed:',error,file=sys.stderr)
    if mode=='core':
        refresh_checksum_entries(out,updated,checksum_path=checksum)
PY
python3 /home/bra/work/files/runtime_file_bridge.py pack $remote/output $remote/results.zip
"@
        [void](Check-Response (Invoke-BraRuntimeScript $runtime.Session $finish 0 -AssertContinue { Assert-Continue }) 'Results package')
        $transfers=Join-Path $work ('transfers\'+$request.job_id);[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $transfers))
        Write-WorkerStatus 'Retrieving' 'Downloading verified results; large files can take time. Stop remains available.' 96
        $archive=Receive-BraRuntimeFile $runtime.Session ($remote+'/results.zip') (Join-Path $transfers 'results.zip') { Assert-Continue }
        $manifest=Receive-BraRuntimeFile $runtime.Session ($remote+'/results.manifest.json') (Join-Path $transfers 'results.manifest.json') { Assert-Continue }
        $verified=Join-Path $work ('results\'+$request.job_id);[void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath (Join-Path $work 'results')))
        Write-WorkerStatus 'Retrieving' 'Unpacking and verifying every result file' 97
        [void](Expand-BraVerifiedResults $archive $manifest $verified { Assert-Continue });Assert-Continue
        [IO.File]::Copy($manifest,(Join-Path $job 'retrieval.manifest.json'),$false)
        foreach ($input in $plan.Inputs) { if ((Get-BraFileSha256 $input.Host { Assert-Continue }) -cne $input.Sha256) { throw 'Original input changed; verified results retained without publication' } }
        if($request.mode -cin @('opdetect','rseqtu')){
            Assert-Continue;$status.shutdown_clean=Stop-BraNativeRuntimeWorker $runtime
            if(-not $status.shutdown_clean){throw 'Runtime shutdown was not clean; operon results retained privately without publication'}
            $runtime=$null;Assert-Continue
        }
        Write-WorkerStatus 'Retrieving' 'Publishing verified results to the final folder' 98
        $status.output=Publish-BraNativeResults $verified $manifest $plan.HostOutput $product $stateRoot { Assert-Continue } -ManagedManualInput:($request.mode-ceq'manual-input')
    }
} catch [OperationCanceledException] { $cancelled=$true;$failure=$_.Exception.Message }
catch { $failure=$_.Exception.ToString() }
finally {
    if ($null -ne $client) { if (-not $client.Process.HasExited) { $client.Process.Kill();$client.Process.WaitForExit() };$client.Process.Dispose() }
    if ($null -ne $stdout) { $stdout.Dispose() };if ($null -ne $stderr) { $stderr.Dispose() }
    Write-WorkerStatus 'ShuttingDown' 'Closing owned runtime; preserving diagnostics' 99
    if ($null -ne $runtime) { $status.shutdown_clean=Stop-BraNativeRuntimeWorker $runtime;if (-not $status.shutdown_clean) { $failure='Runtime shutdown was not clean; completion cannot be claimed' } }
    if ($failure) {
        if ($logOutput -and -not $status.output) {
            try { $status.log_output=Publish-BraNativeFailureLogs $job $logOutput $product $stateRoot $failure ([string]$request.configuration.project.name) }
            catch { $status.log_export_warning=$_.Exception.Message }
        }
        $state=if ($cancelled -and $status.shutdown_clean -ne $false) { 'Cancelled' } else { 'Failed' }
        if ($status.Contains('log_export_warning')) { $failure+='; could not export result-folder logs: '+$status.log_export_warning }
        Write-WorkerStatus $state $failure 0
    }
    else {
        $partial=Test-PartialAnalysisOutput
        $status.analysis_partial=[bool]$partial
        $message=if($partial){'Completed with partial analysis results; see Analysis log.log for skipped or unavailable optional outputs.'}elseif($status.cache_warning){'Completed and cleanly stopped; cache persistence warning: '+$status.cache_warning}else{'Completed and cleanly stopped'}
        if ($partial -and $status.cache_warning) { $message+=' Cache persistence warning: '+$status.cache_warning }
        if ($status.Contains('analysis_status_warning')) { $message+=' '+$status.analysis_status_warning }
        Write-WorkerStatus 'Succeeded' 'Verifying saved results and cleaning temporary workspace' 99
        try{$status.scratch_bytes_removed=Remove-BraCompletedNativeJobScratch $request.job_id}
        catch{$status.cleanup_warning=$_.Exception.Message;$message+='; workspace cleanup warning: '+$status.cleanup_warning}
        Write-WorkerStatus 'Succeeded' $message 100
    }
}
if ($status.state -ceq 'Cancelled') { exit 130 }
if ($status.state -cne 'Succeeded') { exit 1 }
exit 0
