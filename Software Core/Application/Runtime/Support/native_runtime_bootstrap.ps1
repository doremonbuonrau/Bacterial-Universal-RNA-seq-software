param([Parameter(Mandatory=$true)][string]$StateRoot,[switch]$Development)
# Execution acceptance is hash-pinned; public distribution approval remains separate.
$script:BraNativeDevelopment=[bool]$Development
if(-not $Development){
    . (Join-Path $PSScriptRoot 'qualified_runtime_admission.ps1')
    $qualifiedProduct=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
    [void](Get-BraQualifiedExecutionProfile -ProductRoot $qualifiedProduct)
}
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot 'bundled_runtime_client.ps1')
$script:BraNativeAssetRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\Assets')).TrimEnd('\')
$script:BraNativeStateRoot=[IO.Path]::GetFullPath($StateRoot).TrimEnd('\')
$productRoot=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')+'\'
Assert-BraNativeStateDirectory $script:BraNativeStateRoot $productRoot.TrimEnd('\')
Initialize-BraNativeLocalState $script:BraNativeStateRoot
Assert-BraNoReparsePath $script:BraNativeAssetRoot;Assert-BraNoReparsePath $script:BraNativeStateRoot
[void][IO.Directory]::CreateDirectory($script:BraNativeStateRoot)
$ownerSid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$stateAcl=Invoke-BraNativeClientProcess -Executable (Join-Path $env:SystemRoot 'System32\icacls.exe') -ArgumentList @($script:BraNativeStateRoot,'/inheritance:r','/grant:r',('*'+$ownerSid+':(OI)(CI)F'),'*S-1-5-18:(OI)(CI)F')
if ($stateAcl.ExitCode -ne 0) { throw 'Private per-user runtime state ACL setup failed' }
$resourceFile=Join-Path $productRoot 'Application/App/environment/runtime_resources.ps1'
if((Get-BraFileSha256 $resourceFile) -cne '4e28a8b417d6a54e1b91dde4945864291244de1bc4b27076e2e02f780fed79dc'){throw 'CPU and RAM helper identity changed'}
. $resourceFile
. (Join-Path $PSScriptRoot 'native_runtime_lease.ps1')
. (Join-Path $PSScriptRoot 'native_package_maintenance.ps1')
. (Join-Path $PSScriptRoot 'native_rseqtu_component.ps1')
if (-not ('BraNative.Host' -as [type])) {
    $braPreviousTemp=$env:TEMP;$braPreviousTmp=$env:TMP
    $braCompilerTemp=Join-Path (Get-BraNativeStorageRoot) 'compiler-tmp'
    [void][IO.Directory]::CreateDirectory($braCompilerTemp)
    try { $env:TEMP=$braCompilerTemp;$env:TMP=$braCompilerTemp;Add-Type -Path (Join-Path $PSScriptRoot 'runtime_native_host.cs') -ReferencedAssemblies @('System.dll','System.Core.dll','System.IO.Compression.dll','System.IO.Compression.FileSystem.dll') }
    finally { $env:TEMP=$braPreviousTemp;$env:TMP=$braPreviousTmp }
}

function Save-BraRuntimeState([string]$Stage,[object]$State,[object]$Component=$null) {
    if(Get-Variable -Scope Script -Name BraActiveResources -ErrorAction SilentlyContinue){$State.resources=$script:BraActiveResources}
    if($Component){$State.rseqtu_component=@{id=$Component.Id;sha256=$Component.Sha256;prefix=$Component.Prefix}}
    $path=Join-Path $Stage 'live-state.json';$temporary=Join-Path $Stage ([IO.Path]::GetRandomFileName()+'.tmp')
    $bytes=(New-Object Text.UTF8Encoding($false)).GetBytes(($State | ConvertTo-Json -Depth 8 -Compress))
    $stream=[IO.File]::Open($temporary,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
    try { $stream.Write($bytes,0,$bytes.Length);$stream.Flush($true) } finally { $stream.Dispose() }
    if ([IO.File]::Exists($path)) { [IO.File]::Replace($temporary,$path,[NullString]::Value) } else { [IO.File]::Move($temporary,$path) }
}

function Read-BraRuntimeSerial([string]$Path) {
    $stream=[IO.File]::Open($Path,[IO.FileMode]::Open,[IO.FileAccess]::Read,[IO.FileShare]::ReadWrite)
    $reader=$null
    try {
        if ($stream.Length -gt 4194304) { throw 'Bootstrap serial exceeded its bounded limit' }
        $reader=New-Object IO.StreamReader -ArgumentList $stream
        return $reader.ReadToEnd()
    } finally { if ($null -ne $reader) { $reader.Dispose() } else { $stream.Dispose() } }
}

function New-BraNativeEnrollmentIso([string]$Stage,[byte[]]$UserData,[byte[]]$Metadata) {
    if ($UserData.Length -gt 65536 -or $Metadata.Length -gt 4096) { throw 'Enrollment data exceeds bounded limit' }
    $folder=Join-Path $Stage 'seed-data';[void][IO.Directory]::CreateDirectory($folder)
    [IO.File]::WriteAllBytes((Join-Path $folder 'user-data'),$UserData)
    [IO.File]::WriteAllBytes((Join-Path $folder 'meta-data'),$Metadata)
    $image=New-Object -ComObject IMAPI2FS.MsftFileSystemImage
    $image.FileSystemsToCreate=3;$image.VolumeName='CIDATA'
    $image.Root.AddTree($folder,$false)
    $result=$image.CreateResultImage()
    [BraNative.Host]::SaveIsoStream($result.ImageStream,(Join-Path $Stage 'seed.iso'))
}

function Send-BraRuntimeQmp([object]$Runtime,[ValidateSet('qmp_capabilities','query-status','system_powerdown')][string]$Command) {
    $token=[Guid]::NewGuid().ToString('N')
    $Runtime.Qmp.Send((@{execute=$Command;id=$token} | ConvertTo-Json -Compress))
    $clock=[Diagnostics.Stopwatch]::StartNew()
    while ($clock.ElapsedMilliseconds -lt 10000) {
        $message=$Runtime.Qmp.Next([Math]::Max(1,10000-[int]$clock.ElapsedMilliseconds)) | ConvertFrom-Json
        if ($message.PSObject.Properties['id'] -and $message.id -ceq $token) {
            if ($message.PSObject.Properties['error']) { throw 'Owned QMP command rejected' }
            return $message.return
        }
    }
    throw 'Owned QMP response expired'
}

function Get-BraNativeStartupMessage([string]$Stage,[string]$Message) {
    $details=''
    try {
        $path=Join-Path $Stage 'stderr.log'
        if([IO.File]::Exists($path)){
            $details=(Read-BraRuntimeSerial $path).Trim()
            if($details.Length -gt 16384){$details=$details.Substring($details.Length-16384)}
        }
    } catch {$details='Could not read runtime stderr: '+$_.Exception.Message}
    $result=$Message+"`nRetained runtime logs: "+$Stage
    if($details){$result+="`nRuntime stderr:`n"+$details}
    return $result
}

function Start-BraNativeRuntimeWorker {
    param([Parameter(Mandatory=$true)][switch]$DedicatedWorker,
          [ValidateSet('scientific','core')][string]$CpuProfile='core',
          [ValidateSet('isolated','online')][string]$NetworkProfile='isolated',
          [scriptblock]$AssertContinue=$null,
          [ValidateSet('none','rseqtu')][string]$Component='none',
          [switch]$PackageBuild,[ValidateRange(32,1048576)][long]$WorkspaceGiB=32)
    if($AssertContinue){& $AssertContinue}
    if (-not $DedicatedWorker) { throw 'Run bootstrap only in a dedicated non-GUI worker' }
    if (-not [BraNative.Host]::WhpxAvailable()) { throw 'Windows Hypervisor Platform unavailable. Enable supported virtualization/WHPX deliberately, then restart. No slow TCG fallback is used.' }
    [BraNative.Host]::OwnWorkerLifetime()
    $lease=Enter-BraNativeRuntimeLease
    $componentInfo=$null
    try {
    $root=Get-BraNativeWorkRoot
    $assets=Get-BraNativeAssetRoot
    $hostRoot=Join-Path $assets 'qemu'
    $hostProof=[IO.File]::ReadAllText((Join-Path $hostRoot 'inventory.json')) | ConvertFrom-Json
    foreach ($row in $hostProof.files) {
        $path=[IO.Path]::GetFullPath((Join-Path $hostRoot $row.path))
        if (-not $path.StartsWith($hostRoot+'\',[StringComparison]::OrdinalIgnoreCase) -or (Get-BraFileSha256 $path $AssertContinue) -cne $row.sha256) { throw 'Authenticated host closure changed' }
    }
    $baseInfo=[IO.File]::ReadAllText((Join-Path $assets 'linux-base\identity.json')) | ConvertFrom-Json
    $baseImage=Join-Path $assets 'linux-base\ubuntu.img'
    $scienceRoot=Join-Path $assets 'linux-science'
    $scienceInfo=[IO.File]::ReadAllText((Join-Path $scienceRoot 'verified-image.json')) | ConvertFrom-Json
    $science=Join-Path $scienceRoot 'scientific.qcow2'
    if ((Get-BraFileSha256 $baseImage $AssertContinue) -cne $baseInfo.sha256 -or (Get-BraFileSha256 $science $AssertContinue) -cne $scienceInfo.image_sha256) { throw 'Frozen guest image identity changed' }
    $originalScienceSha=[string]$scienceInfo.image_sha256
    # Lossless image repacking retains the base identity used by saved package receipts.
    if($scienceInfo.PSObject.Properties['repacked_from_sha256']){
        if($scienceInfo.repacked_from_sha256 -cnotmatch '^[a-f0-9]{64}$'){throw 'Invalid frozen image lineage'}
        $originalScienceSha=[string]$scienceInfo.repacked_from_sha256
    }
    $packageBuildInfo=$null
    $activePackages=Get-BraActivePackageImage $originalScienceSha $AssertContinue
    if($activePackages){$science=$activePackages.Image;$scienceInfo=[pscustomobject]@{image_sha256=$activePackages.Sha256}}
    if($PackageBuild){
        if($NetworkProfile -cne 'online'){throw 'Package builds require explicit online worker mode'}
        $packageBuildInfo=New-BraPackageBuild $science $scienceInfo.image_sha256 $AssertContinue
        $science=$packageBuildInfo.Image
    }
    if($Component -ceq 'rseqtu'){$componentInfo=Get-BraRseqtuComponent $assets $AssertContinue}
    $id=[Guid]::NewGuid().ToString('N');$stage=Join-Path $root ('instances\'+$id)
    [void][IO.Directory]::CreateDirectory($stage)
    $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $acl=Invoke-BraNativeClientProcess -Executable (Join-Path $env:SystemRoot 'System32\icacls.exe') -ArgumentList @($stage,'/inheritance:r','/grant:r',('*'+$sid+':(OI)(CI)F'),'*S-1-5-18:(OI)(CI)F') -AssertContinue $AssertContinue
    if ($acl.ExitCode -ne 0) { throw 'Private runtime ACL setup failed' }
    [void][IO.Directory]::CreateDirectory((Join-Path $stage 'private'));[void][IO.Directory]::CreateDirectory((Join-Path $stage 'tmp'))
    [IO.File]::WriteAllText((Join-Path $stage 'known_hosts'),'')
    $clients=Get-BraVerifiedClientPath
    $key=Invoke-BraNativeClientProcess -Executable (Join-Path $clients 'ssh-keygen.exe') -ArgumentList @('-q','-t','ed25519','-N','','-f',(Join-Path $stage 'private\client_ed25519')) -AssertContinue $AssertContinue
    if ($key.ExitCode -ne 0) { throw 'Per-user enrollment key generation failed' }
    $session=New-BraRuntimeClientSession -Stage $stage -Port 1
    $session.DevelopmentOnly=$script:BraNativeDevelopment
    $public=([IO.File]::ReadAllText((Join-Path $stage 'private\client_ed25519.pub')).Trim() -split '\s+')[0..1] -join ' '
    $config=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'runtime_cloud_config_template.json')) | ConvertFrom-Json
    if($componentInfo){$config.mounts+=,@(('LABEL='+$componentInfo.Label),$componentInfo.Prefix,'ext4','ro,nodev,nosuid','0','0')}
    if($PackageBuild){
        $config.mounts[0][3]='rw,nodev,nosuid'
        $config.runcmd=,@('sh','-ec',('chown -R bra:bra /home/bra/bra-build; chmod -R u+w /home/bra/bra-build; printf build > /home/bra/bra-build/PACKAGE_BUILD_'+$packageBuildInfo.Generation))+$config.runcmd
    }
    $config.users[0].ssh_authorized_keys=@('restrict '+$public)
    $utf8=New-Object Text.UTF8Encoding($false)
    $payload=$utf8.GetBytes('#cloud-config'+"`n"+($config | ConvertTo-Json -Depth 10 -Compress))
    $metadata=$utf8.GetBytes('instance-id: iid-bra-native-'+$id+"`nlocal-hostname: bra-runtime`n")
    New-BraNativeEnrollmentIso $stage $payload $metadata
    if($AssertContinue){& $AssertContinue}
    $listener=New-Object Net.Sockets.TcpListener([Net.IPAddress]::Loopback,0);$listener.Start()
    $port=$listener.LocalEndpoint.Port;$listener.Stop();$session.Port=$port
    $bin=Join-Path $hostRoot 'ucrt64\bin'
    $image=Invoke-BraNativeClientProcess -Executable (Join-Path $bin 'qemu-img.exe') -ArgumentList @('create','-f','qcow2','-F','qcow2','-b',$baseImage,(Join-Path $stage 'candidate.qcow2'),($WorkspaceGiB.ToString([Globalization.CultureInfo]::InvariantCulture)+'G')) -AssertContinue $AssertContinue
    if ($image.ExitCode -ne 0) { throw 'Private OS overlay creation failed' }
    [IO.File]::Copy((Join-Path $hostRoot 'ucrt64\share\qemu\edk2-i386-vars.fd'),(Join-Path $stage 'nvram.fd'),$false)
    $script:BraActiveResources=Resolve-BraResourceAllocation (Read-BraResourceSettings ($productRoot+'Application')) (Get-BraHostResources)
    $cpu=if ($CpuProfile -ceq 'core') {'host,enforce=on'} else {'qemu64,+pni,+ssse3,+sse4.1,+sse4.2,+popcnt,+cx16,+lahf-lm,enforce=on'}
    # Online jobs use outbound NAT, never a bridged NIC or a non-loopback SSH listener.
    $isolation=if ($NetworkProfile -ceq 'online') { 'off' } else { 'on' }
    $network='user,id=bra-net,restrict='+$isolation+',hostfwd=tcp:127.0.0.1:'+$port+'-:22'
    $scienceReadOnly=if($PackageBuild){'off'}else{'on'}
    # Windows AIO has 64 wait handles; disk queues must not scale with vCPU count.
    $arguments=@('-machine','q35,accel=whpx','-cpu',$cpu,'-smp',[string]$script:BraActiveResources.Cpus,'-m',[string]$script:BraActiveResources.MemoryMiB,'-global','virtio-blk-pci.num-queues=1','-nodefaults','-display','none','-monitor','none','-qmp','stdio',
        '-serial',('file:'+(Join-Path $stage 'serial.log')),'-netdev',$network,'-device','virtio-net-pci,netdev=bra-net,romfile=',
        '-L',(Join-Path $hostRoot 'ucrt64\share\qemu'),'-smbios','type=1,serial=ds=nocloud',
        '-drive',('if=pflash,format=raw,readonly=on,file='+(Join-Path $hostRoot 'ucrt64\share\qemu\edk2-x86_64-code.fd')),
        '-drive',('if=pflash,format=raw,file='+(Join-Path $stage 'nvram.fd').Replace(',',',,')),
        '-drive',('if=virtio,format=qcow2,file='+(Join-Path $stage 'candidate.qcow2').Replace(',',',,')),
        '-drive',('if=virtio,format=raw,readonly=on,file='+(Join-Path $stage 'seed.iso').Replace(',',',,')),
        '-drive',('if=none,id=bra-science,format=qcow2,readonly='+$scienceReadOnly+',file='+$science),'-device','virtio-blk-pci,drive=bra-science,serial=bra-science')
    if($componentInfo){$arguments+=@('-drive',('if=none,id=bra-rseqtu,format=qcow2,readonly=on,file='+$componentInfo.Image),'-device','virtio-blk-pci,drive=bra-rseqtu,serial=bra-rseqtu')}
    $info=New-Object Diagnostics.ProcessStartInfo
    $info.FileName=Join-Path $bin 'qemu-system-x86_64.exe';$info.WorkingDirectory=$bin
    $info.Arguments=($arguments | ForEach-Object { ConvertTo-BraNativeArgument $_ }) -join ' '
    $info.UseShellExecute=$false;$info.CreateNoWindow=$true
    $info.RedirectStandardInput=$true;$info.RedirectStandardOutput=$true;$info.RedirectStandardError=$true
    $info.StandardOutputEncoding=$utf8;$info.StandardErrorEncoding=$utf8
    $info.EnvironmentVariables['TEMP']=Join-Path $stage 'tmp';$info.EnvironmentVariables['TMP']=Join-Path $stage 'tmp'
    $process=New-Object Diagnostics.Process;$process.StartInfo=$info
    $runtime=[pscustomobject]@{Stage=$stage;Session=$session;Process=$process;Qmp=$null;Errors=$null;Cpu=$cpu;Science=$scienceInfo.image_sha256;Base=$baseInfo.sha256;Stopped=$false;Started=$false;Lease=$lease;Resources=$script:BraActiveResources;NetworkProfile=$NetworkProfile;Component=$componentInfo;PackageBuild=$packageBuildInfo;PackageBaseSha=$originalScienceSha}
    Save-BraRuntimeState $stage @{running=$true;development_only=$script:BraNativeDevelopment;phase='Starting';science_sha256=$runtime.Science;base_sha256=$runtime.Base;cpu=$cpu;network_profile=$NetworkProfile} $componentInfo
    try {
        if($AssertContinue){& $AssertContinue}
        if (-not $process.Start()) { throw 'WHPX runtime failed to launch' }
        $runtime.Started=$true
        Save-BraRuntimeState $stage @{schema=1;instance=$id;sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;state_root=(Get-BraNativeStateRoot);vm_pid=$process.Id;vm_started_ticks=$process.StartTime.ToUniversalTime().Ticks;kind=$(if($PackageBuild){'package-build'}else{'job'})}
        [IO.File]::Move((Join-Path $stage 'live-state.json'),(Join-Path $stage 'runtime-owner.json'))
        $runtime.Errors=$process.StandardError.ReadToEndAsync()
        $runtime.Qmp=New-Object BraNative.Qmp -ArgumentList $process
        Send-BraRuntimeQmp $runtime qmp_capabilities | Out-Null
        Save-BraRuntimeState $stage @{running=$true;pid=$process.Id;started_utc=$process.StartTime.ToUniversalTime().ToString('o');development_only=$script:BraNativeDevelopment;phase='Enrolling';science_sha256=$runtime.Science;base_sha256=$runtime.Base;cpu=$cpu;network_profile=$NetworkProfile} $componentInfo
        $clock=[Diagnostics.Stopwatch]::StartNew();$pinned=$false
        while ($clock.ElapsedMilliseconds -lt 180000) {
            if($AssertContinue){& $AssertContinue}
            if ($process.HasExited) { throw 'Owned WHPX guest exited; retained stderr explains the failure' }
            $serial=Join-Path $stage 'serial.log'
            if ([IO.File]::Exists($serial)) {
                # Serial writes may arrive in fragments; trust only a completed enrollment line.
                $matches=[regex]::Matches((Read-BraRuntimeSerial $serial),'(?m)^BRA_HOST_KEY (ssh-ed25519 [A-Za-z0-9+/=]+)(?:[ \t][^\r\n]*)?\r?\n')
                $keys=@($matches | ForEach-Object { $_.Groups[1].Value } | Select-Object -Unique)
                if ($keys.Count -gt 1) { throw 'Conflicting trusted serial host identities' }
                if ($keys.Count -eq 1) {
                    $decoded=[Convert]::FromBase64String(($keys[0] -split ' ')[1])
                    if ($decoded.Length -ne 51 -or [Text.Encoding]::ASCII.GetString($decoded,4,11) -cne 'ssh-ed25519') { throw 'Invalid trusted serial host key' }
                    [IO.File]::WriteAllText((Join-Path $stage 'known_hosts'),('[127.0.0.1]:'+$port+' '+$keys[0]+"`n"),$utf8)
                    $pinned=$true;break
                }
            }
            [Threading.Thread]::Sleep(200)
        }
        if (-not $pinned) { throw '180-second trusted enrollment expired' }
        $writeProbe=if($PackageBuild){'test -w /home/bra/bra-build/envs'}else{'test ! -w /home/bra/bra-build/envs'}
        $probe=Invoke-BraRuntimeScript -Session $session -Script ("test -f /var/lib/bra/schema-ok && "+$writeProbe+" && test -w /home/bra/work`n") -AssertContinue $AssertContinue
        if ($probe.ExitCode -ne 0) { throw 'Fresh unprivileged runtime readiness failed' }
        if($componentInfo){
            $prefix=$componentInfo.Prefix
            $script="set -e`ntest -f $prefix/env/bin/Rscript`ntest -f $prefix/public-manifest.json`ntest ! -w $prefix/env/bin/Rscript`nfindmnt -rn -o OPTIONS -M $prefix | grep -qE '(^|,)ro(,|$)'`nfindmnt -rn -o LABEL -M $prefix | grep -Fx BRA_RSEQTU_DEV`n"
            $componentProbe=Invoke-BraRuntimeScript -Session $session -Script $script -AssertContinue $AssertContinue
            if($componentProbe.ExitCode -ne 0){throw 'MISSING_BUNDLED_COMPONENT: rSeqTU image was not mounted read-only'}
        }
        Save-BraRuntimeState $stage @{running=$true;pid=$process.Id;development_only=$script:BraNativeDevelopment;phase='Ready';science_sha256=$runtime.Science;base_sha256=$runtime.Base;cpu=$cpu;ssh_port=$port;network_profile=$NetworkProfile} $componentInfo
        return $runtime
    } catch {
        $startupError=$_
        Stop-BraNativeRuntimeWorker $runtime | Out-Null
        if($startupError.Exception -is [OperationCanceledException]){throw $startupError}
        throw (Get-BraNativeStartupMessage $stage $startupError.Exception.Message)
    }
    } catch { if($componentInfo){$componentInfo.Lease.Dispose()};$lease.Dispose();throw }
}

function Stop-BraNativeRuntimeWorker([object]$Runtime,[switch]$DiscardScratch) {
    if ($Runtime.Stopped) { return $true }
    $component=if($Runtime.PSObject.Properties['Component']){$Runtime.Component}else{$null}
    $clean=$false
    try {
        if (-not $Runtime.Started) { $clean=$true }
        elseif (-not $Runtime.Process.HasExited) {
            if ($null -ne $Runtime.Qmp) { Send-BraRuntimeQmp $Runtime system_powerdown | Out-Null }
            if (-not $Runtime.Process.WaitForExit(45000)) { $Runtime.Process.Kill();$Runtime.Process.WaitForExit() }
            else { $clean=$Runtime.Process.ExitCode -eq 0 }
        } else { $clean=$Runtime.Process.ExitCode -eq 0 }
    } catch { if ($Runtime.Started -and -not $Runtime.Process.HasExited) { $Runtime.Process.Kill();$Runtime.Process.WaitForExit() } }
    finally {
        if ($null -ne $Runtime.Errors) { [IO.File]::WriteAllText((Join-Path $Runtime.Stage 'stderr.log'),$Runtime.Errors.Result,(New-Object Text.UTF8Encoding($false))) }
        if ($null -ne $Runtime.Qmp) { $Runtime.Qmp.Dispose() }
        $Runtime.Process.Dispose();$Runtime.Stopped=$true
        try { Save-BraRuntimeState $Runtime.Stage @{running=$false;shutdown_clean=$clean;development_only=$script:BraNativeDevelopment;science_sha256=$Runtime.Science;base_sha256=$Runtime.Base;cpu=$Runtime.Cpu;network_profile=$Runtime.NetworkProfile} $component }
        finally { if($Runtime.PSObject.Properties['Component'] -and $Runtime.Component){$Runtime.Component.Lease.Dispose()};$Runtime.Lease.Dispose() }
    }
    if($DiscardScratch -and $clean){[void](Remove-BraNativeRuntimeScratch $Runtime.Stage -PackageBuild)}
    return $clean
}
