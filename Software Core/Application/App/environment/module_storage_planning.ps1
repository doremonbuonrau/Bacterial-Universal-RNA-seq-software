# Advisory file-metadata planning only; no configuration, analysis or output writes.
function Get-BraModuleStorageEstimate {
    param([ValidateSet('de','functional','pathway-map','pathway','string','opdetect','rseqtu','transcript-discovery','tu-architecture')][string]$Profile,[string[]]$Paths,[string]$Output,[bool]$BundledRuntime,[Collections.IDictionary]$Options=@{})
    $bytes=0.0;$workBytes=0.0;$reference=0.0;$count=0;$missing=0;$visited=0;$limited=$false
    $queue=[Collections.Generic.Queue[string]]::new()
    $seen=[Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach($value in $Paths){if($value -and $value.Trim() -notin @('NA','.')){$queue.Enqueue($value.Trim())}}
    while($queue.Count){
        if($visited -ge 20000){$limited=$true;break}
        $value=$queue.Dequeue();$visited++
        try {
            $path=[IO.Path]::GetFullPath($value)
            if(-not $seen.Add($path)){continue}
            $attributes=[IO.File]::GetAttributes($path)
            if($attributes -band [IO.FileAttributes]::ReparsePoint){$limited=$true;continue}
            if($attributes -band [IO.FileAttributes]::Directory){
                foreach($child in [IO.Directory]::EnumerateFileSystemEntries($path)){
                    if($visited+$queue.Count -ge 20000){$limited=$true;break}
                    $queue.Enqueue($child)
                }
                continue
            }
            $extension=[IO.Path]::GetExtension($path).ToLowerInvariant()
            if($extension -notin @('.txt','.tsv','.csv','.xlsx','.xls','.gmt','.gff','.gff3','.gtf','.fa','.fna','.fasta','.faa','.fastq','.fq','.gz','.bz2','.xz','.zst','.bam','.bai','.bw','.bigwig','.bedgraph','.bed','.vcf','.json','.cm','.clanin')){continue}
            if($Profile -eq 'tu-architecture' -and $extension -in @('.bam','.bai')){continue}
            $file=New-Object IO.FileInfo($path);$size=[double]$file.Length
            $bytes+=$size;$count++
            $weight=if($extension -in @('.bw','.bigwig')){20}elseif($extension -in @('.gz','.bz2','.xz','.zst')){5}else{1}
            $workBytes+=$weight*$size
            if($extension -in @('.fa','.fna','.fasta','.gff','.gff3','.gtf')){$reference+=$size}
        } catch {$missing++}
    }
    $contrasts=1;$genes=5000;$badOption=$false
    if($Options.Contains('Contrasts')){if(-not [int]::TryParse([string]$Options.Contrasts,[ref]$contrasts) -or $contrasts -lt 1 -or $contrasts -gt 1000){$badOption=$true}}
    if($Profile -eq 'functional' -and $Options.Contains('MaxGenes')){if(-not [int]::TryParse([string]$Options.MaxGenes,[ref]$genes) -or $genes -lt 100 -or $genes -gt 50000){$badOption=$true}}
    $low=64MB+0.25*$bytes;$high=512MB+6*$bytes
    switch($Profile){
        'de' {
            $low=(64MB+0.5*$bytes)*$contrasts;$high=(512MB+8*$bytes)*$contrasts
            if($Options.Contains('PathwayMaps')){$maps=if([string]$Options.PathwayMaps -match '^Global'){2GB}else{256MB};$high+=$maps*$contrasts}
        }
        'functional' {
            $edgeBytes=[double]$genes*$genes*16
            if($Options.Contains('NetworkMethod') -and [string]$Options.NetworkMethod -match 'GENIE3'){$edgeBytes*=2}
            $low=128MB+$bytes;$high=1GB+12*$bytes+$edgeBytes
        }
        'pathway-map' {$low=64MB+0.5*$bytes;$high=2GB+8*$bytes}
        'string' {$low=64MB+0.5*$bytes;$high=1GB+12*$bytes}
        'opdetect' {
            $copyBam=$Options.Contains('CopyBam') -and [bool]$Options.CopyBam
            $low=256MB+0.02*$workBytes;$high=1GB+0.2*$workBytes
            if($copyBam){$low+=0.1*$workBytes;$high+=0.6*$workBytes}
        }
        'rseqtu' {$low=64MB+0.01*$bytes;$high=1GB+0.2*$bytes}
        'transcript-discovery' {$low=64MB+0.02*$bytes;$high=1GB+0.3*$bytes}
        'tu-architecture' {$low=64MB+0.1*$bytes;$high=512MB+2*$bytes}
    }
    $high+=16*$reference
    $peak=if($BundledRuntime){4GB+3*$workBytes+4*$high+32*$reference}else{4GB+2*$workBytes+2*$high+32*$reference}
    $available=$null;$driveName=''
    try{
        $root=[IO.Path]::GetPathRoot([IO.Path]::GetFullPath($Output))
        $drive=New-Object IO.DriveInfo($root)
        if($drive.IsReady){$driveName=$drive.Name;$available=[double]$drive.AvailableFreeSpace}
    }catch{}
    $databaseNotice=$Options.Contains('Online') -and [bool]$Options.Online
    return [pscustomobject]@{Profile=$Profile;Complete=($missing -eq 0 -and -not $limited -and -not $badOption -and $count -gt 0 -and $bytes -gt 0);InputFiles=$count;InputBytes=$bytes;ResultLowBytes=$low;ResultHighBytes=$high;RecommendedFreeBytes=[Math]::Ceiling($peak/1GB)*1GB;DriveName=$driveName;AvailableBytes=$available;MissingFiles=$missing;Limited=$limited;BadOption=$badOption;DatabaseNotice=$databaseNotice;BundledRuntime=$BundledRuntime;Contrasts=$contrasts;MaxGenes=$genes}
}

function Format-BraModuleStorageEstimate([object]$Estimate){
    $lines=[Collections.Generic.List[string]]::new()
    $captions=@{de='Differential expression';functional='Functional and co-expression';'pathway-map'='KEGG pathway expression maps';pathway='Pathway enrichment';string='STRING protein interactions';opdetect='OpDetect';rseqtu='rSeqTU';'transcript-discovery'='Transcript Discovery';'tu-architecture'='Transcription-unit architecture'}
    $lines.Add('DISK SPACE ESTIMATE - '+$captions[$Estimate.Profile])
    if($Estimate.Complete){
        $lines.Add(('Selected input files: {0}; {1:N1} GiB' -f $Estimate.InputFiles,($Estimate.InputBytes/1GB)))
        $lines.Add(('Final results: approximately {0:N1} to {1:N1} GiB' -f ($Estimate.ResultLowBytes/1GB),($Estimate.ResultHighBytes/1GB)))
        $lines.Add(('Recommended free space before starting: {0:N0} GiB, including temporary files and export copies.' -f ($Estimate.RecommendedFreeBytes/1GB)))
        if($Estimate.Profile -eq 'de'){$lines.Add("Contrasts included in planning: $($Estimate.Contrasts)")}
        if($Estimate.Profile -eq 'functional'){$lines.Add("Network gene limit included in planning: $($Estimate.MaxGenes)")}
    }else{
        $lines.Add('Estimate incomplete. Choose readable inputs before relying on storage figures.')
        if($Estimate.MissingFiles){$lines.Add("Missing/unreadable paths: $($Estimate.MissingFiles)")}
        if($Estimate.Limited){$lines.Add('Folder scan reached its limit or encountered a linked path. Select more specific local input files/folders.')}
        if($Estimate.BadOption){$lines.Add('Choose a valid contrast count or network gene limit.')}
    }
    if($null -ne $Estimate.AvailableBytes){
        $lines.Add(('Results drive {0}: {1:N1} GiB currently free.' -f $Estimate.DriveName,($Estimate.AvailableBytes/1GB)))
        if($Estimate.Complete -and $Estimate.AvailableBytes -lt $Estimate.RecommendedFreeBytes){$lines.Add('LOW SPACE FOR PLANNING: free more space or choose another results drive.')}
    }else{$lines.Add('Free space on the results drive is unavailable.')}
    if($Estimate.DatabaseNotice){$lines.Add('New database downloads and local annotation-tool databases need additional space in the shared Database Library; their sizes are not estimated here.')}
    if(-not $Estimate.BundledRuntime){$lines.Add('The WSL system disk needs separate free space.')}
    $lines.Add('Planning heuristic, not an upper bound. Data size, compression, methods, gene sets, networks and custom options can change actual storage.')
    return $lines -join "`r`n"
}

function New-BraModuleStorageClick([scriptblock]$ReadSelection) {
    $calculate=${function:Get-BraModuleStorageEstimate}
    $format=${function:Format-BraModuleStorageEstimate}
    return {
        $selection=& $ReadSelection
        $estimate=& $calculate @selection
        [void][Windows.Forms.MessageBox]::Show((& $format $estimate),'Disk space estimate',[Windows.Forms.MessageBoxButtons]::OK,[Windows.Forms.MessageBoxIcon]::Information)
    }.GetNewClosure()
}
