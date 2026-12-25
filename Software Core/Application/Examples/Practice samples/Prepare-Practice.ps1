param([string]$WorkingFolder)
$ErrorActionPreference='Stop'
$installation=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..\..')).TrimEnd('\')
if(-not $WorkingFolder){$WorkingFolder=Join-Path ([IO.Path]::GetDirectoryName($installation)) (([IO.Path]::GetFileName($installation))+' practice results')}
$working=[IO.Path]::GetFullPath($WorkingFolder).TrimEnd('\')
if($working-ieq$installation-or$working.StartsWith($installation+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Choose a practice results folder outside the installation. Existing inputs and results are preserved.'}
$created=Join-Path ([IO.Path]::GetFullPath($WorkingFolder)) ('practice-'+[DateTime]::Now.ToString('yyyyMMdd-HHmmss')+'-'+[Guid]::NewGuid().ToString('N').Substring(0,6))
if(Test-Path -LiteralPath $created){throw 'Choose a new practice folder; existing work is preserved'}
[void][IO.Directory]::CreateDirectory($created)
$utf8=New-Object Text.UTF8Encoding($false)
$rna=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'RNA-FASTQ\project.template.json') -Raw -Encoding UTF8|ConvertFrom-Json
$data=Join-Path $PSScriptRoot 'RNA-FASTQ'
$rna.reference.fasta=Join-Path $data 'reference.fasta';$rna.reference.annotation=Join-Path $data 'annotation.gff3'
$rna.project.output_dir=Join-Path $created 'RNA Results'
foreach($sample in $rna.samples){$sample.long_reads=Join-Path $data $sample.long_reads}
[IO.File]::WriteAllText((Join-Path $created 'RNA project.json'),($rna|ConvertTo-Json -Depth 20),$utf8)
$rna.samples|Select-Object sample_id,condition,replicate,include,long_platform,long_reads,short_r1,short_r2,pod5_dir|Export-Csv -LiteralPath (Join-Path $created 'RNA samples.csv') -NoTypeInformation -Encoding UTF8
$de=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'DE\config.template.json') -Raw -Encoding UTF8|ConvertFrom-Json
$de.count_file=Join-Path $PSScriptRoot 'DE\raw counts.tsv';$de.metadata_file=Join-Path $PSScriptRoot 'DE\sample metadata.tsv';$de.output_dir=Join-Path $created 'DE Results'
$de.annotation_file=Join-Path $PSScriptRoot 'DE\annotation.tsv'
[IO.File]::WriteAllText((Join-Path $created 'DE config.json'),($de|ConvertTo-Json -Depth 20),$utf8)
$functional=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'Functional\config.template.json') -Raw -Encoding UTF8|ConvertFrom-Json
$functional.result_file=Join-Path $PSScriptRoot 'Functional\DrugA vs Control.tsv';$functional.mapping_file=Join-Path $PSScriptRoot 'Functional\custom mapping.tsv';$functional.universe_file=Join-Path $PSScriptRoot 'Functional\custom universe.tsv';$functional.output_dir=Join-Path $created 'Functional Results'

$functional.expression_file=Join-Path $PSScriptRoot 'Functional\normalized counts.tsv'
$functional.metadata_file=Join-Path $PSScriptRoot 'Functional\sample metadata.tsv'
[IO.File]::WriteAllText((Join-Path $created 'Functional config.json'),($functional|ConvertTo-Json -Depth 20),$utf8)
$drugB=$functional|ConvertTo-Json -Depth 20|ConvertFrom-Json
$drugB.result_file=Join-Path $PSScriptRoot 'Functional\DrugB vs Control.tsv'
$drugB.output_dir=Join-Path $created 'Functional DrugB Results'
[IO.File]::WriteAllText((Join-Path $created 'Functional DrugB config.json'),($drugB|ConvertTo-Json -Depth 20),$utf8)
foreach($module in @('rSeqTU','OpDetect')){
    $data=Join-Path $PSScriptRoot $module
    $config=Get-Content -LiteralPath (Join-Path $data 'config.template.json') -Raw -Encoding UTF8|ConvertFrom-Json
    $config.OUTPUT=Join-Path $created ($module+' Results')
    if($module -ceq 'rSeqTU'){
        foreach($key in @('BAM','GFF','FASTA')){$config.$key=Join-Path $data $config.$key}
    }else{
        $config.REFERENCE_FA=Join-Path $data $config.REFERENCE_FA
        $config.ANNOTATION_GFF=Join-Path $data $config.ANNOTATION_GFF
        foreach($sample in $config.SAMPLES){$sample.r1=Join-Path $data $sample.r1}
        $config.SAMPLES|Export-Csv -LiteralPath (Join-Path $created 'OpDetect samples.csv') -NoTypeInformation -Encoding UTF8
    }
    [IO.File]::WriteAllText((Join-Path $created ($module+' config.json')),($config|ConvertTo-Json -Depth 20),$utf8)
}

$pod5=Import-Csv -LiteralPath (Join-Path $PSScriptRoot 'POD5-format-only\samples.template.csv')
foreach($sample in $pod5){$sample.pod5_dir=Join-Path (Join-Path $PSScriptRoot 'POD5-format-only') $sample.pod5_dir}
$pod5|Export-Csv -LiteralPath (Join-Path $created 'POD5 format samples.csv') -NoTypeInformation -Encoding UTF8
[IO.File]::WriteAllText((Join-Path $created 'START HERE.txt'),"Read PRACTICE GUIDE.html beside Prepare-Practice.ps1. No application, analysis, VM or settings change was started. Output folders are intentionally left uncreated until you run an exercise.",$utf8)
Write-Output $created
