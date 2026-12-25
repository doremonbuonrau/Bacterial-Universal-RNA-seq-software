Set-StrictMode -Version Latest

function Get-BraHostResources {
    Add-Type -AssemblyName Microsoft.VisualBasic
    $info=New-Object Microsoft.VisualBasic.Devices.ComputerInfo
    return [pscustomobject]@{CpuCount=[Environment]::ProcessorCount;TotalMiB=[long][Math]::Floor($info.TotalPhysicalMemory/1MB);AvailableMiB=[long][Math]::Floor($info.AvailablePhysicalMemory/1MB)}
}

function Resolve-BraResourceAllocation($Settings,$HostInfo) {
    if($HostInfo.CpuCount -lt 1 -or $HostInfo.TotalMiB -lt 1 -or $HostInfo.AvailableMiB -lt 0){throw 'Cannot determine available CPU and RAM.'}
    $reserveMiB=[long][Math]::Max(2048,[Math]::Ceiling($HostInfo.TotalMiB/4))
    $maxMiB=[long]([Math]::Floor([Math]::Min($HostInfo.TotalMiB-$reserveMiB,$HostInfo.AvailableMiB-$reserveMiB)/256)*256)
    $maxCpu=[int][Math]::Max(1,$HostInfo.CpuCount-1)
    if($maxMiB -lt 2048){throw 'Not enough free RAM to start safely while reserving memory for Windows. Close other memory-intensive programs and try again.'}
    if($Settings.mode -ceq 'Automatic') {
        $cpus=[int][Math]::Max(1,$HostInfo.CpuCount-[Math]::Ceiling($HostInfo.CpuCount/4))
        $memoryMiB=$maxMiB
    } elseif($Settings.mode -ceq 'Custom') {
        $cpus=0;$memoryMiB=0L
        if(-not [int]::TryParse([string]$Settings.cpus,[ref]$cpus) -or -not [long]::TryParse([string]$Settings.memory_mib,[ref]$memoryMiB) -or $cpus -lt 1 -or $cpus -gt $maxCpu -or $memoryMiB -lt 2048 -or $memoryMiB -gt $maxMiB){throw "Choose 1 to $maxCpu CPUs and 2 to $([Math]::Floor($maxMiB/1024)) GiB RAM. These limits leave memory and CPU capacity for Windows."}
    } else {throw 'Unknown CPU and RAM allocation mode.'}
    return [pscustomobject]@{Mode=$Settings.mode;Cpus=$cpus;MemoryMiB=$memoryMiB;WindowsReserveMiB=$reserveMiB}
}

function Assert-BraResourcePath([string]$Path) {
    $current=[IO.Path]::GetFullPath($Path)
    while($current){
        try{$attributes=[IO.File]::GetAttributes($current)}
        catch [IO.FileNotFoundException]{$attributes=0}
        catch [IO.DirectoryNotFoundException]{$attributes=0}
        if($attributes -band [IO.FileAttributes]::ReparsePoint){throw 'Linked resource-settings paths are not supported.'}
        $current=[IO.Path]::GetDirectoryName($current)
    }
}

function Get-BraUserDataRoot([string]$SuiteRoot) {
    $product=Split-Path -Parent $SuiteRoot
    if([IO.Path]::GetFileName($product) -ieq 'Software Core'){return (Join-Path (Split-Path -Parent $product) 'User Data')}
    return $product
}

function Get-BraResourceSettingsPath([string]$SuiteRoot) {
    return Join-Path (Get-BraUserDataRoot $SuiteRoot) 'RuntimeData/runtime-resources.json'
}

function Read-BraResourceSettings([string]$SuiteRoot) {
    $path=Get-BraResourceSettingsPath $SuiteRoot;Assert-BraResourcePath $path
    if(-not [IO.File]::Exists($path)){return [pscustomobject]@{schema=1;mode='Automatic';cpus=0;memory_mib=0}}
    if(([IO.FileInfo]$path).Length -gt 8192){throw 'Resource settings exceed the supported size.'}
    $settings=[IO.File]::ReadAllText($path)|ConvertFrom-Json
    if($settings.schema -ne 1 -or $settings.mode -cnotin @('Automatic','Custom')){throw 'Invalid CPU and RAM settings. Open CPU and RAM to save valid settings.'}
    return $settings
}

function Write-BraResourceSettings([string]$SuiteRoot,$Settings) {
    [void](Resolve-BraResourceAllocation $Settings (Get-BraHostResources))
    $path=Get-BraResourceSettingsPath $SuiteRoot;Assert-BraResourcePath $path
    [void][IO.Directory]::CreateDirectory((Split-Path -Parent $path))
    $temporary=$path+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
    try {
        [IO.File]::WriteAllText($temporary,($Settings|ConvertTo-Json -Compress),[Text.UTF8Encoding]::new($false))
        if([IO.File]::Exists($path)){[IO.File]::Replace($temporary,$path,[NullString]::Value)}else{[IO.File]::Move($temporary,$path)}
    } finally {if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
}

function ConvertTo-BraWslResourceConfig([string]$Text,$Allocation) {
    $originalNewline=if($Text.Contains("`r`n")){"`r`n"}else{"`n"}
    $Text=$Text.Replace("`r`n","`n");$newline="`n"
    $sections=[regex]::Matches($Text,'(?im)^\s*\[wsl2\]\s*\r?$')
    if($sections.Count -gt 1){throw 'Multiple [wsl2] sections found. Consolidate them before changing CPU and RAM limits.'}
    if($sections.Count -eq 0){$Text=$Text.TrimEnd()+$newline+'[wsl2]'+$newline;$sections=[regex]::Matches($Text,'(?im)^\s*\[wsl2\]\s*\r?$')}
    $start=$sections[0].Index+$sections[0].Length
    $next=[regex]::Match($Text.Substring($start),'(?m)^\s*\[')
    $end=if($next.Success){$start+$next.Index}else{$Text.Length}
    $section=$Text.Substring($start,$end-$start)
    foreach($key in @('memory','processors')) {
        $pattern='(?im)^[ \t]*'+$key+'[ \t]*=.*\r?$'
        if([regex]::Matches($section,$pattern).Count -gt 1){throw "Duplicate WSL $key setting found."}
        $value=if($key -ceq 'memory'){[string]$Allocation.MemoryMiB+'MB'}else{[string]$Allocation.Cpus}
        $line=$key+'='+$value
        if([regex]::IsMatch($section,$pattern)){$section=[regex]::Replace($section,$pattern,$line)}else{$section=$section.TrimEnd()+$newline+$line+$newline}
    }
    $section=[regex]::Replace($section,'(?im)^[ \t]*# Bacterial RNA Analysis resources: (Automatic|Custom)[ \t]*\r?\n?','')
    $section=$newline+'# Bacterial RNA Analysis resources: '+$Allocation.Mode+$newline+$section.TrimStart([char[]]"`r`n")
    return ($Text.Substring(0,$start)+$section.TrimEnd()+$newline+$Text.Substring($end)).Replace("`n",$originalNewline)
}

function Get-BraWslResourceAllocation([string]$Text,[string]$Mode) {
    if([regex]::Matches($Text,'(?im)^\s*\[wsl2\]\s*\r?$').Count -ne 1){return $null}
    $match=[regex]::Match($Text,'(?ims)^\s*\[wsl2\][ \t]*\r?\n(?<body>.*?)(?=^\s*\[|\z)')
    if(-not $match.Success){return $null}
    $body=$match.Groups['body'].Value
    foreach($key in @('memory','processors')){if([regex]::Matches($body,('(?im)^'+$key+'[ \t]*=')).Count -ne 1){return $null}}
    if(-not $body.Contains('# Bacterial RNA Analysis resources: '+$Mode)){return $null}
    $memory=[regex]::Match($body,'(?im)^memory[ \t]*=[ \t]*(\d+)(MB|GB)[ \t]*\r?$')
    $cpu=[regex]::Match($body,'(?im)^processors[ \t]*=[ \t]*(\d+)[ \t]*\r?$')
    if(-not $memory.Success -or -not $cpu.Success){return $null}
    $mib=[long]$memory.Groups[1].Value
    if($memory.Groups[2].Value -ieq 'GB'){$mib*=1024}
    return [pscustomobject]@{schema=1;mode='Custom';cpus=[int]$cpu.Groups[1].Value;memory_mib=$mib}
}

function Test-BraWslRunning {
    return @((Get-Process -Name 'vmmemWSL','vmmem' -ErrorAction SilentlyContinue)).Count -gt 0
}

function Get-BraWslResidentMemoryMiB {
    $bytes=0L
    foreach($process in @(Get-Process -Name 'vmmemWSL','vmmem' -ErrorAction SilentlyContinue)){$bytes+=$process.WorkingSet64}
    return [long][Math]::Floor($bytes/1MB)
}

function Initialize-BraWslResources([string]$SuiteRoot) {
    $path=Join-Path ([Environment]::GetFolderPath('UserProfile')) '.wslconfig';Assert-BraResourcePath $path
    $text=if([IO.File]::Exists($path)){[IO.File]::ReadAllText($path)}else{''}
    $settings=Read-BraResourceSettings $SuiteRoot
    $hostInfo=Get-BraHostResources
    if(Test-BraWslRunning) {
        $existing=Get-BraWslResourceAllocation $text $settings.mode
        if($existing -and ($settings.mode -ceq 'Automatic' -or ($existing.cpus -eq $settings.cpus -and $existing.memory_mib -eq $settings.memory_mib))) {
            # Add back resident VM RAM, while checking room for any further growth.
            $hostInfo.AvailableMiB=[Math]::Min($hostInfo.TotalMiB,$hostInfo.AvailableMiB+(Get-BraWslResidentMemoryMiB))
            $plan=Resolve-BraResourceAllocation $existing $hostInfo;$plan.Mode=$settings.mode
            return $plan
        }
        throw 'New CPU and RAM limits need WSL2 to stop first. Close WSL programs normally, wait for WSL to stop, then retry. Running work has not been stopped.'
    }
    $plan=Resolve-BraResourceAllocation $settings $hostInfo
    $updated=ConvertTo-BraWslResourceConfig $text $plan
    $temporary=$path+'.'+[Guid]::NewGuid().ToString('N')+'.tmp'
    try {
        [IO.File]::WriteAllText($temporary,$updated,[Text.UTF8Encoding]::new($false))
        if(Test-BraWslRunning){throw 'WSL started while preparing resource limits. Close WSL normally and retry.'}
        if([IO.File]::Exists($path)){
            if([IO.File]::ReadAllText($path) -cne $text){throw 'WSL settings changed concurrently; retry without overwriting those changes.'}
            $backup=$path+'.bra-before-resources'
            if(-not [IO.File]::Exists($backup)){Assert-BraResourcePath $backup;[IO.File]::Copy($path,$backup,$false)}
            [IO.File]::Replace($temporary,$path,[NullString]::Value)
        }else{[IO.File]::Move($temporary,$path)}
    } finally {if([IO.File]::Exists($temporary)){[IO.File]::Delete($temporary)}}
    return $plan
}

function Show-BraResourceDialog($Owner,[string]$SuiteRoot) {
    $settings=Read-BraResourceSettings $SuiteRoot;$hostInfo=Get-BraHostResources
    $dialog=New-Object Windows.Forms.Form
    $dialog.Text='CPU and RAM';$dialog.StartPosition='CenterParent';$dialog.FormBorderStyle='FixedDialog'
    $dialog.MaximizeBox=$false;$dialog.MinimizeBox=$false;$dialog.ClientSize=New-Object Drawing.Size(610,420)
    $dialog.Font=New-Object Drawing.Font('Segoe UI',10)
    $table=New-Object Windows.Forms.TableLayoutPanel
    $table.Dock='Fill';$table.Padding=New-Object Windows.Forms.Padding(20);$table.ColumnCount=2;$table.RowCount=7
    for($index=0;$index -lt 7;$index++){[void]$table.RowStyles.Add((New-Object Windows.Forms.RowStyle('AutoSize',0)))}
    [void]$table.ColumnStyles.Add((New-Object Windows.Forms.ColumnStyle('Percent',42)))
    [void]$table.ColumnStyles.Add((New-Object Windows.Forms.ColumnStyle('Percent',58)))
    $dialog.Controls.Add($table)
    $mode=New-Object Windows.Forms.ComboBox;$mode.DropDownStyle='DropDownList';$mode.Dock='Fill'
    [void]$mode.Items.AddRange(@('Automatic (recommended)','Custom'))
    $mode.SelectedIndex=if($settings.mode -ceq 'Custom'){1}else{0}
    $cpu=New-Object Windows.Forms.NumericUpDown;$cpu.Minimum=1;$cpu.Maximum=[Math]::Max(1,$hostInfo.CpuCount-1);$cpu.Dock='Fill'
    $ram=New-Object Windows.Forms.NumericUpDown;$ram.Minimum=2;$ram.Maximum=[Math]::Max(2,[Math]::Floor($hostInfo.TotalMiB/1024));$ram.Dock='Fill'
    if($settings.mode -ceq 'Custom'){$cpu.Value=[Math]::Max(1,[Math]::Min($cpu.Maximum,$settings.cpus));$ram.Value=[Math]::Max(2,[Math]::Min($ram.Maximum,$settings.memory_mib/1024))}
    else{$cpu.Value=[Math]::Max(1,[Math]::Floor($hostInfo.CpuCount*0.75));$ram.Value=[Math]::Max(2,[Math]::Floor($hostInfo.TotalMiB*0.5/1024))}
    $row=0
    foreach($pair in @(@('Allocation',$mode),@('CPU logical processors',$cpu),@('RAM (GiB)',$ram))){
        $label=New-Object Windows.Forms.Label;$label.Text=$pair[0];$label.AutoSize=$true;$label.Padding=New-Object Windows.Forms.Padding(0,5,0,8)
        $table.Controls.Add($label,0,$row);$table.Controls.Add($pair[1],1,$row);$row++
    }
    $preview=New-Object Windows.Forms.Label;$preview.AutoSize=$true;$preview.MaximumSize=New-Object Drawing.Size(560,0)
    $table.Controls.Add($preview,0,3);$table.SetColumnSpan($preview,2)
    $note=New-Object Windows.Forms.Label;$note.AutoSize=$true;$note.MaximumSize=New-Object Drawing.Size(560,0)
    $note.Text='Automatic reserves at least 25% of CPU capacity and RAM, with at least 2 GiB free for Windows. Custom limits also keep Windows headroom. Limits are applied to future jobs; analysis settings are preserved.'
    $table.Controls.Add($note,0,4);$table.SetColumnSpan($note,2)
    $wslNote=New-Object Windows.Forms.Label;$wslNote.AutoSize=$true;$wslNote.MaximumSize=New-Object Drawing.Size(560,0)
    $wslNote.Text='WSL2 limits apply to all WSL2 distributions. They are updated before the next WSL launch, after WSL has stopped. Unrelated WSL settings are preserved. Running work is never stopped by this dialog.'
    $table.Controls.Add($wslNote,0,5);$table.SetColumnSpan($wslNote,2)
    $buttons=New-Object Windows.Forms.FlowLayoutPanel;$buttons.AutoSize=$true;$buttons.FlowDirection='RightToLeft';$buttons.Dock='Fill'
    $save=New-Object Windows.Forms.Button;$save.Text='Save';$save.AutoSize=$true
    $cancel=New-Object Windows.Forms.Button;$cancel.Text='Cancel';$cancel.AutoSize=$true;$cancel.DialogResult='Cancel'
    $buttons.Controls.AddRange(@($save,$cancel));$table.Controls.Add($buttons,0,6);$table.SetColumnSpan($buttons,2)
    $refresh={
        $custom=$mode.SelectedIndex -eq 1;$cpu.Enabled=$custom;$ram.Enabled=$custom
        try{
            $choice=[pscustomobject]@{mode=$(if($custom){'Custom'}else{'Automatic'});cpus=[int]$cpu.Value;memory_mib=[long]$ram.Value*1024}
            $plan=Resolve-BraResourceAllocation $choice (Get-BraHostResources)
            $preview.Text=('Currently available allocation: {0} CPUs and {1:N2} GiB RAM.' -f $plan.Cpus,($plan.MemoryMiB/1024));$save.Enabled=$true
        }catch{$preview.Text=$_.Exception.Message;$save.Enabled=$false}
    }.GetNewClosure()
    $mode.Add_SelectedIndexChanged($refresh);$cpu.Add_ValueChanged($refresh);$ram.Add_ValueChanged($refresh)
    $save.Add_Click({
        try{
            $choice=[pscustomobject]@{schema=1;mode=$(if($mode.SelectedIndex -eq 1){'Custom'}else{'Automatic'});cpus=[int]$cpu.Value;memory_mib=[long]$ram.Value*1024}
            Write-BraResourceSettings $SuiteRoot $choice;$dialog.DialogResult='OK';$dialog.Close()
        }catch{[void][Windows.Forms.MessageBox]::Show($dialog,$_.Exception.Message,'CPU and RAM')}
    }.GetNewClosure())
    $dialog.AcceptButton=$save;$dialog.CancelButton=$cancel
    & $refresh
    try{[void]$dialog.ShowDialog($Owner)}finally{$dialog.Dispose()}
}
