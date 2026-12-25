# Only the qualified DE handoff's explicit reference parents are eligible.
Set-StrictMode -Version Latest

function Add-BraDEReferenceContexts([object]$Plan,[object]$Original,[string]$StateRoot,[scriptblock]$AssertContinue=$null) {
    $names=@('gene_metadata.tsv','gene metadata.tsv','gene_coordinates.tsv','gene coordinates.tsv','features.saf',
        'annotation.normalized.gff3','annotation.normalized.gff','annotation.original.gff3','annotation.original.gff','annotation.original.gtf',
        'reference.fasta','reference.fa','genome.fasta','genome.fa','reference.fna','genome.fna')
    $folders=@('.','reference','Reference','Reference support','Intermediate files/Browser files/Reference',
        'intermediate/Browser files/Reference','Intermediate files/Reference','intermediate/Reference','analysis_ready/reference',
        'analysis_ready/Intermediate files/Browser files/Reference','Results/Intermediate files/Browser files/Reference')
    $parents=[ordered]@{}
    foreach($key in @('annotation_file','gene_annotation_file','gene_metadata_file','coordinate_file','annotation_sequence_file')) {
        if($Original.PSObject.Properties[$key] -and $Original.$key) {
            $path=[IO.Path]::GetFullPath([string]$Original.$key);Assert-BraNoReparsePath $path
            if(-not [IO.File]::Exists((ConvertTo-BraIoPath $path))){throw 'Selected DE reference is missing'}
            $parent=[IO.Path]::GetDirectoryName($path)
            if(-not $parents.Contains($parent)){$parents[$parent]=New-Object 'Collections.Generic.List[string]'}
            if(-not $parents[$parent].Contains($path)){$parents[$parent].Add($path)}
        }
    }
    $contexts=New-Object 'Collections.Generic.List[object]';$inputs=New-Object 'Collections.Generic.List[object]'
    $remap=@{}
    foreach($parent in $parents.Keys) {
        if($AssertContinue){& $AssertContinue}
        $files=[ordered]@{}
        foreach($folder in $folders) {
            $directory=if($folder -ceq '.'){$parent}else{Join-Path $parent $folder.Replace('/','\')}
            Assert-BraNoReparsePath $directory
            foreach($name in $names) {
                $path=[IO.Path]::GetFullPath((Join-Path $directory $name));Assert-BraNoReparsePath $path
                if([IO.File]::Exists((ConvertTo-BraIoPath $path))) {
                    $relative=if($folder -ceq '.'){$name}else{$folder+'/'+$name}
                    if(-not $files.Contains($relative)){$files[$relative]=$path}
                }
            }
        }
        foreach($path in $parents[$parent]) {
            $relative=[IO.Path]::GetFileName($path)
            if(-not $files.Contains($relative)){$files[$relative]=$path}
        }
        if($files.Contains('reference.fasta')){
            $verified=Find-BraCodingSource $parent $files['reference.fasta']
            if($verified){$files['coding-reference'+[IO.Path]::GetExtension($verified).ToLowerInvariant()]=$verified}
        }
        # A lone selected file keeps the existing direct-file/SCP path.
        if($files.Count -le 1){continue}
        $total=0L
        foreach($path in $files.Values){$total+=(New-Object IO.FileInfo((ConvertTo-BraIoPath $path))).Length}
        $drive=New-Object IO.DriveInfo([IO.Path]::GetPathRoot((Get-BraNativeWorkRoot)))
        if($drive.AvailableFreeSpace -lt $total+1073741824){throw 'Insufficient private context-staging space; originals are unchanged'}
        $id='reference_context_'+$contexts.Count.ToString('D4');$guest=$Plan.Root+'/'+$id
        $directory=Join-Path (Get-BraNativeWorkRoot) ('transfers\'+$Plan.JobId+'\reference-contexts');Assert-BraNoReparsePath $directory
        [void][IO.Directory]::CreateDirectory((ConvertTo-BraIoPath $directory))
        $archive=Join-Path $directory ($id+'.zip');$partial=$archive+'.partial';$manifest=Join-Path $directory ($id+'.manifest.json')
        Add-Type -AssemblyName System.IO.Compression
        $stream=[IO.File]::Open((ConvertTo-BraIoPath $partial),[IO.FileMode]::CreateNew,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
        $zip=$null;$rows=New-Object 'Collections.Generic.List[object]';$contextInputs=New-Object 'Collections.Generic.List[object]'
        try {
            $zip=New-Object IO.Compression.ZipArchive -ArgumentList @($stream,[IO.Compression.ZipArchiveMode]::Create,$true)
            foreach($relative in $files.Keys) {
                if($AssertContinue){& $AssertContinue}
                $path=$files[$relative];$hash=Get-BraFileSha256 $path $AssertContinue
                foreach($old in $Plan.Inputs){if($old.Host -ieq $path -and $old.Sha256 -cne $hash){throw 'Selected reference changed after planning'}}
                $source=$null;$target=$null;$digest=$null
                try {
                    $source=[IO.File]::Open((ConvertTo-BraIoPath $path),[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::Read)
                    $length=$source.Length;$entry=$zip.CreateEntry($relative,[IO.Compression.CompressionLevel]::Fastest);$target=$entry.Open()
                    $digest=[Security.Cryptography.SHA256]::Create();$buffer=New-Object byte[] 1048576
                    while(($read=$source.Read($buffer,0,$buffer.Length)) -gt 0) {
                        if($AssertContinue){& $AssertContinue}
                        [void]$digest.TransformBlock($buffer,0,$read,$buffer,0);$target.Write($buffer,0,$read)
                    }
                    [void]$digest.TransformFinalBlock((New-Object byte[] 0),0,0)
                    $copied=[BitConverter]::ToString($digest.Hash).Replace('-','').ToLowerInvariant()
                    if($copied -cne $hash -or $source.Length -ne $length){throw 'Reference changed during archive staging'}
                } finally {if($target){$target.Dispose()};if($source){$source.Dispose()};if($digest){$digest.Dispose()}}
                $rows.Add([pscustomobject]@{path=$relative;bytes=$length;sha256=$hash})
                $contextInputs.Add([pscustomobject]@{Host=$path;Directory=$guest;Guest=$guest+'/'+$relative;Bytes=$length;Sha256=$hash;ReferenceContext=$id})
            }
        } finally {if($zip){$zip.Dispose()};$stream.Dispose()}
        foreach($input in $contextInputs){if((Get-BraFileSha256 $input.Host $AssertContinue) -cne $input.Sha256){throw 'Reference changed before archive sealing'}}
        if($AssertContinue){& $AssertContinue}
        [IO.File]::Move((ConvertTo-BraIoPath $partial),(ConvertTo-BraIoPath $archive))
        $archiveHash=Get-BraFileSha256 $archive $AssertContinue
        $bytes=[Text.UTF8Encoding]::new($false).GetBytes((@{sha256=$archiveHash;files=@($rows.ToArray())}|ConvertTo-Json -Depth 8 -Compress))
        $writer=[IO.File]::Open((ConvertTo-BraIoPath $manifest),[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
        try{$writer.Write($bytes,0,$bytes.Length);$writer.Flush($true)}finally{$writer.Dispose()}
        $contexts.Add([pscustomobject]@{Id=$id;Archive=$archive;Manifest=$manifest;Sha256=$archiveHash;ManifestSha256=(Get-BraFileSha256 $manifest $AssertContinue);GuestRoot=$guest})
        foreach($input in $contextInputs){$inputs.Add($input);$remap[$input.Host]=$input.Guest}
    }
    if($contexts.Count) {
        foreach($old in $Plan.Inputs) {
            if($remap.ContainsKey($old.Host)) {
                foreach($entry in $Plan.Configuration.PSObject.Properties){if($entry.Value -is [string] -and $entry.Value -ceq $old.Guest){$entry.Value=$remap[$old.Host]}}
            } else {$inputs.Add($old)}
        }
        $Plan.Inputs=@($inputs.ToArray());$Plan|Add-Member NoteProperty ReferenceContexts @($contexts.ToArray())
    }
}

function Send-BraDEReferenceContexts([object]$Plan,[object]$Session,[scriptblock]$AssertContinue=$null) {
    if(-not $Plan.PSObject.Properties['ReferenceContexts']){return}
    foreach($context in $Plan.ReferenceContexts) {
        foreach($input in $Plan.Inputs){if($input.PSObject.Properties['ReferenceContext'] -and $input.ReferenceContext -ceq $context.Id -and
            (Get-BraFileSha256 $input.Host $AssertContinue) -cne $input.Sha256){throw 'Reference input changed before transfer'}}
        foreach($entry in @(@($context.Archive,$context.Sha256),@($context.Manifest,$context.ManifestSha256))) {
            if((Get-BraFileSha256 $entry[0] $AssertContinue) -cne $entry[1]){throw 'Reference archive identity changed'}
            $response=Send-BraRuntimeFile $Session $entry[0] $Plan.Root -AssertContinue $AssertContinue
            if($response.ExitCode -ne 0){throw ('Reference context transfer failed: '+$response.Stderr)}
        }
        $command='python3 /home/bra/work/files/runtime_file_bridge.py unpack-context '+$Plan.Root+'/'+[IO.Path]::GetFileName($context.Archive)+' '+$Plan.Root+'/'+[IO.Path]::GetFileName($context.Manifest)+' '+$context.GuestRoot+"`n"
        $response=Invoke-BraRuntimeScript $Session $command 120000 -AssertContinue $AssertContinue
        if($response.ExitCode -ne 0){throw ('Authenticated reference unpack failed: '+$response.Stderr)}
    }
}

function Find-BraCodingSource([string]$Folder,[string]$Fasta) {
    try {
        $project=[IO.Directory]::GetParent($Folder).Parent.FullName
        $receipt=Join-Path $project 'Intermediate files\Provenance\Native runtime.json'
        if(![IO.File]::Exists($receipt)){return}
        Assert-BraNoReparsePath $receipt
        $inputs=([IO.File]::ReadAllText($receipt)|ConvertFrom-Json).inputs
        $genome=(Get-FileHash -LiteralPath $Fasta -Algorithm SHA256).Hash
        if(!($inputs|Where-Object {$_.Sha256 -eq $genome})){return}
        $matchesByType=@($inputs|Where-Object {$_.Host -match '^[a-zA-Z]:\\.*\.(gtf|gff3?)$'})
        if($matchesByType.Count -ne 1){return}
        $file=$matchesByType[0].Host
        Assert-BraNoReparsePath $file
        if([IO.File]::Exists($file) -and (Get-Item -LiteralPath $file).Length -le 256MB -and (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -eq $matchesByType[0].Sha256){return $file}
    }catch{Write-Verbose 'Original RNA coding reference unavailable.'}
}
