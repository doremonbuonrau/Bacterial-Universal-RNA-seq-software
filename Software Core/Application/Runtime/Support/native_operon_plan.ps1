# Typed options from the original GUIs; no user-supplied shell or TSV is executed.
Set-StrictMode -Version Latest
function Assert-BraOperonConfiguration([object]$Config,[string]$Mode) {
    if($Mode -cnotin @('opdetect','rseqtu') -or $Config -isnot [pscustomobject]){throw 'Invalid operon route/configuration'}
    $required=if($Mode -ceq 'opdetect'){@('PROJECT_ID','REFERENCE_FA','ANNOTATION_GFF','SAMPLES','THREADS','ANNOTATION_FEATURE','HISAT2_EXTRA','PREDICTION_THRESHOLD','MIN_REPLICATE_SUPPORT','REPLICON_TOPOLOGY','COPY_BAM_BAI_TO_IGV','OUTPUT')}else{@('BAM','GFF','FASTA','OUTPUT','CHROMOSOME','MIN_MAPQ','MIN_BASE_QUALITY','COPY_BAM_BAI_TO_IGV')}
    $allowed=$required;if($Mode -ceq 'rseqtu'){$allowed+='MAX_PILEUP_DEPTH'}
    foreach($entry in $Config.PSObject.Properties){if($entry.Name -cnotin $allowed){throw ('Unknown '+$Mode+' option: '+$entry.Name)};if($entry.Value -is [string] -and $entry.Value -match '[\x00-\x1f]'){throw ('Control characters in '+$entry.Name)}}
    foreach($key in $required){if(-not $Config.PSObject.Properties[$key]){throw ('Missing '+$Mode+' option: '+$key)}}
    if($Config.COPY_BAM_BAI_TO_IGV -isnot [bool]){throw 'COPY_BAM_BAI_TO_IGV must be Boolean'}
    $paths=if($Mode -ceq 'opdetect'){@('REFERENCE_FA','ANNOTATION_GFF','OUTPUT')}else{@('BAM','GFF','FASTA','OUTPUT')}
    foreach($key in $paths){if($Config.$key -isnot [string] -or $Config.$key -cnotmatch '^[A-Za-z]:\\'){throw ('Choose an absolute local file/folder for '+$key)}}
    if($Mode -ceq 'rseqtu'){
        if($Config.CHROMOSOME -isnot [string]){throw 'CHROMOSOME must be text'}
        if($Config.PSObject.Properties['MAX_PILEUP_DEPTH'] -and ($Config.MAX_PILEUP_DEPTH -isnot [int] -or $Config.MAX_PILEUP_DEPTH -lt 0 -or $Config.MAX_PILEUP_DEPTH -eq [int]::MaxValue)){throw 'MAX_PILEUP_DEPTH must be 0 (complete) or a positive integer below Int32.MaxValue'}
        foreach($key in @('MIN_MAPQ','MIN_BASE_QUALITY')){if($Config.$key -isnot [int] -or $Config.$key -lt 0 -or $Config.$key -gt 255){throw ($key+' must be an integer from 0 to 255')}}
        return
    }
    if($Config.PROJECT_ID -isnot [string] -or $Config.PROJECT_ID -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$'){throw 'Use the original GUI safe project identifier'}
    if($Config.THREADS -isnot [int] -or $Config.THREADS -lt 1){throw 'THREADS must be a positive integer'}
    if($Config.ANNOTATION_FEATURE -cnotin @('CDS','gene') -or $Config.REPLICON_TOPOLOGY -cnotin @('auto','circular','linear')){throw 'Invalid annotation feature/topology'}
    if($Config.HISAT2_EXTRA -isnot [string]){throw 'HISAT2_EXTRA must be text'}
    foreach($key in @('PREDICTION_THRESHOLD','MIN_REPLICATE_SUPPORT')){
        $number=0.0;$value=[Convert]::ToString($Config.$key,[Globalization.CultureInfo]::InvariantCulture)
        if($Config.$key -is [bool] -or -not [double]::TryParse($value,[Globalization.NumberStyles]::Float,[Globalization.CultureInfo]::InvariantCulture,[ref]$number) -or [double]::IsNaN($number) -or [double]::IsInfinity($number) -or $number -lt 0 -or $number -gt 1){throw ($key+' must be finite from 0 to 1')}
    }
    if($Config.SAMPLES -isnot [array] -or $Config.SAMPLES.Count -lt 1 -or $Config.SAMPLES.Count -gt 6){throw 'Provide 1 to 6 biological replicates'}
    $names=New-Object 'Collections.Generic.HashSet[string]' ([StringComparer]::Ordinal)
    foreach($row in $Config.SAMPLES){
        if($row -isnot [pscustomobject] -or @($row.PSObject.Properties).Count -ne 3 -or -not $row.PSObject.Properties['replicate'] -or -not $row.PSObject.Properties['r1'] -or -not $row.PSObject.Properties['r2']){throw 'Invalid replicate row'}
        if($row.replicate -isnot [string] -or $row.replicate -cnotmatch '^[A-Za-z0-9][A-Za-z0-9_.-]*$' -or -not $names.Add($row.replicate)){throw 'Invalid/duplicate safe replicate name'}
        foreach($key in @('r1','r2')){if($row.$key -isnot [string] -or $row.$key -match '[\x00-\x1f]' -or ($key -ceq 'r1' -or $row.$key -cnotin @('NA','.','')) -and $row.$key -cnotmatch '^[A-Za-z]:\\'){throw 'Invalid local FASTQ path'}}
    }
}
