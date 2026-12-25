# Engineering-only PS5.1 client boundary. No runtime installation or GUI activation.
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'runtime_job_request_prototype.ps1')
. (Join-Path $PSScriptRoot 'runtime_scope.ps1')

function Get-BraFileSha256([string]$Path,[scriptblock]$AssertContinue=$null) {
    $stream=[IO.File]::OpenRead((ConvertTo-BraIoPath $Path)); $digest=[Security.Cryptography.SHA256]::Create()
    try {
        if ('BraNative.FileIO' -as [type]) {
            try { return [BraNative.FileIO]::CopyHash($stream,$null,$AssertContinue) }
            catch { if ($AssertContinue) { & $AssertContinue };throw }
        }
        if ($AssertContinue) {
            $buffer=New-Object byte[] 1048576
            while ($true) { & $AssertContinue;$count=$stream.Read($buffer,0,$buffer.Length);if(-not $count){break};[void]$digest.TransformBlock($buffer,0,$count,$buffer,0) }
            [void]$digest.TransformFinalBlock((New-Object byte[] 0),0,0)
            return [BitConverter]::ToString($digest.Hash).Replace('-','').ToLowerInvariant()
        }
        return [BitConverter]::ToString($digest.ComputeHash($stream)).Replace('-','').ToLowerInvariant()
    }
    finally { $stream.Dispose(); $digest.Dispose() }
}

function ConvertTo-BraNativeArgument([AllowEmptyString()][string]$Value) {
    if ($null -eq $Value -or $Value.Contains([char]0)) { throw 'Invalid native argument' }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    return '"' + [regex]::Replace($escaped, '(\\+)$', '$1$1') + '"'
}

function Start-BraNativeClientProcess {
    param([string]$Executable,[string[]]$ArgumentList,[byte[]]$InputBytes=@(),[string]$InputFile='',[int]$InputTimeoutMilliseconds=120000,[scriptblock]$AssertContinue=$null,[scriptblock]$Progress=$null)
    if ($InputFile -and $AssertContinue) { & $AssertContinue }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $Executable
    $info.Arguments = (($ArgumentList | ForEach-Object { ConvertTo-BraNativeArgument $_ }) -join ' ')
    $info.UseShellExecute = $false; $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = New-Object Text.UTF8Encoding($false)
    $info.StandardErrorEncoding = New-Object Text.UTF8Encoding($false)
    $process = New-Object Diagnostics.Process
    $process.StartInfo = $info
    $started=$false
    try {
        if ($InputTimeoutMilliseconds -lt 0 -or ($InputTimeoutMilliseconds -eq 0 -and -not $AssertContinue)) { throw 'A zero timeout requires a cancellation callback; negative timeouts are not supported' }
        if (-not $process.Start()) { throw 'Native client did not start' }
        $started=$true
        $stdout = $process.StandardOutput.ReadToEndAsync(); $stderr = $process.StandardError.ReadToEndAsync()
        if ($InputFile) {
            if ($InputBytes.Length) { throw 'Choose either byte input or file input' }
            $incoming=[IO.File]::OpenRead((ConvertTo-BraIoPath $InputFile))
            try {
                $copy=$incoming.CopyToAsync($process.StandardInput.BaseStream)
                $watch=[Diagnostics.Stopwatch]::StartNew()
                if($Progress){& $Progress ([long]0) ([long]$incoming.Length)}
                while (-not $copy.Wait(1000)) {
                    if ($AssertContinue) { & $AssertContinue }
                    if($Progress){& $Progress ([long]$incoming.Position) ([long]$incoming.Length)}
                    if ($process.HasExited) { throw ('Input client exited early: '+$stderr.Result) }
                    if ($InputTimeoutMilliseconds -gt 0 -and $watch.ElapsedMilliseconds -ge $InputTimeoutMilliseconds) {
                        $process.Kill();$process.WaitForExit()
                        throw ('Owned input upload timed out: '+$stderr.Result)
                    }
                }
                [void]$copy.GetAwaiter().GetResult()
                if($Progress){& $Progress ([long]$incoming.Length) ([long]$incoming.Length)}
                if ($AssertContinue) { & $AssertContinue }
            } finally { $incoming.Dispose() }
        } else { $process.StandardInput.BaseStream.Write($InputBytes,0,$InputBytes.Length) }
        $process.StandardInput.Close()
        return [pscustomobject]@{Process=$process;Stdout=$stdout;Stderr=$stderr}
    } catch { if ($started -and -not $process.HasExited) { $process.Kill();$process.WaitForExit() };$process.Dispose();throw }
}

function Complete-BraNativeClientProcess {
    param([object]$Client,[int]$TimeoutMilliseconds=30000,[scriptblock]$AssertContinue=$null)
    try {
        # Bulk export has no wall-clock deadline, but still polls stop/owner lifetime.
        if ($TimeoutMilliseconds -lt 0 -or ($TimeoutMilliseconds -eq 0 -and -not $AssertContinue)) { throw 'A zero timeout requires a cancellation callback; negative timeouts are not supported' }
        if ($AssertContinue) {
            $watch=[Diagnostics.Stopwatch]::StartNew()
            & $AssertContinue
            while (-not $Client.Process.WaitForExit(1000)) {
                & $AssertContinue
                if ($TimeoutMilliseconds -gt 0 -and $watch.ElapsedMilliseconds -ge $TimeoutMilliseconds) { throw 'Owned client timed out' }
            }
            & $AssertContinue
        } elseif (-not $Client.Process.WaitForExit($TimeoutMilliseconds)) { $Client.Process.Kill();$Client.Process.WaitForExit();throw 'Owned client timed out' }
        return [pscustomobject]@{ExitCode=$Client.Process.ExitCode;Stdout=$Client.Stdout.Result;Stderr=$Client.Stderr.Result}
    } catch { if (-not $Client.Process.HasExited) { $Client.Process.Kill();$Client.Process.WaitForExit() };throw
    } finally { $Client.Process.Dispose() }
}

function Invoke-BraNativeClientProcess {
    param([string]$Executable,[string[]]$ArgumentList,[byte[]]$InputBytes=@(),[int]$TimeoutMilliseconds=30000,[string]$InputFile='',[scriptblock]$AssertContinue=$null,[scriptblock]$Progress=$null)
    $client=Start-BraNativeClientProcess -Executable $Executable -ArgumentList $ArgumentList -InputBytes $InputBytes -InputFile $InputFile -InputTimeoutMilliseconds $TimeoutMilliseconds -AssertContinue $AssertContinue -Progress $Progress
    return Complete-BraNativeClientProcess -Client $client -TimeoutMilliseconds $TimeoutMilliseconds -AssertContinue $AssertContinue
}

function Get-BraVerifiedClientPath {
    $clients = Join-Path (Get-BraNativeAssetRoot) 'openssh\clients'
    Assert-BraNoReparsePath $clients
    $receipt = Get-Content -Encoding UTF8 -LiteralPath (Join-Path $clients '..\receipt.json') -Raw | ConvertFrom-Json
    $proof = Get-Content -Encoding UTF8 -LiteralPath (Join-Path $clients '..\signature-verification.json') -Raw | ConvertFrom-Json
    if ($proof.result -cne 'PASS' -or @($proof.signatures).Count -ne 5 -or @($proof.signatures | Where-Object { $_.Status -cne 'Valid' }).Count) { throw 'Client signatures unverified' }
    foreach ($row in $receipt.files) {
        $path = [IO.Path]::GetFullPath((Join-Path (Join-Path $clients '..') $row.path))
        if (-not $path.StartsWith($clients+'\',[StringComparison]::OrdinalIgnoreCase) -or (Get-BraFileSha256 $path) -cne $row.sha256) { throw 'Client integrity mismatch' }
    }
    return $clients
}

function New-BraRuntimeClientSession {
    param([string]$Stage,[ValidateRange(1,65535)][int]$Port)
    $root = (Join-Path (Get-BraNativeWorkRoot) 'instances').TrimEnd('\')+'\'
    $stagePath = [IO.Path]::GetFullPath($Stage).TrimEnd('\')
    if (-not $stagePath.StartsWith($root,[StringComparison]::OrdinalIgnoreCase)) { throw 'Unmanaged development stage' }
    Assert-BraNoReparsePath $stagePath
    $clients=Get-BraVerifiedClientPath
    foreach ($name in @('known_hosts','private\client_ed25519')) {
        if (-not [IO.File]::Exists((Join-Path $stagePath $name))) { throw 'Pinned session identity missing' }
    }
    return [pscustomobject]@{Stage=$stagePath;Port=$Port;Clients=$clients;DevelopmentOnly=$true}
}

function Copy-BraNativeFile([string]$Source,[string]$Destination,[scriptblock]$AssertContinue=$null,[string]$ExpectedSha256='',[scriptblock]$Progress=$null) {
    Assert-BraNoReparsePath $Source;Assert-BraNoReparsePath $Destination
    $incoming=[IO.File]::OpenRead((ConvertTo-BraIoPath $Source));$outgoing=$null
    try {
        if($AssertContinue){& $AssertContinue}
        $outgoing=[IO.File]::Open((ConvertTo-BraIoPath $Destination),[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
        if($ExpectedSha256){
            if($ExpectedSha256 -cnotmatch '^[a-f0-9]{64}$'){throw 'Invalid expected input checksum'}
            $last=[Diagnostics.Stopwatch]::StartNew()
            $tick={
                if($AssertContinue){& $AssertContinue}
                if($Progress -and $last.ElapsedMilliseconds -ge 1000){& $Progress ([long]$incoming.Position) ([long]$incoming.Length);$last.Restart()}
            }
            if($Progress){& $Progress ([long]0) ([long]$incoming.Length)}
            $actual=[BraNative.FileIO]::CopyHash($incoming,$outgoing,$tick)
            if($actual -cne $ExpectedSha256){throw 'Input changed during staging; analysis not started'}
            if($Progress){& $Progress ([long]$incoming.Length) ([long]$incoming.Length)}
        }else{
            $buffer=New-Object byte[] 1048576
            while($true){if($AssertContinue){& $AssertContinue};$count=$incoming.Read($buffer,0,$buffer.Length);if(-not $count){break};$outgoing.Write($buffer,0,$count)}
        }
        $outgoing.Flush($true)
    } finally { $incoming.Dispose();if($null -ne $outgoing){$outgoing.Dispose()} }
}

function Invoke-BraRuntimeScript {
    param([object]$Session,[string]$Script,[int]$TimeoutMilliseconds=30000,[scriptblock]$AssertContinue=$null)
    $known = 'UserKnownHostsFile="' + (Join-Path $Session.Stage 'known_hosts').Replace('\','/') + '"'
    $arguments = @('-F','none','-i',(Join-Path $Session.Stage 'private\client_ed25519'),'-p',[string]$Session.Port,
        '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
        '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','bra@127.0.0.1','bash -s')
    if ($TimeoutMilliseconds -eq 0) { $arguments=@('-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3')+$arguments }
    return Invoke-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'ssh.exe') -ArgumentList $arguments `
        -InputBytes ((New-Object Text.UTF8Encoding($false)).GetBytes($Script)) -TimeoutMilliseconds $TimeoutMilliseconds -AssertContinue $AssertContinue
}

function Send-BraRuntimeFile {
    param([object]$Session,[string]$Source,[string]$Destination,[scriptblock]$AssertContinue=$null,[string]$ExpectedSha256='',[scriptblock]$Progress=$null)
    $sourcePath = [IO.Path]::GetFullPath($Source)
    $root = (Get-BraNativeStateRoot).TrimEnd('\')+'\'
    $storage = (Get-BraNativeStorageRoot).TrimEnd('\')+'\'
    $work = (Get-BraNativeWorkRoot).TrimEnd('\')+'\'
    $support = [IO.Path]::GetFullPath($PSScriptRoot).TrimEnd('\')+'\'
    if ((-not $sourcePath.StartsWith($root,[StringComparison]::OrdinalIgnoreCase) -and -not $sourcePath.StartsWith($storage,[StringComparison]::OrdinalIgnoreCase) -and -not $sourcePath.StartsWith($work,[StringComparison]::OrdinalIgnoreCase) -and -not $sourcePath.StartsWith($support,[StringComparison]::OrdinalIgnoreCase)) -or $sourcePath -match '\\(?:private|recovery)\\' -or
        $Destination -notmatch '^/home/bra/work(?:/[A-Za-z0-9_-]+)*$') { throw 'Unmanaged transfer path' }
    Assert-BraNoReparsePath $sourcePath
    if ([IO.File]::GetAttributes((ConvertTo-BraIoPath $sourcePath)) -band [IO.FileAttributes]::ReparsePoint) { throw 'No linked uploads' }
    $known = 'UserKnownHostsFile="' + (Join-Path $Session.Stage 'known_hosts').Replace('\','/') + '"'
    if($ExpectedSha256 -and $ExpectedSha256 -cnotmatch '^[a-f0-9]{64}$'){throw 'Invalid expected upload checksum'}
    if ($sourcePath.Length -ge 248) {
        if ($AssertContinue) { & $AssertContinue }
        # Windows SCP stat rejects deep paths; stream bytes through the same pinned SSH client.
        $uploadCode=@'
import base64,hashlib,json,os,re,shutil,sys,uuid
from pathlib import Path
ROOT=Path('/home/bra/work')
data=json.loads(base64.b64decode(sys.argv[1],validate=True))
target=Path(data['path'])
if not target.is_absolute() or not target.is_relative_to(ROOT) or '..' in target.parts:
    raise ValueError('Only managed upload paths')
if type(data['bytes']) is not int or data['bytes']<0 or not re.fullmatch('[0-9a-f]{64}',data['sha256']):
    raise ValueError('Invalid upload inventory')
for part in (target,*target.parents):
    if part.is_symlink():raise ValueError('No linked uploads')
    if part==ROOT:break
if target.exists():raise FileExistsError('Preserve existing uploaded input')
target.parent.mkdir(parents=True,exist_ok=True)
if shutil.disk_usage(target.parent).free<data['bytes']+1073741824:raise ValueError('Insufficient guest input space')
temporary=target.parent/('.upload-'+uuid.uuid4().hex)
digest=hashlib.sha256();count=0
with temporary.open('xb') as output:
    for chunk in iter(lambda:sys.stdin.buffer.read(1048576),b''):
        count+=len(chunk)
        if count>data['bytes']:raise ValueError('Input exceeded declared length')
        output.write(chunk);digest.update(chunk)
    output.flush();os.fsync(output.fileno())
if count!=data['bytes'] or digest.hexdigest()!=data['sha256']:raise ValueError('Uploaded input identity mismatch')
os.link(temporary,target)
temporary.unlink()
print(json.dumps({'result':'PASS','bytes':count,'sha256':digest.hexdigest()}))
'@
        $encoding=New-Object Text.UTF8Encoding($false)
        $payload=[Convert]::ToBase64String($encoding.GetBytes((@{path=($Destination+'/'+[IO.Path]::GetFileName($sourcePath));bytes=(New-Object IO.FileInfo((ConvertTo-BraIoPath $sourcePath))).Length;sha256=$(if($ExpectedSha256){$ExpectedSha256}else{Get-BraFileSha256 $sourcePath $AssertContinue})}|ConvertTo-Json -Compress)))
        $encoded=[Convert]::ToBase64String($encoding.GetBytes($uploadCode))
        $command='python3 -c ''import base64;exec(base64.b64decode("'+$encoded+'"))'' '+$payload
        $values=@('-F','none','-i',(Join-Path $Session.Stage 'private\client_ed25519'),'-p',[string]$Session.Port,
            '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
            '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','bra@127.0.0.1',$command)
        # Budget for measured encrypted transfer speed, capped at 30 minutes.
        $uploadTimeout=[int][Math]::Min(1800000,[Math]::Max(120000,[Math]::Ceiling((New-Object IO.FileInfo((ConvertTo-BraIoPath $sourcePath))).Length/4194304)*1000))
        return Invoke-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'ssh.exe') -ArgumentList $values -InputFile $sourcePath -TimeoutMilliseconds $uploadTimeout -AssertContinue $AssertContinue -Progress $Progress
    }
    $arguments = @('-F','none','-i',(Join-Path $Session.Stage 'private\client_ed25519'),'-P',[string]$Session.Port,
        '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
        '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','--',$sourcePath,('bra@127.0.0.1:'+$Destination+'/'))
    $uploadTimeout=[int][Math]::Min(1800000,[Math]::Max(120000,[Math]::Ceiling((New-Object IO.FileInfo((ConvertTo-BraIoPath $sourcePath))).Length/4194304)*1000))
    if(-not $Progress){return Invoke-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'scp.exe') -ArgumentList $arguments -TimeoutMilliseconds $uploadTimeout -AssertContinue $AssertContinue}
    # Keep native SCP throughput. Poll metadata asynchronously over the same pinned
    # SSH session; a slow or failed progress probe cannot block the file transfer.
    $encoding=New-Object Text.UTF8Encoding($false)
    $remoteFile=$Destination+'/'+[IO.Path]::GetFileName($sourcePath)
    $pathData=[Convert]::ToBase64String($encoding.GetBytes($remoteFile))
    $command='python3 -c ''import base64,os,sys; p=base64.b64decode(sys.argv[1]).decode(); print(os.stat(p).st_size if os.path.isfile(p) else 0)'' '+$pathData
    $probeArguments=@('-F','none','-i',(Join-Path $Session.Stage 'private\client_ed25519'),'-p',[string]$Session.Port,
        '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
        '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','bra@127.0.0.1',$command)
    $client=$null;$probe=$null;$watch=[Diagnostics.Stopwatch]::StartNew();$probeWatch=[Diagnostics.Stopwatch]::StartNew()
    $total=[long](New-Object IO.FileInfo((ConvertTo-BraIoPath $sourcePath))).Length;$done=0L
    try{
        if($AssertContinue){& $AssertContinue}
        & $Progress $done $total
        $client=Start-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'scp.exe') -ArgumentList $arguments -AssertContinue $AssertContinue
        while(-not $client.Process.WaitForExit(1000)){
            if($AssertContinue){& $AssertContinue}
            if($watch.ElapsedMilliseconds -ge $uploadTimeout){throw 'Owned input upload timed out'}
            if($probe -and ($probe.Process.HasExited -or $probeWatch.ElapsedMilliseconds -ge 5000)){
                try{
                    $sample=Complete-BraNativeClientProcess $probe -TimeoutMilliseconds 1
                    $observed=0L
                    if($sample.ExitCode -eq 0 -and [long]::TryParse($sample.Stdout.Trim(),[ref]$observed)){$done=[Math]::Max($done,[Math]::Min($total,$observed))}
                }catch{}finally{$probe=$null;$probeWatch.Restart()}
            }
            if(-not $probe -and $probeWatch.ElapsedMilliseconds -ge 1000){
                try{$probe=Start-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'ssh.exe') -ArgumentList $probeArguments;$probeWatch.Restart()}catch{$probeWatch.Restart()}
            }
            & $Progress $done $total
        }
        $finished=$client;$client=$null
        $result=Complete-BraNativeClientProcess $finished -TimeoutMilliseconds $uploadTimeout -AssertContinue $AssertContinue
        if($result.ExitCode -eq 0){& $Progress $total $total}
        return $result
    }finally{
        foreach($owned in @($probe,$client)){
            if($null -ne $owned){try{[void](Complete-BraNativeClientProcess $owned -TimeoutMilliseconds 1)}catch{}}
        }
    }
}

function Invoke-BraRuntimeJob {
    param([object]$Session,[object]$Request,[string]$RequestPath)
    if ($Request.job_id -cnotmatch '^[0-9a-f]{32}$' -or [IO.Path]::GetFileName($RequestPath) -cne ($Request.job_id+'.json')) { throw 'Job request identity mismatch' }
    Write-BraGuestJobRequest -Request $Request -Path $RequestPath
    $transfer = Send-BraRuntimeFile -Session $Session -Source $RequestPath -Destination '/home/bra/work/requests'
    if ($transfer.ExitCode -ne 0) { throw ('Request transfer failed: '+$transfer.Stderr) }
    $script = 'python3 /home/bra/work/files/guest_job_runner.py run /home/bra/work/requests/'+$Request.job_id+'.json'+"`n"
    return Invoke-BraRuntimeScript -Session $Session -Script $script -TimeoutMilliseconds 120000
}

function Receive-BraRuntimeFile {
    param([object]$Session,[string]$Source,[string]$Destination,[scriptblock]$AssertContinue=$null)
    $root=(Join-Path (Get-BraNativeWorkRoot) 'transfers').TrimEnd('\')+'\'
    $destinationPath=[IO.Path]::GetFullPath($Destination)
    if (-not $destinationPath.StartsWith($root,[StringComparison]::OrdinalIgnoreCase) -or
        $Source -notmatch '^/home/bra/work(?:/[A-Za-z0-9_.-]+)+$' -or ($Source -split '/') -contains '..') { throw 'Unmanaged retrieval path' }
    Assert-BraNoReparsePath $destinationPath
    if ([IO.File]::Exists($destinationPath) -or [IO.Directory]::Exists($destinationPath)) { throw 'Never replace a result file' }
    $temporary=$destinationPath+'.'+[Guid]::NewGuid().ToString('N')+'.partial'
    $known='UserKnownHostsFile="'+(Join-Path $Session.Stage 'known_hosts').Replace('\','/')+'"'
    $values=@('-F','none','-i',(Join-Path $Session.Stage 'private\client_ed25519'),'-P',[string]$Session.Port,
        '-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=yes','-o',$known,
        '-o','GlobalKnownHostsFile=none','-o','ConnectTimeout=5','--',('bra@127.0.0.1:'+$Source),$temporary)
    $values=@('-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3')+$values
    $result=Invoke-BraNativeClientProcess -Executable (Join-Path $Session.Clients 'scp.exe') -ArgumentList $values -TimeoutMilliseconds 0 -AssertContinue $AssertContinue
    if ($result.ExitCode -ne 0) { throw ('Result retrieval failed; partial retained: '+$result.Stderr) }
    if ($AssertContinue) { & $AssertContinue }
    [IO.File]::Move($temporary,$destinationPath)
    return $destinationPath
}
