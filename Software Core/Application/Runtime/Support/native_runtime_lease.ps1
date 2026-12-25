# Engineering-only per-user lease. The live OS handle, not a retained PID, owns it.
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bundled_runtime_client.ps1')

function Enter-BraNativeRuntimeLease {
    $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $folder=Join-Path (Get-BraNativeStateRoot) ('leases\'+$sid)
    Assert-BraNoReparsePath $folder
    [void][IO.Directory]::CreateDirectory($folder)
    $acl=Invoke-BraNativeClientProcess -Executable (Join-Path $env:SystemRoot 'System32\icacls.exe') -ArgumentList @($folder,'/inheritance:r','/grant:r',('*'+$sid+':(OI)(CI)F'),'*S-1-5-18:(OI)(CI)F')
    if ($acl.ExitCode -ne 0) { throw 'Private native lease ACL setup failed' }
    $path=Join-Path $folder 'worker.lock';Assert-BraNoReparsePath $path
    try { $stream=[IO.File]::Open($path,[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::Read) }
    catch [IO.IOException] { throw 'Another native runtime worker is active for this Windows user. Wait or stop that owned job before starting another.' }
    try {
        $bytes=(New-Object Text.UTF8Encoding($false)).GetBytes((@{pid=$PID;started_utc=[Diagnostics.Process]::GetCurrentProcess().StartTime.ToUniversalTime().ToString('o');development_only=$true}|ConvertTo-Json -Compress))
        $stream.SetLength(0);$stream.Write($bytes,0,$bytes.Length);$stream.Flush($true)
        return $stream
    } catch { $stream.Dispose();throw }
}
