# Keep this display folder name identical to rnaseq_suite.paths.processing_log_folder_name.
function Get-BraProcessingLogFolderName([string]$ProjectName) {
    $name=([regex]::Replace($ProjectName.Trim(),'[<>:"/\\|?*\x00-\x1f]','_')).Trim(' .')
    if($name.Length -gt 80){$name=$name.Substring(0,80)}
    if($name.Length -gt 0 -and [char]::IsHighSurrogate($name[$name.Length-1])){$name=$name.Substring(0,$name.Length-1)}
    $name=$name.TrimEnd([char[]]@(' ','.'))
    if(-not $name){$name='RNA-seq'}
    return 'Log files of '+$name+' project'
}
