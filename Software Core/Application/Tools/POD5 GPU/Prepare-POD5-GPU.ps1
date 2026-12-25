param([string]$DoradoExe,[string]$ModelDirectory,[string]$Pod5Directory,[string]$OutputDirectory,[switch]$Recursive)
$ErrorActionPreference='Stop'
Set-StrictMode -Version Latest
foreach($module in @('Microsoft.PowerShell.Utility','Microsoft.PowerShell.Management')){
    Import-Module (Join-Path $env:SystemRoot ('System32\WindowsPowerShell\v1.0\Modules\'+$module+'\'+$module+'.psd1'))
}

function Assert-BraPod5PlainPath([string]$Path) {
    $full=[IO.Path]::GetFullPath($Path)
    if($full.StartsWith('\\')){throw 'Use a local drive path for GPU preparation'}
    $current=$full
    while($current){
        if(Test-Path -LiteralPath $current){
            if(([IO.File]::GetAttributes($current) -band [IO.FileAttributes]::ReparsePoint) -ne 0){throw 'Linked files or directories are not accepted'}
        }
        $current=[IO.Path]::GetDirectoryName($current)
    }
    return $full
}
function Get-BraPod5Inventory([string]$Root,[switch]$Pod5Only,[switch]$Recurse) {
    $rootPath=Assert-BraPod5PlainPath $Root
    if(-not [IO.Directory]::Exists($rootPath)){throw ('Missing input directory: '+$rootPath)}
    $pending=New-Object 'Collections.Generic.Stack[string]';$pending.Push($rootPath)
    $rows=New-Object 'Collections.Generic.List[object]'
    while($pending.Count){
        $directory=$pending.Pop()
        foreach($entry in [IO.Directory]::GetFileSystemEntries($directory)){
            [void](Assert-BraPod5PlainPath $entry)
            if([IO.Directory]::Exists($entry)){if($Recurse){$pending.Push($entry)};continue}
            if($Pod5Only -and [IO.Path]::GetExtension($entry) -ine '.pod5'){continue}
            $rows.Add([pscustomobject]@{path=$entry.Substring($rootPath.TrimEnd('\').Length+1).Replace('\','/');
                bytes=(New-Object IO.FileInfo($entry)).Length;sha256=(Get-FileHash -LiteralPath $entry -Algorithm SHA256).Hash.ToLowerInvariant()})
        }
    }
    return @($rows.ToArray()|Sort-Object path)
}
function ConvertTo-BraPod5Argument([string]$Value) {
    if($null -eq $Value -or $Value.Contains([char]0)){throw 'Invalid caller argument'}
    $escaped=[regex]::Replace($Value,'(\\*)"','$1$1\"')
    return '"'+[regex]::Replace($escaped,'(\\+)$','$1$1')+'"'
}
function Invoke-BraPod5BinaryCaller([string]$Executable,[string[]]$Arguments,[string]$Output,[string]$Log,[string]$WorkingDirectory,[switch]$ModelCheck) {
    $info=New-Object Diagnostics.ProcessStartInfo
    $info.FileName=$Executable;$info.Arguments=(($Arguments|ForEach-Object {ConvertTo-BraPod5Argument $_}) -join ' ')
    $info.WorkingDirectory=$WorkingDirectory;$info.UseShellExecute=$false;$info.CreateNoWindow=$true
    $info.RedirectStandardOutput=$true;$info.RedirectStandardError=$true
    $info.StandardErrorEncoding=New-Object Text.UTF8Encoding($false)
    $info.EnvironmentVariables['CUDA_CACHE_PATH']=Join-Path $WorkingDirectory 'cuda-cache'
    if($ModelCheck){
        $info.EnvironmentVariables['DORADO_CDN_URL_OVERRIDE']='http://127.0.0.1:0'
        $info.EnvironmentVariables['NO_PROXY']='*';$info.EnvironmentVariables['no_proxy']='*'
        foreach($key in @('dorado_proxy','dorado_proxy_port','http_proxy','https_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','all_proxy')){
            $info.EnvironmentVariables.Remove($key)
        }
    }
    $process=New-Object Diagnostics.Process;$process.StartInfo=$info
    $stream=$null;$started=$false
    try {
        $stream=[IO.File]::Open($Output,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::Read)
        if(-not $process.Start()){throw 'Dorado did not start'};$started=$true
        # BAM must bypass PowerShell text redirection.
        $copy=$process.StandardOutput.BaseStream.CopyToAsync($stream)
        $errorText=$process.StandardError.ReadToEndAsync()
        while(-not $process.WaitForExit(1000)){
            if($copy.IsFaulted){[void]$copy.GetAwaiter().GetResult()}
            Write-Progress -Activity 'POD5 GPU basecalling' -Status 'Dorado is running; Ctrl+C stops the owned process'
        }
        [void]$copy.GetAwaiter().GetResult();$stream.Flush($true)
        [IO.File]::WriteAllText($Log,$errorText.Result,(New-Object Text.UTF8Encoding($false)))
        if($process.ExitCode -ne 0 -or $errorText.Result -match '(?m)^(?:\[[^\]\r\n]+\]\s+)?\[(error|critical)\](?:\s|$)'){throw ('Dorado failed or reported an error; inspect '+$Log)}
    } finally {
        if($started -and -not $process.HasExited){$process.Kill();$process.WaitForExit()}
        $process.Dispose();if($null -ne $stream){$stream.Dispose()}
        Write-Progress -Activity 'POD5 GPU basecalling' -Completed
    }
}
function Invoke-BraPod5GpuPreparation {
    param([Parameter(Mandatory=$true)][string]$DoradoExe,[Parameter(Mandatory=$true)][string]$ModelDirectory,
        [Parameter(Mandatory=$true)][string]$Pod5Directory,[Parameter(Mandatory=$true)][string]$OutputDirectory,[switch]$Recursive)
    $output=Assert-BraPod5PlainPath $OutputDirectory
    $parent=[IO.Path]::GetDirectoryName($output)
    if(-not $parent -or -not [IO.Directory]::Exists($parent) -or (Test-Path -LiteralPath $output)){throw 'Choose a new output directory inside an existing parent; existing results are preserved'}
    $ancestor=$parent
    while($ancestor){
        if([IO.File]::Exists((Join-Path $ancestor 'Bacterial RNA Analysis.exe')) -and [IO.Directory]::Exists((Join-Path $ancestor 'Application'))){throw 'Choose outputs outside the application folders'}
        $ancestor=[IO.Path]::GetDirectoryName($ancestor)
    }
    $tool=Assert-BraPod5PlainPath $DoradoExe
    if([IO.Path]::GetFileName($tool) -cne 'dorado.exe' -or [IO.Path]::GetFileName([IO.Path]::GetDirectoryName($tool)) -cne 'bin'){throw 'Select bin\dorado.exe from the official Windows 2.1.2 archive'}
    $toolRoot=[IO.Path]::GetDirectoryName([IO.Path]::GetDirectoryName($tool))
    $contract=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'qualified-dorado.json') -Raw -Encoding UTF8|ConvertFrom-Json
    $vendor=@(Get-BraPod5Inventory $toolRoot -Recurse)
    if(($vendor|ConvertTo-Json -Depth 6 -Compress) -cne ($contract.vendor_files|Sort-Object path|ConvertTo-Json -Depth 6 -Compress)){throw 'Dorado vendor files differ from the qualified Windows 2.1.2 distribution'}
    $model=Assert-BraPod5PlainPath $ModelDirectory
    $modelName=[IO.Path]::GetFileName($model.TrimEnd('\'))
    $modelContract=@($contract.models|Where-Object {$_.name -ceq $modelName})
    if($modelContract.Count -ne 1){throw 'This model is not qualified by this preparation tool; see the GPU guide'}
    $platform=[string]$modelContract[0].long_platform
    $platformLabel=switch -CaseSensitive ($platform){'ont_cdna' {'Oxford Nanopore cDNA'};'ont_direct_rna' {'Oxford Nanopore direct RNA'};default {throw 'Qualified model has no supported long-read platform'}}
    $modelFiles=@(Get-BraPod5Inventory $model -Recurse)
    if(($modelFiles|ConvertTo-Json -Depth 6 -Compress) -cne ($modelContract[0].files|Sort-Object path|ConvertTo-Json -Depth 6 -Compress)){throw 'Dorado model files differ from the qualified model'}
    $pod5=Assert-BraPod5PlainPath $Pod5Directory
    $inputFiles=@(Get-BraPod5Inventory $pod5 -Pod5Only -Recurse:$Recursive)
    if(-not $inputFiles.Count){throw 'No POD5 files were found in the selected folder; use -Recursive only for nested inputs'}
    foreach($inputRoot in @($pod5,$model,$toolRoot)){
        if($output -ieq $inputRoot -or $output.StartsWith($inputRoot.TrimEnd('\')+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Outputs must stay outside the input, tool and model directories'}
    }
    $stage=Join-Path $parent ('.bra-pod5-'+[Guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($stage)
    try {
        $checkRoot=Join-Path $stage 'Model compatibility check'
        $catalog=Join-Path $checkRoot 'catalog';$catalogModel=Join-Path $catalog $modelName
        [void][IO.Directory]::CreateDirectory($catalogModel)
        [IO.File]::Copy((Join-Path $model 'config.toml'),(Join-Path $catalogModel 'config.toml'),$false)
        $checkOut=Join-Path $checkRoot 'stdout.txt';$checkLog=Join-Path $checkRoot 'Model compatibility log.txt'
        $selection=[regex]::Match($modelName,'_(hac|sup)(@v[0-9.]+)$')
        if(-not $selection.Success){throw 'Qualified model has no pinned automatic selector'}
        $selector=$selection.Groups[1].Value+$selection.Groups[2].Value
        $checkArguments=@('download','--model',$selector,'--models-directory',$catalog,'--data',$pod5)
        if($Recursive){$checkArguments+='--recursive'}
        Invoke-BraPod5BinaryCaller $tool $checkArguments $checkOut $checkLog $stage -ModelCheck
        $checkText=[IO.File]::ReadAllText($checkLog)
        if($checkText -match '(?m)^(?:\[[^\]\r\n]+\]\s+)?\[(error|warning|warn|critical)\](?:\s|$)'){throw ('POD5 metadata could not be fully validated; inspect '+$checkLog)}
        $catalogEntries=@([IO.Directory]::GetFileSystemEntries($catalog))
        $modelEntries=@([IO.Directory]::GetFileSystemEntries($catalogModel))
        if($catalogEntries.Count -ne 1 -or $catalogEntries[0] -cne $catalogModel -or $modelEntries.Count -ne 1 -or
           [IO.Path]::GetFileName($modelEntries[0]) -cne 'config.toml' -or
           (Get-FileHash -LiteralPath $modelEntries[0] -Algorithm SHA256).Hash -cne
           (Get-FileHash -LiteralPath (Join-Path $model 'config.toml') -Algorithm SHA256).Hash){
            throw 'Metadata resolution selected an unqualified model or changed the offline catalog'
        }
        $bam=Join-Path $stage 'basecalls.bam';$log=Join-Path $stage 'Dorado log.txt'
        $arguments=@('basecaller',$model,'--device','cuda:0','--verbose')
        if($Recursive){$arguments+='--recursive'};$arguments+=$pod5
        Invoke-BraPod5BinaryCaller $tool $arguments $bam $log $stage
        $incoming=[IO.File]::OpenRead($bam);$gzip=$null
        try {
            $gzip=New-Object IO.Compression.GZipStream($incoming,[IO.Compression.CompressionMode]::Decompress)
            $magic=New-Object byte[] 4;$read=0
            while($read -lt 4){$count=$gzip.Read($magic,$read,4-$read);if(-not $count){break};$read+=$count}
            if($read -ne 4 -or [BitConverter]::ToString($magic) -cne '42-41-4D-01'){throw 'Caller output is not a BAM file; no results published'}
        } finally {if($null -ne $gzip){$gzip.Dispose()};$incoming.Dispose()}
        $afterInputs=@(Get-BraPod5Inventory $pod5 -Pod5Only -Recurse:$Recursive)
        $afterModel=@(Get-BraPod5Inventory $model -Recurse)
        $afterTool=@(Get-BraPod5Inventory $toolRoot -Recurse)
        foreach($pair in @(@($inputFiles,$afterInputs),@($modelFiles,$afterModel),@($vendor,$afterTool))){
            if(($pair[0]|ConvertTo-Json -Depth 6 -Compress) -cne ($pair[1]|ConvertTo-Json -Depth 6 -Compress)){throw 'POD5, model or tool files changed; results retained privately without publication'}
        }
        $record=[ordered]@{schema=1;stage='GPU basecalling only';dorado_version=$contract.version;
            model_metadata_check=@{selector=$selector;all_input_chemistries_checked=$true;downloads_blocked=$true;log='Model compatibility check/Model compatibility log.txt'};
            long_platform=$platform;long_platform_label=$platformLabel;model=$modelName;device='cuda:0';arguments=$arguments;original_pod5_directory=$pod5;inputs=$inputFiles;
            model_files=$modelFiles;vendor_contract_sha256=(Get-FileHash -LiteralPath (Join-Path $PSScriptRoot 'qualified-dorado.json') -Algorithm SHA256).Hash.ToLowerInvariant();
            bam_sha256=(Get-FileHash -LiteralPath $bam -Algorithm SHA256).Hash.ToLowerInvariant();completed_utc=[DateTime]::UtcNow.ToString('o')}
        [IO.File]::WriteAllText((Join-Path $stage 'POD5 preparation.json'),($record|ConvertTo-Json -Depth 12),(New-Object Text.UTF8Encoding($false)))
        [IO.File]::WriteAllText((Join-Path $stage 'NEXT STEP.txt'),('Choose basecalls.bam as Long reads in RNA processing. Clear POD5 folder. Select '+$platformLabel+' and Already basecalled. Keep your other analysis settings. See GPU GUIDE.html beside Prepare-POD5-GPU.ps1.'+[Environment]::NewLine))
        if([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($stage)) -ine $parent -or [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($output)) -ine $parent){throw 'Output publication left its owned parent'}
        [void](Assert-BraPod5PlainPath $output)
        [IO.Directory]::Move($stage,$output)
        Write-Output ('Prepared GPU BAM: '+(Join-Path $output 'basecalls.bam'))
    } catch {throw ('GPU preparation stopped. Existing results are preserved. Private files: '+$stage+'; '+$_.Exception.Message)}
}
if($MyInvocation.InvocationName -ne '.'){
    Invoke-BraPod5GpuPreparation -DoradoExe $DoradoExe -ModelDirectory $ModelDirectory -Pod5Directory $Pod5Directory -OutputDirectory $OutputDirectory -Recursive:$Recursive
}
