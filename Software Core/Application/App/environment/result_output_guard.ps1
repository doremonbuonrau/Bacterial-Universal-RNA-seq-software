# GUI preflight only. The native worker independently protects existing results.
function Test-BraNewResultsDirectory {
    param([string]$Path, [scriptblock]$Notify = $null)
    if ([string]::IsNullOrWhiteSpace($Path)) { return $true }
    try { $full = [IO.Path]::GetFullPath($Path.Trim()) } catch { return $true }
    if (-not [IO.Directory]::Exists($full) -and -not [IO.File]::Exists($full)) { return $true }
    $message = "This result name is already in use:`r`n`r`n$full`r`n`r`nPlease choose another name or output folder, then run again.`r`n`r`nYour existing results are preserved."
    if ($Notify) { [void](& $Notify $message) }
    else {
        [void][System.Windows.Forms.MessageBox]::Show($message, 'Choose another result name',
            [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Warning)
    }
    return $false
}
