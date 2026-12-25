# Reuse the original GUI's export/report orchestration, not a second scientific pipeline.
Set-StrictMode -Version Latest
function New-BraOpDetectLaunch([object]$Configuration,[string]$JobId,[string]$Application,[string]$Destination) {
    if($JobId -cnotmatch '^[0-9a-f]{32}$'){throw 'Invalid job identity'}
    $gui=Join-Path $Application 'Modules\Operon Prediction Suite\Applications\OpDetect\App\opdetect.ps1'
    $tokens=$null;$errors=$null;$tree=[Management.Automation.Language.Parser]::ParseFile($gui,[ref]$tokens,[ref]$errors);if($errors.Count){throw 'Original OpDetect GUI source parse failed'}
    $assignments=@($tree.FindAll({param($n)$n -is [Management.Automation.Language.AssignmentStatementAst] -and $n.Left -is [Management.Automation.Language.VariableExpressionAst] -and $n.Left.VariablePath.UserPath -ceq 'launchText'},$true))
    if($assignments.Count -ne 1){throw 'OpDetect orchestration source changed'}
    $expression=$assignments[0].Right.Find({param($n)$n -is [Management.Automation.Language.ExpandableStringExpressionAst]},$true)
    $digest=[Security.Cryptography.SHA256]::Create()
    try{$hash=[BitConverter]::ToString($digest.ComputeHash([Text.Encoding]::UTF8.GetBytes($expression.Extent.Text))).Replace('-','').ToLowerInvariant()}finally{$digest.Dispose()}
    if($hash -cne '967d9b84ca8afc3f57b508719c05b9983e7e2eaa00d4691b2ca24f0e260ddfe1'){throw 'Unqualified scientific/export orchestration change'}
    $quote=$tree.Find({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -ceq 'Convert-ToBashSingleQuoted'},$true)
    . ([scriptblock]::Create($quote.Extent.Text))
    $projectId=[string]$Configuration.PROJECT_ID;$projectDisplayName=[regex]::Replace($projectId,'[._-]+',' ').Trim()
    if(-not $projectDisplayName){$projectDisplayName='OpDetect project'}
    $runId=$JobId;$root='/home/bra/work/runs/'+$JobId;$guiRunDir=$root
    $internalOut=$root+'/internal-output';$exportDirWsl=$root+'/output'
    $referenceWsl=[string]$Configuration.REFERENCE_FA;$annotationWsl=[string]$Configuration.ANNOTATION_GFF
    $progressPathWsl=$root+'/opdetect-progress.tsv';$stepTimingPathWsl=$root+'/step-timings.tsv';$liveLogPathWsl=$root+'/output/Analysis log.log'
    $copyBamBaiToIgv=[bool]$Configuration.COPY_BAM_BAI_TO_IGV;$copyBamBaiValue=if($copyBamBaiToIgv){'1'}else{'0'}
    $annotationFeature=[string]$Configuration.ANNOTATION_FEATURE;$topologyMode=[string]$Configuration.REPLICON_TOPOLOGY
    $thresholdInvariant=[Convert]::ToString($Configuration.PREDICTION_THRESHOLD,[Globalization.CultureInfo]::InvariantCulture)
    $threadsBox=[pscustomobject]@{Value=$Configuration.THREADS};$sampleTable=[pscustomobject]@{Rows=$Configuration.SAMPLES}
    $text=. ([scriptblock]::Create('return '+$expression.Extent.Text))
    $oldStart=$text.IndexOf('CONDA_ROOT=""',[StringComparison]::Ordinal);$oldEnd=$text.IndexOf('set +e',$oldStart,[StringComparison]::Ordinal)
    if($oldStart -lt 0 -or $oldEnd -le $oldStart){throw 'Original environment bootstrap changed'}
    $app='/home/bra/work/runs/'+$JobId+'/source/Application/Modules/Operon Prediction Suite/Applications/OpDetect/App'
    $prefix="export WSL_DISTRO_NAME='Bundled Linux development'`ncd "+(Convert-ToBashSingleQuoted $app)+"`n"
    $text=$text.Substring(0,$oldStart)+$prefix+$text.Substring($oldEnd)
    $text=$text.Replace('mkdir -p "$RUN_DIR"','mkdir -p "$RUN_DIR" "$EXPORT_DIR"')
    $text=$text.Replace('/root/opdetect_pipeline/scripts/',$app+'/scripts/').Replace('bash run_opdetect_pipeline.sh "'+$guiRunDir+'/config.env"','bash run_opdetect_pipeline.sh "'+$guiRunDir+'/opdetect-config.env"')
    # Template arguments with spaces must remain one argv element.
    $text=$text.Replace('python '+$app+'/scripts/','python '+(Convert-ToBashSingleQuoted ($app+'/scripts/')))
    $text=$text.Replace($guiRunDir+'/config.env',$guiRunDir+'/opdetect-config.env')
    $text=$text.Replace('$RUN_DIR/config.env','$RUN_DIR/opdetect-config.env')
    $text=$text.Replace('Internal WSL working directory:','Internal bundled Linux working directory:').Replace('Windows export directory (WSL path):','Windows export directory (guest staging path):').Replace('[WSL / LINUX MACHINE]','[BUNDLED LINUX MACHINE]').Replace('WSL distribution:','Runtime:').Replace('Memory available to WSL:','Memory available to bundled Linux:')
    $stream=[IO.File]::Open($Destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try{$bytes=(New-Object Text.UTF8Encoding($false)).GetBytes($text);$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)}finally{$stream.Dispose()}
    return $Destination
}
