# Host paths are staged explicitly; scientific options and values remain unchanged.
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'native_reference_context.ps1')
$logPathFile=Join-Path $PSScriptRoot '../../App/environment/processing_logs.ps1'
if((Get-FileHash -LiteralPath $logPathFile -Algorithm SHA256).Hash.ToLowerInvariant() -cne '2b22373d7ec591545d4741f0f91010792a92de3ee5b1b0db8a9462d8616a8b35'){throw 'Processing log helper identity changed'}
. $logPathFile

function Test-BraNativeOwner([int]$OwnerPid,[long]$StartedTicks) {
    if ($OwnerPid -le 0 -or $StartedTicks -le 0) { return $false }
    $process=$null
    try { $process=[Diagnostics.Process]::GetProcessById($OwnerPid);return (-not $process.HasExited -and $process.StartTime.ToUniversalTime().Ticks -eq $StartedTicks) }
    catch { return $false }
    finally { if ($null -ne $process) { $process.Dispose() } }
}
function Test-BraEnabled([object]$Value) { return ([string]$Value).Trim() -match '^(?i:1|true|yes|y|on)$' }

function Assert-BraNewOutput([string]$Path,[string]$ProductRoot,[string]$StateRoot,[switch]$ManagedManualInput) {
    if($ManagedManualInput){return (Assert-BraManagedManualOutput $Path $StateRoot)}
    $full=[IO.Path]::GetFullPath($Path).TrimEnd('\')
    if ($full -ieq [IO.Path]::GetPathRoot($full).TrimEnd('\')) { throw 'A drive root cannot be a results directory' }
    foreach ($protected in @((Get-BraNativeInstallationRoot $ProductRoot),$StateRoot)) {
        $root=[IO.Path]::GetFullPath($protected).TrimEnd('\')
        if ($full -ieq $root -or $full.StartsWith($root+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Choose new results outside the application and runtime state' }
    }
    Assert-BraNoReparsePath $full
    if ([IO.Directory]::Exists((ConvertTo-BraIoPath $full)) -or [IO.File]::Exists((ConvertTo-BraIoPath $full))) { throw 'Existing results are preserved; choose a new directory' }
    if (-not [IO.Directory]::Exists((ConvertTo-BraIoPath ([IO.Path]::GetDirectoryName($full))))) { throw 'The selected results parent must already exist' }
    return $full
}

function Split-BraPosixArguments([string]$Value) {
    if($Value.Contains([char]0)){throw 'Tool arguments contain a NUL character'}
    $items=New-Object 'Collections.Generic.List[string]';$token=New-Object Text.StringBuilder
    $quoteCode=0;$active=$false
    for($index=0;$index -lt $Value.Length;$index++){
        $character=$Value[$index];$code=[int]$character
        if($quoteCode -eq 39){
            if($code -eq 39){$quoteCode=0}else{[void]$token.Append($character)}
        }elseif($code -eq 92){
            if($index+1 -ge $Value.Length){throw 'No escaped character in tool arguments'}
            $next=[int]$Value[$index+1]
            if($quoteCode -eq 0 -or $next -in @(34,92)){$index++;[void]$token.Append($Value[$index])}
            else{[void]$token.Append($character)}
            $active=$true
        }elseif($quoteCode -eq 34){
            if($code -eq 34){$quoteCode=0}else{[void]$token.Append($character)}
        }elseif($code -in @(34,39)){$quoteCode=$code;$active=$true
        }elseif($code -in @(32,9,13,10)){
            if($active){$items.Add($token.ToString());[void]$token.Clear();$active=$false}
        }else{[void]$token.Append($character);$active=$true}
    }
    if($quoteCode){throw 'No closing quotation in tool arguments'}
    if($active){$items.Add($token.ToString())}
    return $items.ToArray()
}


function New-BraNativeAnalysisPlan([object]$Configuration,[string]$Mode,[string]$JobId,[string]$ProductRoot,[string]$StateRoot,[scriptblock]$AssertContinue=$null,[switch]$UseResultsWorkspace) {
    if ($JobId -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid managed job identity' }
    $clone=($Configuration | ConvertTo-Json -Depth 50 -Compress) | ConvertFrom-Json
    if($clone.PSObject.Properties['staged_annotation_reference']){throw 'Annotation reference staging is set by the runtime'}
    $remote='/home/bra/work/runs/'+$JobId
    $inputs=New-Object 'Collections.Generic.List[object]'
    $networkProfile='isolated'
    $bind={param([string]$Path,[string]$SiblingDirectory='')
        $full=[IO.Path]::GetFullPath($Path);Assert-BraNoReparsePath $full
        if (-not [IO.File]::Exists((ConvertTo-BraIoPath $full))) { throw ('Selected input is missing: '+$full) }
        $directory=if($SiblingDirectory){$SiblingDirectory}else{$remote+'/inputs/'+$inputs.Count.ToString('D5')}
        $target=$directory+'/'+[IO.Path]::GetFileName($full)
        $inputs.Add([pscustomobject]@{Host=$full;Directory=$directory;Guest=$target;Bytes=(New-Object IO.FileInfo((ConvertTo-BraIoPath $full))).Length;Sha256=(Get-BraFileSha256 $full $AssertContinue)})
        return $target
    }
    $readPaths=[Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    $readHashes=@{}
    $bindRead={
        param([string]$Path)
        if(-not $readPaths.Add([IO.Path]::GetFullPath($Path))){throw "Sequencing input already assigned: $Path"}
        $target=& $bind $Path
        $input=$inputs[$inputs.Count-1]
        if($readHashes.ContainsKey($input.Sha256)){
            throw "Identical sequencing input already assigned: $($input.Host) and $($readHashes[$input.Sha256])"
        }
        $readHashes[$input.Sha256]=$input.Host
        return $target
    }
    if ($Mode -ceq 'manual-input') {
        foreach ($key in @('helper_action','helper_profile','input_file','output_dir')) {
            if (-not $clone.PSObject.Properties[$key] -or -not $clone.$key) { throw ('Missing manual input option: '+$key) }
        }
        if ($clone.helper_action -cnotin @('editor-use','editor-import','editor-export') -or
            $clone.helper_profile -cnotin @('de','combined','network','pathway','ppi')) { throw 'Unsupported manual workbook action/profile' }
        $clone.input_file=& $bind ([string]$clone.input_file)
        $output=Assert-BraNewOutput ([string]$clone.output_dir) $ProductRoot $StateRoot -ManagedManualInput
        $clone.output_dir=$remote+'/output'
    } elseif ($Mode -cin @('kegg-species','string-species')) {
        $queryKey=if($Mode -ceq 'kegg-species'){'organism'}else{'taxid'}
        if(@($clone.PSObject.Properties).Count -ne 1 -or -not $clone.PSObject.Properties[$queryKey] -or [string]::IsNullOrWhiteSpace([string]$clone.$queryKey)){throw 'An explicit organism query is required'}
        if($Mode -ceq 'string-species' -and [string]$clone.taxid -cnotmatch '^[0-9]+$'){throw 'The STRING organism must be a numeric taxonomy ID'}
        $networkProfile='online';$output=$null
    } elseif ($Mode -ceq 'string') {
        foreach($entry in $clone.PSObject.Properties){if($entry.Name -cnotin @('gene_list','identifier_aliases','gene_column','expression_edges','taxid','network_type','required_score','add_nodes','output_dir')){throw ('Unsupported STRING option: '+$entry.Name)}}
        if(-not $clone.PSObject.Properties['taxid'] -or [string]$clone.taxid -cnotmatch '^[0-9]+$'){throw 'The STRING organism must be a numeric taxonomy ID'}
        if($clone.PSObject.Properties['network_type'] -and $clone.network_type -cnotin @('physical','functional')){throw 'Invalid STRING network type'}
        foreach($key in @('required_score','add_nodes')){
            if($clone.PSObject.Properties[$key]){
                $number=0
                if(-not [int]::TryParse([string]$clone.$key,[ref]$number) -or $number -lt 0 -or ($key -ceq 'required_score' -and $number -gt 1000)){throw ('Invalid STRING numeric option: '+$key)}
            }
        }
        if(-not $clone.PSObject.Properties['gene_list'] -or -not $clone.gene_list){throw 'Choose a STRING gene/protein list'}
        $clone.gene_list=& $bind ([string]$clone.gene_list)
        foreach($key in @('identifier_aliases','expression_edges')){if($clone.PSObject.Properties[$key] -and $clone.$key){$clone.$key=& $bind ([string]$clone.$key)}}
        $output=Assert-BraNewOutput ([string]$clone.output_dir) $ProductRoot $StateRoot
        $clone.output_dir=$remote+'/output';$networkProfile='online'
    } elseif ($Mode -cin @('pathway-offline','pathway')) {
        foreach ($entry in $clone.PSObject.Properties) {
            if ($entry.Name -cnotin @('gene_list','universe','term2gene','biocyc_mapping','metacyc_mapping','gene_column','universe_column','output_dir','kegg_organism','kegg_confirmed')) { throw ('Unsupported offline pathway option: '+$entry.Name) }
        }
        $keggQuery=$clone.PSObject.Properties['kegg_organism'] -and -not [string]::IsNullOrWhiteSpace([string]$clone.kegg_organism)
        $keggConfirmed=$clone.PSObject.Properties['kegg_confirmed'] -and (Test-BraEnabled $clone.kegg_confirmed)
        if($Mode -ceq 'pathway-offline' -and ($keggQuery -or $keggConfirmed)){throw 'The explicit offline pathway route does not admit online requests'}
        if($keggQuery){if(-not $keggConfirmed){throw 'KEGG online mapping requires explicit usage confirmation'};$networkProfile='online'}
        foreach ($key in @('gene_list','universe')) {
            if (-not $clone.PSObject.Properties[$key] -or -not $clone.$key) { throw ('Missing offline pathway input: '+$key) }
            $clone.$key=& $bind ([string]$clone.$key)
        }
        $mappingCount=0
        foreach ($key in @('term2gene','biocyc_mapping','metacyc_mapping')) {
            if ($clone.PSObject.Properties[$key] -and $clone.$key) { $clone.$key=& $bind ([string]$clone.$key);$mappingCount++ }
        }
        if (-not $mappingCount -and -not $keggQuery) { throw 'Select online KEGG or at least one existing pathway mapping file' }
        $output=Assert-BraNewOutput ([string]$clone.output_dir) $ProductRoot $StateRoot
        $clone.output_dir=$remote+'/output'
    } elseif ($Mode -cin @('opdetect','rseqtu')) {
        Assert-BraOperonConfiguration $clone $Mode
        $output=Assert-BraNewOutput ([string]$clone.OUTPUT) $ProductRoot $StateRoot
        $ancestor=[IO.Path]::GetDirectoryName($output)
        while($ancestor){if([IO.File]::Exists((Join-Path $ancestor 'Bacterial RNA Analysis.exe')) -and ([IO.Directory]::Exists((Join-Path $ancestor 'Application')) -or [IO.Directory]::Exists((Join-Path $ancestor 'Software Core\Application')))){throw 'Results must stay outside every software edition'};$ancestor=[IO.Path]::GetDirectoryName($ancestor)}
        if($Mode -ceq 'opdetect'){
            foreach($key in @('REFERENCE_FA','ANNOTATION_GFF')){$clone.$key=& $bind ([string]$clone.$key)}
            foreach($sample in $clone.SAMPLES){$sample.r1=& $bindRead ([string]$sample.r1);if($sample.r2 -cnotin @('NA','.','')){$sample.r2=& $bindRead ([string]$sample.r2)}}
        }else{
            $bam=[string]$clone.BAM;$clone.BAM=& $bind $bam;$bamDirectory=$inputs[$inputs.Count-1].Directory
            foreach($index in @(($bam+'.bai'),[IO.Path]::ChangeExtension($bam,'.bai'))){if([IO.File]::Exists((ConvertTo-BraIoPath $index))){[void](& $bind $index $bamDirectory);break}}
            foreach($key in @('GFF','FASTA')){$clone.$key=& $bind ([string]$clone.$key)}
        }
        $clone.OUTPUT=$remote+'/output'
    } elseif ($Mode -ceq 'core') {
        foreach ($key in @('fasta','annotation')) { $clone.reference.$key=& $bind ([string]$clone.reference.$key) }
        foreach ($sample in $clone.samples) {
            if ($sample.PSObject.Properties['include'] -and $sample.include -is [bool] -and -not $sample.include) { continue }
            # shortcut: verify POD5 directory staging before activating this optional bundled route.
            if ($sample.PSObject.Properties['pod5_dir'] -and $sample.pod5_dir) { throw 'Bundled POD5 directory staging is not yet verified; select legacy WSL' }
            foreach ($key in @('short_r1','short_r2','long_reads')) {
                if ($sample.PSObject.Properties[$key] -and $sample.$key) { $sample.$key=& $bindRead ([string]$sample.$key) }
            }
        }
        if($clone.PSObject.Properties['options'] -and $clone.options.PSObject.Properties['tool_arguments'] -and
           $clone.options.tool_arguments.PSObject.Properties['chopper'] -and $clone.options.tool_arguments.chopper){
            $arguments=@(Split-BraPosixArguments ([string]$clone.options.tool_arguments.chopper));$contaminants=0
            for($index=0;$index -lt $arguments.Count;$index++){
                $argument=$arguments[$index];$path=$null;$valueIndex=$index;$prefix=''
                if($argument -ceq '--contam' -or $argument -ceq '-c'){
                    if($index+1 -ge $arguments.Count){throw 'Chopper contaminant FASTA argument is missing'}
                    $index++;$valueIndex=$index;$path=$arguments[$index]
                }elseif($argument.StartsWith('--contam=',[StringComparison]::Ordinal)){
                    $path=$argument.Substring(9);$prefix='--contam='
                }elseif($argument.StartsWith('-c',[StringComparison]::Ordinal) -and -not $argument.StartsWith('--',[StringComparison]::Ordinal) -and $argument.Length -gt 2){
                    $path=$argument.Substring(2);$prefix='-c'
                }
                if($null -ne $path){
                    $contaminants++;if($contaminants -gt 1){throw 'Choose one contaminant FASTA argument'}
                    $mounted=[regex]::Match($path,'^/mnt/([a-zA-Z])/(.*)$')
                    if($mounted.Success){$path=$mounted.Groups[1].Value+':\'+$mounted.Groups[2].Value.Replace('/','\')}
                    if($path -cnotmatch '^[A-Za-z]:[\\/]' -and -not $path.StartsWith('\\')){throw 'Use an absolute Windows or /mnt/drive contaminant FASTA path'}
                    $arguments[$valueIndex]=$prefix+(& $bind $path)
                }
            }
            if($contaminants){
                $apostrophe=[string][char]39;$escaped=$apostrophe+[char]34+$apostrophe+[char]34+$apostrophe
                $clone.options.tool_arguments.chopper=(@($arguments|ForEach-Object {$apostrophe+$_.Replace($apostrophe,$escaped)+$apostrophe}) -join ' ')
            }
        }
        $output=Assert-BraNewOutput ([string]$clone.project.output_dir) $ProductRoot $StateRoot
        $clone.project.output_dir=$remote+'/output'
    } else {
        # Outbound NAT is admitted only for the original caller's explicitly requested services.
        foreach ($flag in @('online_annotation_enabled','integrated_kegg_enabled','integrated_string_enabled')) {
            if ($clone.PSObject.Properties[$flag] -and (Test-BraEnabled $clone.$flag)) { $networkProfile='online' }
        }
        if ($clone.PSObject.Properties['kegg_map_enabled'] -and (Test-BraEnabled $clone.kegg_map_enabled) -and
            (-not $clone.PSObject.Properties['kegg_map_offline'] -or -not (Test-BraEnabled $clone.kegg_map_offline))) { $networkProfile='online' }
        foreach ($key in @('count_file','metadata_file','annotation_file','result_file','expression_file','normalized_file',
            'mapping_file','universe_file','regulator_file','annotation_mapping_file','annotation_sequence_file','annotation_table_file',
            'kegg_map_gene_mapping','integrated_pathway_term2gene','integrated_pathway_metacyc_mapping','integrated_pathway_biocyc_mapping',
            'integrated_string_identifier_aliases','enrichment_result_file','edge_file','node_file')) {
            if ($clone.PSObject.Properties[$key] -and $clone.$key) { $clone.$key=& $bind ([string]$clone.$key) }
        }
        # Annotation inputs reuse the existing file bridge; scientific code stays unchanged.
        if ($clone.PSObject.Properties['additional_annotation'] -and $clone.additional_annotation) {
            if ($clone.additional_annotation -isnot [pscustomobject]) { throw 'Additional annotation must be a configuration object' }
            foreach ($entry in $clone.additional_annotation.PSObject.Properties) {
                $options=$entry.Value
                if (-not $options) { continue }
                if ($entry.Name -cin @('enrichment_go_enabled','enrichment_ko_enabled')) {
                    continue
                }
                if($entry.Name -ceq 'enrichment_seed'){
                    if([string]$options -cnotmatch '^\d{1,10}$' -or [long]$options -gt 2147483647){throw 'Optional enrichment_seed must be an integer from 0 to 2147483647'}
                    continue
                }
                if($entry.Name -ceq 'ko_pathway_mapping_version'){continue}
                if($entry.Name -cin @('enrichment_original_universe_file','enrichment_original_mapping_file','unified_annotation_file','ko_pathway_mapping_file')){
                    if($options){$clone.additional_annotation.($entry.Name)=& $bind ([string]$options)}
                    continue
                }
                if ($options -is [pscustomobject] -and $options.PSObject.Properties['enabled'] -and -not (Test-BraEnabled $options.enabled)) { continue }
                if ($entry.Name -cnotin @('eggnog','card','vfdb','phi','nr') -or $options -isnot [pscustomobject] -or
                    -not $options.PSObject.Properties['enabled']) { throw 'Unverified additional annotation configuration; select legacy WSL' }
                if (-not $options.PSObject.Properties['mode'] -or $options.mode -cnotin @('import','local')) { throw 'Annotation mode must be import or local' }
                if($options.mode -ceq 'local' -and $entry.Name -cin @('eggnog','card')){
                    $required=if($entry.Name -ceq 'eggnog'){'eggNOG-mapper 2.1.13 with eggNOG 5.0.2'}else{'CARD RGI 6.0.7'}
                    throw ('The frozen bundled runtime does not include '+$required+'. Local execution remains blocked until that optional runtime is installed and qualified; no import or WSL fallback was selected.')
                }
                if($options.mode -ceq 'local' -and $options.PSObject.Properties['data_dir'] -and $options.data_dir){throw 'A database directory is not supported for this annotation source; select its explicit input file'}
                if($options.mode -ceq 'local' -and $options.PSObject.Properties['tool_path'] -and $options.tool_path -and
                    ($options.mode -cne 'local' -or $options.tool_path -cne '/home/bra/bra-build/envs/prok-rnaseq-downstream/bin/diamond')){throw 'Only the verified frozen DIAMOND executable is admitted; arbitrary tool paths require optional runtime qualification'}
                $evidence=if ($entry.Name -ceq 'eggnog') { 'result_file' } else { 'input_file' }
                $requiredInputs=@('gene_universe_file',$evidence)
                if($options.mode -ceq 'local'){$requiredInputs+=@('protein_file')}
                foreach ($key in $requiredInputs) {
                    if (-not $options.PSObject.Properties[$key] -or -not $options.$key) { throw ('Missing annotation input: '+$key) }
                }
                foreach ($key in @('gene_universe_file','identifier_bridge_file','protein_file','result_file','input_file')) {
                    if ($options.PSObject.Properties[$key] -and $options.$key) { $options.$key=& $bind ([string]$options.$key) }
                }
            }
        }
        $output=Assert-BraNewOutput ([string]$clone.output_dir) $ProductRoot $StateRoot
        $clone.output_dir=$remote+'/output'
        if ($clone.PSObject.Properties['output_file'] -and $clone.output_file) {
            $file=[IO.Path]::GetFullPath([string]$clone.output_file)
            if ([IO.Path]::GetDirectoryName($file) -ine $output) { throw 'Explicit plot output must be a direct child of new results' }
            $clone.output_file=$clone.output_dir+'/'+[IO.Path]::GetFileName($file)
        }
    }
    if($Mode -ceq 'de') {
        foreach($key in @('gene_annotation_file','gene_metadata_file','coordinate_file')) {
            if($clone.PSObject.Properties[$key] -and $clone.$key){$clone.$key=& $bind ([string]$clone.$key)}
        }
    }
    if($Mode -cin @('combined','enrichment') -and $clone.PSObject.Properties['online_annotation_enabled'] -and
        (Test-BraEnabled $clone.online_annotation_enabled) -and $Configuration.PSObject.Properties['result_file'] -and
        $Configuration.result_file -and (-not $clone.PSObject.Properties['annotation_input_mode'] -or $clone.annotation_input_mode -eq 'gene_ids')) {
        $selected=[IO.Path]::GetFullPath([string]$Configuration.result_file)
        $parent=[IO.Path]::GetDirectoryName($selected)
        $parentName=[IO.Path]::GetFileName($parent)
        $supportFolder=$null
        # Only the known handoff inside the selected DE result is eligible for automatic staging.
        if([IO.Path]::GetFileName($selected) -iin @('differential expression.tsv','all comparisons.tsv')) {
            if($parentName -ieq 'Intermediate files') {
                $handoff=[IO.Path]::Combine([IO.Path]::GetDirectoryName($parent), 'Inputs for other modules\GO Enrichment and Pathways Input')
                $handoffTable=[IO.Path]::Combine($handoff,'differential expression.tsv')
                Assert-BraNoReparsePath $handoffTable
                $selectedInput=$inputs | Where-Object {$_.Host -ieq $selected} | Select-Object -First 1
                if([IO.File]::Exists((ConvertTo-BraIoPath $handoffTable)) -and
                    (Get-BraFileSha256 $handoffTable $AssertContinue) -ceq $selectedInput.Sha256) {
                    $supportFolder=[IO.Path]::Combine($handoff,'Reference support')
                }
            } elseif($parentName -ieq 'GO Enrichment and Pathways Input' -and [IO.Path]::GetFileName([IO.Path]::GetDirectoryName($parent)) -ieq 'Inputs for other modules') {
                $supportFolder=[IO.Path]::Combine($parent, 'Reference support')
            }
        }
        if($supportFolder) {
            Assert-BraNoReparsePath $supportFolder
            $guestReference=$remote+'/inputs/annotation-reference'
            $priorCount=$inputs.Count
            foreach($name in 'gene metadata.tsv','features.saf','annotation normalized.gff3','reference.fasta') {
                $path=[IO.Path]::Combine($supportFolder,$name)
                Assert-BraNoReparsePath $path
                if([IO.File]::Exists((ConvertTo-BraIoPath $path))){[void](& $bind $path $guestReference)}
            }
            if($inputs.Count -gt $priorCount){$clone | Add-Member NoteProperty staged_annotation_reference $guestReference}
        }
    }
    $plan=[pscustomobject]@{JobId=$JobId;Root=$remote;HostOutput=$output;Configuration=$clone;Inputs=@($inputs.ToArray());NetworkProfile=$networkProfile}
    if ($plan.HostOutput -and $UseResultsWorkspace) { Initialize-BraJobWorkspace $plan.HostOutput $JobId }
    if($Mode -ceq 'de') {
        Add-BraDEReferenceContexts $plan $Configuration $StateRoot $AssertContinue
    }
    return $plan
}

function New-BraNativeSourceBundle([string]$ProductRoot,[string]$Destination,[scriptblock]$AssertContinue=$null,[Collections.IDictionary]$FileOverrides=$null) {
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $product=[IO.Path]::GetFullPath($ProductRoot).TrimEnd('\');Assert-BraNoReparsePath $product
    $usedOverrides=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
    if($null -ne $FileOverrides){
        foreach($entry in $FileOverrides.GetEnumerator()){
            if($entry.Key -isnot [string] -or $entry.Key -cnotmatch '^Application/(?:App|Modules)/' -or $entry.Key -match '(^|/)\.\.?(/|$)'){throw 'Invalid source override path'}
            $override=[IO.Path]::GetFullPath([string]$entry.Value);Assert-BraNoReparsePath $override
            if(-not [IO.File]::Exists((ConvertTo-BraIoPath $override))){throw 'Source override is missing'}
        }
    }
    $stream=[IO.File]::Open($Destination,[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
    $zip=New-Object IO.Compression.ZipArchive -ArgumentList @($stream,[IO.Compression.ZipArchiveMode]::Create,$false)
    $records=New-Object 'Collections.Generic.List[object]'
    try {
        foreach ($relative in @('Application\App','Application\Modules')) {
            foreach ($path in [IO.Directory]::EnumerateFiles((Join-Path $product $relative),'*',[IO.SearchOption]::AllDirectories)) {
                $name=$path.Substring($product.Length+1).Replace('\','/')
                if ($name -match '/(?:Tests|Examples|Logs)/') { continue }
                if($AssertContinue){& $AssertContinue}
                Assert-BraNoReparsePath $path;$sourceHash=Get-BraFileSha256 $path $AssertContinue
                $archiveSource=$path
                if($null -ne $FileOverrides -and $FileOverrides.Contains($name)){$archiveSource=[IO.Path]::GetFullPath([string]$FileOverrides[$name]);[void]$usedOverrides.Add($name)}
                $hash=if($archiveSource -ceq $path){$sourceHash}else{Get-BraFileSha256 $archiveSource $AssertContinue}
                [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip,$archiveSource,$name,[IO.Compression.CompressionLevel]::Fastest)
                if ((Get-BraFileSha256 $path $AssertContinue) -cne $sourceHash -or ($archiveSource -cne $path -and (Get-BraFileSha256 $archiveSource $AssertContinue) -cne $hash)) { throw 'Application source changed during packaging' }
                $records.Add([pscustomobject]@{path=$name;sha256=$hash;bytes=(New-Object IO.FileInfo($archiveSource)).Length})
            }
        }
        if($null -ne $FileOverrides -and $usedOverrides.Count -ne $FileOverrides.Count){throw 'Source override does not match an application file'}
    } finally { $zip.Dispose();$stream.Dispose() }
    return [pscustomobject]@{Archive=$Destination;Sha256=(Get-BraFileSha256 $Destination $AssertContinue);Files=@($records.ToArray())}
}

function Publish-BraNativeFailureLogs([string]$JobDirectory,[string]$Destination,[string]$ProductRoot,[string]$StateRoot,[string]$Message,[string]$ProjectName='RNA-seq') {
    $output=Assert-BraNewOutput $Destination $ProductRoot $StateRoot
    $staging=Join-Path ([IO.Path]::GetDirectoryName($output)) ('.bra-logs-'+[Guid]::NewGuid().ToString('N'))
    Assert-BraNoReparsePath $staging
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $staging))
    $logDirectory=Join-Path $staging (Get-BraProcessingLogFolderName $ProjectName)
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $logDirectory))
    $utf8=New-Object Text.UTF8Encoding($false)
    $combined=[IO.File]::Open((ConvertTo-BraIoPath (Join-Path $staging 'Analysis log.log')),[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try {
        $header=$utf8.GetBytes("RNA-seq processing did not complete.`n$Message`n")
        $combined.Write($header,0,$header.Length)
        foreach($name in @('stdout.log','stderr.log')) {
            $source=Join-Path $JobDirectory $name;Assert-BraNoReparsePath $source
            $target=ConvertTo-BraIoPath (Join-Path $logDirectory $name)
            if([IO.File]::Exists((ConvertTo-BraIoPath $source))) {
                [IO.File]::Copy((ConvertTo-BraIoPath $source),$target,$false)
            } else { [IO.File]::WriteAllBytes($target,[byte[]]@()) }
            $heading=$utf8.GetBytes("`n=== $name ===`n");$combined.Write($heading,0,$heading.Length)
            $input=[IO.File]::OpenRead($target)
            try{$input.CopyTo($combined)}finally{$input.Dispose()}
        }
        $combined.Flush($true)
    } finally {$combined.Dispose()}
    # Commit logs without ever overwriting an existing result directory.
    Assert-BraNoReparsePath $output
    [IO.Directory]::Move((ConvertTo-BraIoPath $staging),(ConvertTo-BraIoPath $output))
    return $output
}

function Publish-BraNativeResults([string]$VerifiedDirectory,[string]$Manifest,[string]$Destination,[string]$ProductRoot,[string]$StateRoot,[scriptblock]$Continue,[switch]$ManagedManualInput) {
    $output=Assert-BraNewOutput $Destination $ProductRoot $StateRoot -ManagedManualInput:$ManagedManualInput
    $source=[IO.Path]::GetFullPath($VerifiedDirectory)
    if (-not $source.StartsWith((Join-Path (Get-BraNativeWorkRoot) 'results')+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Only verified managed results can be published' }
    $inventory=[IO.File]::ReadAllText($Manifest) | ConvertFrom-Json
    # The job workspace is beside the output, so publication can commit by rename.
    if ([IO.Path]::GetPathRoot($source) -ieq [IO.Path]::GetPathRoot($output)) {
        [BraNative.FileIO]::VerifyFiles($source,[string[]]$inventory.files.path,[long[]]$inventory.files.bytes,[string[]]$inventory.files.sha256,$Continue,4)
        if ($Continue) { & $Continue }
        Assert-BraNoReparsePath $output
        [IO.Directory]::Move((ConvertTo-BraIoPath $source),(ConvertTo-BraIoPath $output))
        return $output
    }
    $drive=New-Object IO.DriveInfo([IO.Path]::GetPathRoot($output))
    $available=$drive.AvailableFreeSpace
    if ($available -lt [long]$inventory.bytes) {
        throw "Insufficient space to publish on $($drive.Name): need $($inventory.bytes) bytes, have $available bytes. Verified runtime results retained."
    }
    $staging=Join-Path ([IO.Path]::GetDirectoryName($output)) ('.bra-publish-'+[Guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $staging))
    foreach ($row in $inventory.files) {
        if ($Continue) { & $Continue }
        $input=[IO.Path]::GetFullPath((Join-Path $source $row.path))
        $target=[IO.Path]::GetFullPath((Join-Path $staging $row.path))
        if (-not $input.StartsWith($source+'\',[StringComparison]::OrdinalIgnoreCase) -or
            -not $target.StartsWith($staging+'\',[StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe publication path' }
        Assert-BraNoReparsePath $input;Assert-BraNoReparsePath $target
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath ([IO.Path]::GetDirectoryName($target))))
        Copy-BraNativeFile $input $target $Continue
        if ((New-Object IO.FileInfo((ConvertTo-BraIoPath $target))).Length -ne $row.bytes -or (Get-BraFileSha256 $target $Continue) -cne $row.sha256) { throw 'Published copy identity mismatch; verified source and staging retained' }
    }
    # Same-volume no-clobber rename is the commit; interrupted copies remain hidden and recoverable.
    if ($Continue) { & $Continue }
    [IO.Directory]::Move((ConvertTo-BraIoPath $staging),(ConvertTo-BraIoPath $output))
    return $output
}
