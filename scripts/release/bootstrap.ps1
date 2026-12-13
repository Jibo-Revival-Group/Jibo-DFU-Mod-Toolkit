[CmdletBinding()]
param([string]$PayloadRoot = $PSScriptRoot, [string]$Distro, [switch]$SelfCheck, [switch]$ShowConsole)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$launcherExitCode = 1

function Get-ToolkitGuiWindowState([string]$Token) {
    if (-not ('ToolkitWindowProbe' -as [type])) { Add-Type -TypeDefinition $script:ToolkitWindowProbeSource }
    return [ToolkitWindowProbe]::State($Token)
}

function Confirm-Setup([string]$Question) {
    $script:ToolkitQuestionAnswer = $null
    $timer = [Diagnostics.Stopwatch]::StartNew()
    Write-ToolkitLog 'question-start' @{ step=$script:ToolkitStep; question=$Question }
    try {
        $answer = Show-ToolkitQuestion $Question
        $choice = if ($script:ToolkitQuestionAnswer) { $script:ToolkitQuestionAnswer } elseif ($answer) { 'yes' } else { 'no' }
        Write-ToolkitLog 'question-end' @{ step=$script:ToolkitStep; question=$Question; answer=$choice; duration_seconds=[Math]::Round($timer.Elapsed.TotalSeconds,3); approved=[bool]$answer }
        return $answer
    } finally {
        if ($script:ToolkitQuestionAnswer -ne 'closed') { Update-ToolkitSetup $script:ToolkitStep 'Continuing setup. You will be warned if this step stalls.' }
    }
}
function Invoke-ApprovedAdmin([string]$File, [string]$Arguments, [switch]$AllowRestart) {
    $p = Invoke-ToolkitElevated -File $File -Arguments $Arguments -TimeoutSeconds 900 -AllowWait
    if ($null -eq $p.ExitCode) { throw 'Windows setup did not report an exit code. Reopen the toolkit after checking Windows setup.' }
    if ($p.ExitCode -ne 0 -and -not ($AllowRestart -and $p.ExitCode -eq 3010)) {
        $failure = New-Object Exception "Setup exited with code $($p.ExitCode). Restart this app after any requested reboot."
        $failure.Data['ToolkitExitCode'] = $p.ExitCode
        throw $failure
    }
    if ($AllowRestart) { return [int]$p.ExitCode }
}
function Native([string[]]$Arguments, [double]$TimeoutSeconds = 0, [switch]$WatchWslSetup) {
    $policy = if ($script:ToolkitPolicy) { $script:ToolkitPolicy } else { Get-ToolkitStepPolicy 'Starting Linux' }
    if ($TimeoutSeconds -le 0) { $TimeoutSeconds = $policy.Seconds }
    $result = Invoke-ToolkitNative -File "$env:SystemRoot\System32\wsl.exe" -Arguments $Arguments -TimeoutSeconds $TimeoutSeconds -AllowWait:$policy.AllowWait -WatchWslSetup:$WatchWslSetup
    if ($result.WslSetupRequired -or $result.ExitCode -ne 0) {
        $message = "WSL failed: $($result.StartError)`n$($result.Output -join "`n")"
        if ($message -match '\bHCS_E_HYPERV_NOT_INSTALLED\b') {
            $message += ' WSL could not start its virtual machine. Check Virtual Machine Platform, firmware virtualization and Windows hypervisor configuration; this code alone does not identify which prerequisite is unavailable. Restart Windows after approved prerequisite changes, then reopen the toolkit. Removing an existing Linux is not a prerequisite fix.'
        }
        $failure = New-Object Exception $message
        $failure.Data['ToolkitExitCode'] = $result.ExitCode
        $failure.Data['ToolkitStartError'] = $result.StartError
        if ($result.WslSetupRequired) {
            $failure.Data['ToolkitWslSetupRequired'] = $true
            $advice = ($result.Output -join ' ') -replace "`0", ''
            # A runtime explicitly requesting --update is not a fresh install.
            $failure.Data['ToolkitWslUpdateRequired'] = ($advice -match '(?i)\bwsl\.exe[ \t]+--update(?=$|[\s''",;:)]|\.(?:\s|$))' -and $advice -notmatch '(?i)\bwsl\.exe[ \t]+--install(?=$|[\s''",;:)]|\.(?:\s|$))')
        }
        if ($result.TimedOut) { $failure.Data['ToolkitStall'] = $true }
        throw $failure
    }
    # Data and diagnostics travel on separate pipes. Keep compatibility with
    # older injected capture adapters that expose only combined Output.
    $data = if ($result.PSObject.Properties['Stdout']) { $result.Stdout } else { $result.Output }
    $text = (($data | ForEach-Object { $_.ToString() -replace "`0", '' }) -join "`n").Trim()
    # The same envelope can prefix later id/HOME/wslpath reads as well as
    # readiness. Normalize at their shared data boundary, never scan for a
    # convenient valid value among unknown or conflicting records.
    if ($Arguments -contains '--exec') { return (ConvertFrom-DistributionStdout $text) }
    return $text
}
function ConvertTo-NativeArgumentLine([string[]]$Arguments) {
    # Start-Process joins arrays on Windows. Quote for the native argv parser,
    # not PowerShell; preserve spaces, embedded quotes and trailing backslashes.
    return (($Arguments | ForEach-Object {
        '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
    }) -join ' ')
}
function Test-WslDistributionName([string]$Name) {
    # WSL's own rule for registered names. wsl.exe reads its options with a plain
    # whitespace split, so names outside this set could not be passed safely.
    return ($Name -cmatch '^[A-Za-z0-9._-]{1,256}$')
}
function Get-WslRootArgumentLine([string]$Name, [string[]]$Command) {
    # wsl.exe parses options before --exec itself, splitting on spaces/tabs with no
    # quote handling: a quoted "--distribution" is not an option, and the whole line
    # then runs through the distro's shell. Options stay bare; only the command after
    # --exec is quoted, because wsl.exe passes that part through CommandLineToArgvW.
    if (-not (Test-WslDistributionName $Name)) { throw 'Invalid WSL distribution name.' }
    return ('--distribution {0} --user root --exec {1}' -f $Name, (ConvertTo-NativeArgumentLine $Command))
}
function Start-WslUsbAccess([string]$Name, [string]$User, [string]$Uid, [string]$Gid, [string]$Helper, [string]$Session) {
    if ($Uid -notmatch '^[1-9][0-9]*$' -or $Gid -notmatch '^[0-9]+$') { throw 'USB access requires a non-root Linux user.' }
    if (-not (Test-WslDistributionName $Name)) { throw 'Invalid WSL distribution name.' }
    # Root inside the user's own WSL distribution is available to wsl.exe without
    # Windows elevation or a Linux password. An elevated wsl.exe would also be a
    # different session that cannot see this user's distributions on some systems.
    Write-Host 'Setting up Jibo USB access inside WSL (no password needed). The GUI will remain your normal Linux user.'
    Native -Arguments @('--distribution', $Name, '--user', 'root', '--exec', 'bash', $Helper, $Uid, $Gid, 'once') | Out-Null
    Native -Arguments @('--distribution', $Name, '--user', $User, '--exec', 'touch', '--', $Session) | Out-Null
    $wsl = "$env:SystemRoot\System32\wsl.exe"
    $line = Get-WslRootArgumentLine -Name $Name -Command @('bash', $Helper, $Uid, $Gid, $Session)
    $process = Start-ToolkitProcess -FilePath $wsl -ArgumentList $line
    # Cache the handle before waiting: Windows PowerShell can otherwise report
    # a null ExitCode for -NoNewWindow processes (PowerShell/PowerShell #5421).
    $null = $process.Handle
    return $process
}
function Install-PrivateDistribution([string]$Root) {
    $name = 'Jibo-DFU-Toolkit'
    $url = 'https://releases.ubuntu.com/jammy/ubuntu-22.04.5-wsl-amd64.wsl'
    $sha256 = '4499c4fe257f2fc83145b429ce211a0a43fd590e70d6261ede616210947d9f8f'
    $bytes = 360684292
    $provision = Join-Path $Root 'wsl-provision.sh'
    if (-not (Test-Path $provision)) { throw 'Embedded Linux setup helper is missing.' }
    if (-not $env:LOCALAPPDATA) { throw 'Windows local application-data directory is unavailable.' }
    $base = Join-Path $env:LOCALAPPDATA $name
    $install = Join-Path $base 'wsl'
    # Never overwrite a previous Linux filesystem, including an unregistered one.
    if (Test-Path $install) { throw "Private Linux storage already exists at $install. Move it aside only if you no longer need its Linux files, then reopen the toolkit." }
    New-Item -ItemType Directory -Force -Path $base | Out-Null
    $download = Join-Path $base ('ubuntu-' + [guid]::NewGuid().ToString('N') + '.wsl')
    $imported = $false
    try {
        Set-ToolkitStep 'Downloading Ubuntu'
        Write-Host 'Downloading the official Ubuntu 22.04 image for the private toolkit Linux...'
        [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
        Receive-ToolkitDownload -Uri $url -OutFile $download -ExpectedBytes $bytes
        if ((Get-Item -LiteralPath $download).Length -ne $bytes) { throw 'Ubuntu image size mismatch. Nothing was registered.' }
        Set-ToolkitStep 'Checking the Ubuntu image'
        if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ine $sha256) { throw 'Ubuntu image checksum mismatch. Nothing was registered.' }
        Set-ToolkitStep "Installing the toolkit's Linux"
        Write-Host 'Verified Ubuntu image. Setting up the private Linux (no account or password prompts)...'
        # Microsoft's --import deliberately sets NO_OOBE. It works with this gzip
        # tar image and avoids the newer --install --from-file first-run wizard.
        # Registration belongs to this Windows user; never elevate wsl.exe here.
        Native -Arguments @('--import', $name, $install, $download, '--version', '2') | Out-Host
        $imported = $true
        $linuxProvision = Native -Arguments @('--distribution', $name, '--user', 'root', '--exec', 'wslpath', '-u', '--', $provision)
        Set-ToolkitStep 'Preparing Linux'
        Native -Arguments @('--distribution', $name, '--user', 'root', '--exec', 'bash', $linuxProvision) | Out-Host
        Native -Arguments @('--terminate', $name) | Out-Null
        Set-ToolkitStep 'Starting Linux'
        if ((Native -Arguments @('--distribution', $name, '--exec', 'id', '-un')) -cne 'jibo') { throw 'Private Linux did not start as the toolkit user.' }
        if (-not (Get-DistributionRuntime $name -RequireUbuntu)) {
            if ($script:ToolkitReadinessFailure) { throw $script:ToolkitReadinessFailure }
            throw 'Private Linux compatibility check failed.'
        }
        Write-Host 'Private Linux is ready. Future launches need no setup download.'
        return $name
    } catch {
        $failureCode = if ($_.Exception.Data['ToolkitExitCode']) { [int]$_.Exception.Data['ToolkitExitCode'] } else { 1 }
        Complete-ToolkitStep -Result failed -ExitCode $failureCode -ErrorText $_.Exception.Message
        # Only a distro successfully imported by THIS attempt may be removed.
        # Never unregister an existing distro or one whose import failed/conflicted.
        if ($imported) {
            try { Native -Arguments @('--unregister', $name) -TimeoutSeconds 30 | Out-Null }
            catch { Write-Warning 'Could not remove the failed private Linux. Run: wsl --unregister Jibo-DFU-Toolkit' }
        }
        throw
    } finally {
        if (Test-Path $download) { Remove-Item -LiteralPath $download -Force }
    }
}
function Get-WslDisplayDetail([string]$Name, [string]$User, [string]$Target) {
    # Read-only: mode of the current weston session, how many sessions the log
    # holds, and whether this session's shared-memory probe hit EIO.
    $result = Invoke-ToolkitNative -File "$env:SystemRoot\System32\wsl.exe" -Arguments @('--distribution', $Name, '--user', $User, '--exec', 'bash', "$Target/wsl-user-launch.sh", 'display-detail') -TimeoutSeconds 10
    $text = ($result.Output -join "`n").Trim()
    if ($result.ExitCode -ne 0 -or $text -notmatch '^mode=(missing|starting|copy|shared) sessions=([0-9]+) eio=([01])$') { return $null }
    return [pscustomobject]@{ Mode=$Matches[1]; Sessions=[int]$Matches[2]; Eio=($Matches[3] -eq '1') }
}
function Repair-ToolkitDisplay([string]$Name, [string]$User, [string]$Target, [double]$WaitSeconds = 30) {
    # Known WSL bug (microsoft/openvmm#4274, microsoft/wslg#1456): after a distro
    # session ends, the next weston's startup shared-memory probe is the share's
    # first create, gets FUSE node 1 and fails with EIO, so weston stays in copy
    # mode, which renders nothing on WSLg 1.0.73. The second create works, so a
    # restarted weston comes up shared. WSLGd restarts weston when it exits
    # (WSLGd/ProcessMonitor.cpp). The WSLg README says "Every WSL 2 user distro is
    # paired with its own instance of the system distro", in its own PID
    # namespace: pkill in THIS distro's system distro reaches only the toolkit's
    # own display, which has no window open yet. Never any other distro, never
    # --shutdown/--terminate, never a process in a user distro. pkill sends
    # SIGTERM; weston exits cleanly and removes its X socket (weston-mirror
    # compositor/main.c, xwayland/launcher.c), so no umount is needed.
    if ($Name -cne 'Jibo-DFU-Toolkit') { throw 'Display repair is only allowed for the toolkit''s private Linux.' }
    # Bounded: 10 s detail + 15 s restart + $WaitSeconds polling (+ one 10 s poll),
    # inside this step's 75-second limit (console.ps1). Then refuse visibly.
    Set-ToolkitStep 'Fixing a Windows display problem'
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $before = Get-WslDisplayDetail -Name $Name -User $User -Target $Target
    Write-ToolkitLog 'display-repair-start' @{ distro=$Name; mode=$(if ($before) { $before.Mode } else { 'unknown' }); sessions=$(if ($before) { $before.Sessions } else { -1 }); shared_memory_eio=$(if ($before) { $before.Eio } else { $null }) }
    $result = 'detail-unavailable'; $after = $null
    if ($before) {
        $restart = Invoke-ToolkitNative -File "$env:SystemRoot\System32\wsl.exe" -Arguments @('--distribution', $Name, '--system', '--user', 'root', '--exec', 'pkill', '-x', 'weston') -TimeoutSeconds 15
        Write-ToolkitLog 'display-repair-command' @{ exit_code=$restart.ExitCode; timed_out=[bool]$restart.TimedOut }
        $result = 'command-failed'
        if ($restart.ExitCode -eq 0) {
            $result = 'timeout'
            $wait = [Diagnostics.Stopwatch]::StartNew()
            while ($true) {
                Start-Sleep -Milliseconds 500
                $after = Get-WslDisplayDetail -Name $Name -User $User -Target $Target
                if ($after -and $after.Sessions -gt $before.Sessions -and $after.Mode -eq 'shared') { $result = 'ok'; break }
                if ($after -and $after.Sessions -gt $before.Sessions -and $after.Mode -eq 'copy') { $result = 'still-copy'; break }
                if ($wait.Elapsed.TotalSeconds -ge $WaitSeconds) { break }
            }
        }
    }
    Write-ToolkitLog 'display-repair-end' @{ distro=$Name; result=$result; mode=$(if ($after) { $after.Mode } else { 'unknown' }); sessions=$(if ($after) { $after.Sessions } else { -1 }); shared_memory_eio=$(if ($after) { $after.Eio } else { $null }); duration_seconds=[Math]::Round($timer.Elapsed.TotalSeconds,3) }
    if ($result -ne 'ok') { return $false }
    Set-ToolkitStep 'Opening the toolkit'
    return $true
}
function Invoke-WslGui([string]$Name, [string]$User, [string]$Target, [string]$Session, $Permissions, $Monitor, [switch]$ShowConsole, [double]$ReadyTimeoutSeconds = 120, [double]$DisplayRepairWaitSeconds = 30) {
    # Supervise readiness and USB support without ever allocating a console.
    if (-not (Test-WslDistributionName $Name) -or $User -notmatch '^[^\s"]+$') { throw 'Invalid WSL GUI identity.' }
    $run = Join-Path ([IO.Path]::GetTempPath()) ('jibo-dfu-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $run | Out-Null
    $setupStopped = $false
    $supportFailed = $false
    $gui = $null
    $guiStarted = [DateTime]::UtcNow
    $guiTimer = [Diagnostics.Stopwatch]::StartNew()
    try {
        # The mapped Linux marker cannot establish Windows visibility. Copy mode
        # renders nothing, so never start the GUI in it. For the toolkit's own
        # private Linux, first restart only that Linux's display once
        # (Repair-ToolkitDisplay explains why that scope is safe). A distro the
        # user chose is shared with their other apps: refuse without touching it.
        $display = Invoke-ToolkitNative -File "$env:SystemRoot\System32\wsl.exe" -Arguments @('--distribution', $Name, '--user', $User, '--exec', 'bash', "$Target/wsl-user-launch.sh", 'display-mode') -TimeoutSeconds 10
        $displayMode = ($display.Output -join "`n").Trim()
        Write-ToolkitLog 'display-mode' @{ mode=$displayMode; exit_code=$display.ExitCode }
        if ($display.ExitCode -eq 0 -and $displayMode -eq 'copy') {
            if ($Name -cne 'Jibo-DFU-Toolkit') {
                throw 'Windows display is not ready (WARN:COPY MODE). The toolkit window was not opened. Save your other Linux work, run wsl --shutdown in PowerShell (this closes all Linux apps), then open the toolkit again. Restart Windows if it still happens.'
            }
            if ($DisplayRepairWaitSeconds -le 0) { $DisplayRepairWaitSeconds = 30 }
            if (-not (Repair-ToolkitDisplay -Name $Name -User $User -Target $Target -WaitSeconds $DisplayRepairWaitSeconds)) {
                throw 'Windows display is not ready (WARN:COPY MODE), and the automatic fix didn''t work. The toolkit window was not opened. Save your other Linux work, run wsl --shutdown in PowerShell (this closes all Linux apps), then open the toolkit again. Restart Windows if it still happens.'
            }
        }
        $readyFile = Join-Path $run 'ready'
        $linuxReady = Native -Arguments @('--distribution', $Name, '--user', $User, '--exec', 'wslpath', '-u', '--', $readyFile)
        $command = ConvertTo-NativeArgumentLine @('bash', "$Target/wsl-user-launch.sh", "$Target/jibo-dfu", $Session, $linuxReady)
        $line = '--distribution {0} --user {1} --exec {2}' -f $Name, $User, $command
        Write-ToolkitLog 'command-start' @{step='Opening the toolkit'; command='wsl-gui'; start_utc=$guiStarted.ToString('o'); limit_seconds=$ReadyTimeoutSeconds}
        $gui = Start-ToolkitProcess -FilePath "$env:SystemRoot\System32\wsl.exe" -ArgumentList $line -CaptureOutput
        $null = $gui.Handle # Retain ExitCode when using WaitForExit instead of -Wait.
        $readyTimer = [Diagnostics.Stopwatch]::StartNew()
        while (-not $gui.WaitForExit(100)) {
            if (-not $supportFailed -and (($Permissions -and $Permissions.HasExited) -or ($Monitor -and $Monitor.HasExited))) {
                # The wrapper removes its session at normal exit; allow wsl.exe
                # to report that exit before diagnosing a dead USB watcher.
                if ($gui.WaitForExit(200)) { break }
                $supportFailed = $true
                Show-ToolkitFailure 'USB support stopped unexpectedly. Close the GUI when safe, then reopen the toolkit.'
            }
            if (-not $setupStopped -and (Test-Path -LiteralPath $readyFile)) {
                $windowState = Get-ToolkitGuiWindowState -Token (Split-Path $run -Leaf)
                if ($windowState -eq 'copy') { throw 'Windows toolkit window could not be verified (WARN:COPY MODE).' }
                if ($windowState -eq 'visible') {
                    # This file alone unlocks robot actions. Never force-stop an
                    # admitted GUI, including if logging fails after this point.
                    $setupStopped = $true
                    [IO.File]::WriteAllText(($readyFile + '.visible'), 'visible')
                    Complete-ToolkitStep
                    Write-ToolkitLog 'gui-ready' @{ step='Opening the toolkit'; windows_state=$windowState }
                    Stop-ToolkitSetup
                }
            }
            if (-not $setupStopped -and (Test-ToolkitStall -ElapsedSeconds $readyTimer.Elapsed.TotalSeconds -LimitSeconds $ReadyTimeoutSeconds)) {
                $message = "Windows toolkit window could not be verified within $ReadyTimeoutSeconds seconds."
                Write-ToolkitLog 'stall' @{ step='Opening the toolkit'; error=$message }
                $failure = New-Object TimeoutException $message
                $failure.Data['ToolkitStall'] = $true
                throw $failure
            }
        }
        # A helper can fail in the same polling interval as a normal GUI close.
        # Do not let that race turn a failed USB session into a successful exit.
        if (($Permissions -and $Permissions.HasExited -and $Permissions.ExitCode -ne 0) -or ($Monitor -and $Monitor.HasExited)) { $supportFailed = $true }
        if ($null -eq $gui.ExitCode) { throw 'WSL did not report the GUI exit code.' }
        if ($gui.ExitCode -ne 0) { return $gui.ExitCode }
        if (-not $setupStopped) { throw 'Windows toolkit window could not be verified before the window closed.' }
        if ($supportFailed) { return 1 }
        return 0
    } catch {
        Complete-ToolkitStep -Result failed -ExitCode 1 -ErrorText $_.Exception.Message
        throw
    } finally {
        if (-not $setupStopped -and $gui -and -not $gui.WaitForExit(0)) {
            # No Windows acknowledgement was issued: robot actions are still
            # gated. Ask the Tk event loop to close without a hidden question.
            [IO.File]::WriteAllText(($readyFile + '.close'), 'close')
            if (-not $gui.WaitForExit(5000)) { Stop-ToolkitProcess $gui }
        }
        if ($gui -and $gui.ToolkitStdout -and $gui.ToolkitStderr) {
            $null = [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]@($gui.ToolkitStdout, $gui.ToolkitStderr), 2000)
            $output = ''
            foreach ($pipe in @($gui.ToolkitStdout, $gui.ToolkitStderr)) {
                if ($pipe.IsCompleted -and -not $pipe.IsFaulted) { $output += $pipe.GetAwaiter().GetResult() }
            }
            $output = if ($setupStopped -and $gui.ExitCode -eq 0) { '' } else { Protect-ToolkitText $output }
            if ($output.Length -gt 8000) { $output = $output.Substring($output.Length - 8000) }
            Write-ToolkitLog 'command-end' @{step='Opening the toolkit'; command='wsl-gui'; start_utc=$guiStarted.ToString('o'); end_utc=[DateTime]::UtcNow.ToString('o'); duration_seconds=[Math]::Round($guiTimer.Elapsed.TotalSeconds,3); result=$(if ($setupStopped -and $gui.ExitCode -eq 0) {'ok'} else {'failed'}); exit_code=$gui.ExitCode; output=$output}
        }
        Remove-Item -LiteralPath $run -Recurse -Force
    }
}
function Set-DistributionReadinessFailure([string]$Name, [string]$Check, [string]$Reason, [string]$Detail, $ExitCode = 0, [bool]$TimedOut = $false, [string]$StartError = '', [string]$Observed) {
    # Checks and detail labels are fixed by the caller, never shell arguments.
    # Redact before retaining a bounded diagnostic in both support and the log.
    $detailText = Protect-ToolkitText $Detail
    if ($detailText.Length -gt 800) { $detailText = $detailText.Substring(0,800) + ' [see command log]' }
    $observedText = ''
    if ($PSBoundParameters.ContainsKey('Observed')) {
        $observedText = Protect-ToolkitText $Observed
        if ($observedText.Length -gt 400) { $observedText = $observedText.Substring(0,400) + ' [truncated]' }
        $detailText += ' Observed stdout: ' + (ConvertTo-Json -InputObject $observedText -Compress)
    }
    $message = "Linux readiness failed: $Check ($Reason). $detailText Existing Linux files were not removed or changed. Copy the setup support details before making changes."
    $failure = New-Object Exception $message
    $failure.Data['ToolkitReadinessCheck'] = $Check
    $failure.Data['ToolkitExitCode'] = $ExitCode
    $failure.Data['ToolkitStall'] = $TimedOut
    $failure.Data['ToolkitStartError'] = Protect-ToolkitText $StartError
    $script:ToolkitReadinessFailure = $failure
    $safeName = if (Test-WslDistributionName $Name) { $Name } else { '[invalid name]' }
    Write-ToolkitLog 'linux-readiness' @{ distro=$safeName; check=$Check; reason=$Reason; result='failed'; exit_code=$ExitCode; timed_out=$TimedOut; start_error=[string]$failure.Data['ToolkitStartError']; observed_stdout=$observedText; error=$message }
}
function ConvertFrom-DistributionStdout([string]$Text) {
    # WSL can prefix even stdout with its own diagnostics. Only this explicit
    # envelope is distinguishable from the command's records. Keep ALL other
    # lines, including unknown warnings and conflicting/malformed data, so the
    # caller's anchored parser refuses rather than finding a convenient value.
    return (($Text -split "`n" | Where-Object { $_ -cnotmatch '\Awsl: [^\r\n]+\z' }) -join "`n").Trim()
}
function Test-CompatibleDistribution([string]$Name) {
    $script:ToolkitReadinessFailure = $null
    try {
        $libc = ConvertFrom-DistributionStdout (Native -Arguments @('--distribution', $Name, '--exec', 'getconf', 'GNU_LIBC_VERSION'))
        $libcVersion = $null
        if ($libc -cnotmatch '\Aglibc[ \t]+([0-9]+\.[0-9]+)\z' -or -not [version]::TryParse($Matches[1], [ref]$libcVersion)) {
            Set-DistributionReadinessFailure $Name 'glibc' 'parse' 'getconf GNU_LIBC_VERSION must return one glibc <major.minor> record.' -Observed $libc
            return $false
        }
        if ($libcVersion -lt [version]'2.35') {
            Set-DistributionReadinessFailure $Name 'glibc' 'version' "getconf GNU_LIBC_VERSION reported $libcVersion; glibc 2.35+ is required."
            return $false
        }
        return $true
    } catch {
        $cause = $_.Exception
        Set-DistributionReadinessFailure $Name 'glibc' 'command' ("getconf GNU_LIBC_VERSION failed. " + $cause.Message) $cause.Data['ToolkitExitCode'] ([bool]$cause.Data['ToolkitStall']) ([string]$cause.Data['ToolkitStartError'])
        if ($cause.Data['ToolkitStall']) { throw $script:ToolkitReadinessFailure }
        return $false
    }
}
function Get-DistributionRuntime([string]$Name, [switch]$RequireUbuntu) {
    $script:ToolkitReadinessFailure = $null
    # No shell interpolation: read distro metadata as data, not executable code.
    if (-not (Test-WslDistributionName $Name)) {
        Set-DistributionReadinessFailure $Name 'distribution-name' 'value' 'The distribution name cannot be passed safely to wsl.exe.' $null
        return $null
    }
    try {
        Set-ToolkitStep 'Starting Linux'
        if (-not (Test-CompatibleDistribution $Name)) { return $null }
        $check = 'architecture'; $command = 'uname -m'
        $architecture = ConvertFrom-DistributionStdout (Native -Arguments @('--distribution', $Name, '--exec', 'uname', '-m'))
        if ($architecture -cne 'x86_64') {
            Set-DistributionReadinessFailure $Name $check 'value' 'uname -m must report x86_64.' -Observed $architecture
            return $null
        }
        $check = 'default-uid'; $command = 'id -u'
        $uid = ConvertFrom-DistributionStdout (Native -Arguments @('--distribution', $Name, '--exec', 'id', '-u'))
        if ($uid -notmatch '^[1-9][0-9]*$') {
            Set-DistributionReadinessFailure $Name $check 'value' 'id -u must report a non-root default UID (a positive integer).' -Observed $uid
            return $null
        }
        $check = 'wslg'; $command = 'test -d /mnt/wslg'
        $displayCheck = ConvertFrom-DistributionStdout (Native -Arguments @('--distribution', $Name, '--exec', 'test', '-d', '/mnt/wslg'))
        if ($displayCheck) {
            Set-DistributionReadinessFailure $Name $check 'parse' 'test -d /mnt/wslg returned unexpected stdout instead of an empty success result.' -Observed $displayCheck
            return $null
        }
        $check = 'os-release'; $command = 'cat /etc/os-release'
        $release = ConvertFrom-DistributionStdout (Native -Arguments @('--distribution', $Name, '--exec', 'cat', '/etc/os-release'))
        $metadata = @{}
        foreach ($line in ($release -split "`n")) {
            if ([string]::IsNullOrWhiteSpace($line) -or $line -match '^\s*#') { continue }
            # Parse complete assignments as data. Never source this file, accept
            # mismatched quotes, ignore unknown text, or let a later duplicate
            # key overwrite a conflicting value (even identical duplicates fail).
            if ($line -cnotmatch '\A([A-Z_][A-Z0-9_]*)=("(?:[^"\\]|\\.)*"|''[^'']*''|(?:[^\s"''\\]|\\.)*)\z') {
                Set-DistributionReadinessFailure $Name 'os-release' 'parse' 'cat /etc/os-release returned a malformed or unrecognized stdout record.' -Observed $line
                return $null
            }
            $key = $Matches[1]; $value = $Matches[2]
            if ($metadata.ContainsKey($key)) {
                Set-DistributionReadinessFailure $Name 'os-release' 'parse' 'cat /etc/os-release returned duplicate or conflicting keys.'
                return $null
            }
            if ($value.StartsWith('"') -or $value.StartsWith("'")) { $value = $value.Substring(1,$value.Length - 2) }
            $metadata[$key] = $value
        }
        $os = [string]$metadata['ID']; $version = [version]'0.0'
        if ($RequireUbuntu -and $os -cnotmatch '\A[a-z0-9_-]+\z') {
            Set-DistributionReadinessFailure $Name 'ubuntu-id' 'parse' '/etc/os-release has no valid ID record.' -Observed $os
            return $null
        }
        if ($RequireUbuntu -and $os -cne 'ubuntu') {
            Set-DistributionReadinessFailure $Name 'ubuntu-id' 'value' '/etc/os-release must identify Ubuntu with ID=ubuntu.' -Observed $os
            return $null
        }
        $parsedVersion = $null
        $hasVersion = ([string]$metadata['VERSION_ID'] -cmatch '\A[0-9]+\.[0-9]+\z' -and [version]::TryParse([string]$metadata['VERSION_ID'], [ref]$parsedVersion))
        if ($RequireUbuntu -and -not $hasVersion) {
            Set-DistributionReadinessFailure $Name 'ubuntu-version' 'parse' '/etc/os-release has no valid numeric VERSION_ID (major.minor) record.' -Observed ([string]$metadata['VERSION_ID'])
            return $null
        }
        if ($hasVersion) { $version = $parsedVersion }
        if ($RequireUbuntu -and $version -lt [version]'22.04') {
            Set-DistributionReadinessFailure $Name 'ubuntu-version' 'value' "/etc/os-release reported VERSION_ID=$version; Ubuntu 22.04+ is required."
            return $null
        }
        return [pscustomobject]@{ Name=$Name; OsVersion=$version }
    } catch {
        $cause = $_.Exception
        # A glibc stall already carries its exact check and must not be relabeled.
        if ($cause.Data['ToolkitReadinessCheck']) { throw }
        Set-DistributionReadinessFailure $Name $check 'command' ("$command failed. " + $cause.Message) $cause.Data['ToolkitExitCode'] ([bool]$cause.Data['ToolkitStall']) ([string]$cause.Data['ToolkitStartError'])
        if ($cause.Data['ToolkitStall']) { throw $script:ToolkitReadinessFailure }
        return $null
    }
}
function Select-ToolkitDistribution($Rows, [string]$Requested, [string]$Root) {
    if ($Requested) {
        if (-not (Test-WslDistributionName $Requested)) {
            Set-DistributionReadinessFailure $Requested 'distribution-name' 'value' 'The requested distribution name cannot be passed safely to wsl.exe.' $null
            throw $script:ToolkitReadinessFailure
        }
        $row = @($Rows | Where-Object { $_.Name -ceq $Requested })
        if ($row.Count -ne 1 -or $row[0].Version -ne 2) {
            Set-DistributionReadinessFailure $Requested 'wsl2' 'registration' 'Requested distribution is not installed exactly once as WSL 2. Check wsl --list --verbose; no conversion was attempted.' $null
            throw $script:ToolkitReadinessFailure
        }
        if (-not (Get-DistributionRuntime $Requested)) {
            if ($script:ToolkitReadinessFailure) { throw $script:ToolkitReadinessFailure }
            throw 'Requested distribution is incompatible: x86_64, glibc 2.35+, WSLg and a non-root default user are required.'
        }
        return $Requested
    }
    # Never even probe a distro belonging to another product. Names are deliberately
    # narrower than WSL's legal-name rule; only an explicit -Distro overrides this.
    $candidates = @(); $privateFailure = $null; $lastFailure = $null
    $privateRows = @($Rows | Where-Object { $_.Name -ceq 'Jibo-DFU-Toolkit' })
    if ($privateRows.Count -and ($privateRows.Count -ne 1 -or $privateRows[0].Version -ne 2)) {
        Set-DistributionReadinessFailure 'Jibo-DFU-Toolkit' 'wsl2' 'registration' 'The private Linux is not installed exactly once as WSL 2. Check wsl --list --verbose; no conversion was attempted.' $null
        $privateFailure = $script:ToolkitReadinessFailure
    }
    $seenNames = @{}
    foreach ($row in $Rows) {
        if ($row.Name -cne 'Jibo-DFU-Toolkit' -and $row.Name -cnotmatch '^Ubuntu(-[0-9]{2}\.[0-9]{2})?$') { continue }
        if ($seenNames.ContainsKey($row.Name)) { continue }
        $seenNames[$row.Name] = $true
        if ($row.Name -ceq 'Jibo-DFU-Toolkit' -and $privateFailure) { continue }
        $registration = @($Rows | Where-Object { $_.Name -ceq $row.Name })
        if ($registration.Count -ne 1 -or $row.Version -ne 2) {
            Set-DistributionReadinessFailure $row.Name 'wsl2' 'registration' 'The Linux distribution is not installed exactly once as WSL 2. Check wsl --list --verbose; no conversion was attempted.' $null
            $lastFailure = $script:ToolkitReadinessFailure
            continue
        }
        $runtime = Get-DistributionRuntime $row.Name -RequireUbuntu
        if (-not $runtime -and $script:ToolkitReadinessFailure) { $lastFailure = $script:ToolkitReadinessFailure }
        if ($row.Name -ceq 'Jibo-DFU-Toolkit') { $privateFailure = $script:ToolkitReadinessFailure }
        if ($runtime) {
            if ($row.Name -ceq 'Jibo-DFU-Toolkit') { return $row.Name }
            $candidates += [pscustomobject]@{ Name=$row.Name; OsVersion=$runtime.OsVersion; Default=$row.Default }
        }
    }
    $ordered = @($candidates | Sort-Object @{Expression='Default'; Descending=$true}, @{Expression='OsVersion'; Descending=$true}, Name)
    if ($ordered.Count) { return $ordered[0].Name }
    if ($privateRows.Count) {
        if ($privateFailure) { throw $privateFailure }
        throw 'The private Linux is not ready. Its Linux files were not removed or changed. Copy the setup support details before making changes.'
    }
    if (-not (Confirm-Setup 'Set up a private Linux for the toolkit? One-time download of about 345 MB. No Linux account or password needed.')) {
        $message = 'Distribution setup declined. No download or import was attempted.'
        if ($lastFailure) {
            $failure = New-Object Exception ($message + ' ' + $lastFailure.Message)
            foreach ($key in $lastFailure.Data.Keys) { $failure.Data[$key] = $lastFailure.Data[$key] }
            throw $failure
        }
        throw $message
    }
    return (Install-PrivateDistribution -Root $Root)
}
try {
    . (Join-Path $PSScriptRoot 'console.ps1')
    Initialize-ToolkitLog
    Set-ToolkitStep 'Checking embedded files'
    $revision = (Get-Content (Join-Path $PayloadRoot 'revision.txt') -Raw).Trim()
    if ($revision -notmatch '^[0-9a-f]{40}$') { throw 'Invalid embedded revision.' }
    $script:ToolkitBuild = $revision
    Write-ToolkitLog 'build' @{ build=$revision }
    $archive = Join-Path $PayloadRoot 'payload.tar.gz'
    $usbScript = Join-Path $PayloadRoot 'run.ps1'
    if (-not (Test-Path $archive) -or -not (Test-Path $usbScript) -or -not (Test-Path (Join-Path $PayloadRoot 'usbipd.ps1') -PathType Leaf)) { throw 'Embedded payload is incomplete.' }
    if ($SelfCheck) { Complete-ToolkitStep; Write-ToolkitLog 'setup-end' @{result='ok'; exit_code=0}; Write-Output 'Bootstrap scripts and Linux payload are present; WSL setup not attempted.'; exit 0 }
    Start-ToolkitSetup
    Set-ToolkitStep 'Checking Windows and WSL'
    Write-Host 'Jibo DFU Toolkit: Windows uses WSL 2 + WSLg and usbipd-win. Setup requires internet only if these are missing.'
    $ready = $false
    $wslSetupRequired = $false
    $wslUpdateRequired = $false
    try {
        $version = Native -Arguments @('--version') -WatchWslSetup
        $script:ToolkitWslVersion = Protect-ToolkitText $version
        Write-ToolkitLog 'wsl-version' @{ version=$script:ToolkitWslVersion }
        $ready = ($version -match 'WSLg')
    } catch {
        $wslSetupRequired = [bool]$_.Exception.Data['ToolkitWslSetupRequired']
        $wslUpdateRequired = [bool]$_.Exception.Data['ToolkitWslUpdateRequired']
        $script:ToolkitWslVersion = if ($wslSetupRequired) { 'installation or update required (see command output in log)' } else { 'unavailable (see command failure in log)' }
        if ($_.Exception.Data['ToolkitStall']) { throw }
        $ready = $false
    }
    if (-not $ready) {
        if (-not (Confirm-Setup 'Install/update WSL 2 and WSLg? Windows will ask for administrator approval.')) { throw 'WSL setup declined. No setup changes were made.' }
        Set-ToolkitStep 'Installing Windows components'
        if ($wslUpdateRequired) {
            # Honor the stub's update advice; --install can be a no-op for an
            # existing runtime. Finish this mandatory update before asking to restart.
            $updateCode = Invoke-ApprovedAdmin "$env:SystemRoot\System32\wsl.exe" '--update' -AllowRestart
            $restart = $true
        } else {
            $installCode = Invoke-ApprovedAdmin "$env:SystemRoot\System32\wsl.exe" '--install --no-distribution' -AllowRestart
            # WslClient.cpp prints ERROR_SUCCESS_REBOOT_REQUIRED yet returns 0 after
            # enabling features. A fresh install must stop here even with exit 0:
            # updating/starting WSL before the reboot can fail misleadingly.
            $restart = $wslSetupRequired -or $installCode -eq 3010
            if (-not $restart) {
                $updateCode = Invoke-ApprovedAdmin "$env:SystemRoot\System32\wsl.exe" '--update' -AllowRestart
                $restart = $updateCode -eq 3010
            }
        }
        $message = if ($restart) { 'WSL setup requested. Restart Windows, then reopen Jibo-DFU-Windows-x64.exe to continue setup.' } else { 'WSL setup requested. Reopen Jibo-DFU-Windows-x64.exe to continue setup. Restart Windows first if it requested a restart.' }
        Complete-ToolkitStep
        Write-ToolkitLog 'setup-end' @{ result=$(if ($restart) {'restart-required'} else {'reopen-required'}); exit_code=0; step=$script:ToolkitStep; message=$message }
        Show-ToolkitSupportDialog $message | Out-Null
        exit 0
    }
    $rows = @()
    Set-ToolkitStep 'Finding Linux'
    try { $listing = Native -Arguments @('--list', '--verbose') }
    catch { if ($_.Exception.Data['ToolkitStall']) { throw }; $listing = '' }
    foreach ($line in ($listing -split "`n")) {
        if ($line -match '^\s*(?<default>\*)?\s*(?<name>.+?)\s+\S+\s+(?<version>[12])\s*$') {
            $rows += [pscustomobject]@{Name=$Matches['name'].Trim(); Version=[int]$Matches['version']; Default=($Matches['default'] -eq '*')}
        }
    }
    $Distro = Select-ToolkitDistribution -Rows $rows -Requested $Distro -Root $PayloadRoot
    Write-Host "Using Linux: $Distro."
    . (Join-Path $PayloadRoot 'usbipd.ps1')
    $usb = Resolve-UsbipdExecutable
    if (-not $usb) {
        if (-not (Confirm-Setup 'Install usbipd-win using the interactive Windows installer?')) { throw 'USB setup declined.' }
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $winget) { throw 'Install Microsoft App Installer (winget) or usbipd-win from https://github.com/dorssel/usbipd-win/releases, then reopen this app.' }
        Set-ToolkitStep 'Installing Windows components'
        # Only this package's documented no-update result may be recovered, and
        # only after probing the actual executable again. Other setup callers keep
        # Invoke-ApprovedAdmin's existing nonzero/UAC/reboot behavior.
        # winget runs elevated with its console hidden, so it must never ask in
        # that console (winget-cli PromptFlow.cpp: source/package agreements are
        # prompted unless accepted or --disable-interactivity is given). The
        # user already agreed to install usbipd-win above. --interactive still
        # shows the installer's own window. If it has not finished 180 s after
        # approval (console.ps1), the user is asked: Keep waiting or Stop setup.
        $install = Invoke-ToolkitElevated -File $winget.Source -Arguments 'install --interactive --exact --id dorssel.usbipd-win --source winget --accept-source-agreements --accept-package-agreements --disable-interactivity' -TimeoutSeconds 900 -AllowWait -InstallerWaitSeconds $script:ToolkitUsbipdInstallerWaitSeconds
        if ($null -eq $install.ExitCode) { throw 'usbipd-win installer did not report an exit code. No USB handoff was attempted.' }
        $status = [int]$install.ExitCode
        $hex = '0x{0:X8}' -f ([int64]$status -band 4294967295L)
        if ($status -notin @(0, -1978335189)) {
            $hint = if ($status -in @(3010, 1641, -1978334967, -1978334966, -1978334965)) { 'Restart Windows as requested, then reopen the toolkit.' } elseif ($status -eq -1978335230) { "WinGet on this PC is too old for automatic setup. Install usbipd-win yourself: $script:ToolkitUsbipdManualInstall" } else { 'Check the usbipd-win installer and Windows administrator approval; no USB handoff was attempted.' }
            $failure = New-Object Exception "usbipd-win installer exited with code $status ($hex). $hint"
            $failure.Data['ToolkitExitCode'] = $status
            throw $failure
        }
        $usb = Resolve-UsbipdExecutable
        if (-not $usb) {
            $reason = if ($status -eq -1978335189) { 'WinGet found no applicable update, but no usable usbipd executable was found.' } else { 'The installer finished, but no usable usbipd executable was found.' }
            $failure = New-Object Exception "usbipd-win setup returned $status ($hex). $reason Check usbipd --version in a fresh PowerShell window and review the usbipd-win installer status, then reopen the toolkit. No USB handoff was attempted."
            $failure.Data['ToolkitExitCode'] = $status
            throw $failure
        }
        Write-ToolkitLog 'usbipd-ready' @{ exit_code=$status; installer_status=$hex; result='ok' }
    }
    $linuxUser = Native -Arguments @('--distribution', $Distro, '--exec', 'id', '-un')
    $linuxUid = Native -Arguments @('--distribution', $Distro, '--exec', 'id', '-u')
    $linuxGid = Native -Arguments @('--distribution', $Distro, '--exec', 'id', '-g')
    if ($linuxUid -notmatch '^[1-9][0-9]*$' -or $linuxGid -notmatch '^[0-9]+$' -or $linuxUser -match '["\r\n]' -or -not $linuxUser) {
        throw 'Choose a WSL distribution with a non-root default user. The GUI will not run as root.'
    }
    $linuxHome = Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'printenv', 'HOME')
    if (-not $linuxHome.StartsWith('/') -or $linuxHome -match '[\r\n]') { throw 'Invalid WSL home directory.' }
    Set-ToolkitStep 'Unpacking the toolkit'
    $target = "$linuxHome/.local/share/jibo-dfu/$revision"
    $linuxArchive = Native -Arguments @('--distribution', $Distro, '--exec', 'wslpath', '-u', '--', $archive)
    Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'mkdir', '-p', '--', $target) | Out-Null
    Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'tar', '-xzf', $linuxArchive, '-C', $target) | Out-Null
    foreach ($helper in @('wsl-usb-permissions.sh', 'wsl-user-launch.sh')) {
        $source = Join-Path $PayloadRoot $helper
        if (-not (Test-Path $source)) { throw 'Embedded Windows USB helper is missing.' }
        $linuxSource = Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'wslpath', '-u', '--', $source)
        Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'cp', '--', $linuxSource, "$target/$helper") | Out-Null
    }
    # The receipt is for diagnostics; Native still throws with the full output on failure.
    Set-ToolkitStep 'Checking the toolkit'
    Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', "$target/jibo-dfu", '--self-check') | Out-Null
    Write-Host 'Toolkit self-check passed.'
    $session = "$target/.usb-$([guid]::NewGuid().ToString('N'))"
    $permissions = $null
    $monitor = $null
    try {
        # Existing validated bind/attach/reattach logic retains usbipd's UAC prompt.
        Set-ToolkitStep 'Connecting USB'
        $consoleHelper = Join-Path $PSScriptRoot 'console.ps1'
        Set-ToolkitUserWait $true 'Waiting for you: approve USB sharing at the Windows administrator prompt. If it is hidden, look for a flashing shield icon on the taskbar.'
        try {
            $usbResult = Invoke-ToolkitNative -File 'powershell.exe' -Arguments @('-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-ExecutionPolicy', 'Bypass', '-File', $usbScript, '-UsbOnly', '-Distro', $Distro, '-ConsoleHelper', $consoleHelper, '-UsbipdPath', $usb) -TimeoutSeconds 180 -AllowWait
        } finally { Set-ToolkitUserWait $false }
        if ($usbResult.ExitCode -ne 0) {
            $failure = New-Object Exception "USB handoff failed or administrator approval was declined. No GUI was started. $($usbResult.StartError) $($usbResult.Output -join ' ')"
            $failure.Data['ToolkitExitCode'] = $usbResult.ExitCode
            if ($usbResult.TimedOut) { $failure.Data['ToolkitStall'] = $true }
            throw $failure
        }
        $permissions = Start-WslUsbAccess -Name $Distro -User $linuxUser -Uid $linuxUid -Gid $linuxGid -Helper "$target/wsl-usb-permissions.sh" -Session $session
        if ($permissions.WaitForExit(200)) { throw 'The WSL USB permission watcher failed to start.' }
        $consoleHelper = Join-Path $PSScriptRoot 'console.ps1'
        $monitorArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -UsbOnly -MonitorUsb -Distro "{1}" -ConsoleHelper "{2}" -UsbipdPath "{3}"' -f $usbScript, $Distro, $consoleHelper, $usb
        $monitor = Start-ToolkitProcess -FilePath powershell.exe -ArgumentList $monitorArgs
        Set-ToolkitStep 'Opening the toolkit'
        $code = Invoke-WslGui -Name $Distro -User $linuxUser -Target $target -Session $session -Permissions $permissions -Monitor $monitor -ShowConsole:$ShowConsole -ReadyTimeoutSeconds $script:ToolkitPolicy.Seconds -DisplayRepairWaitSeconds $script:ToolkitDisplayRepairWaitSeconds
        if ($code -ne 0) { $launcherExitCode = $code; Complete-ToolkitStep -Result failed -ExitCode $code -ErrorText "GUI or USB support exited with code $code." }
    } catch {
        $failureCode = if ($_.Exception.Data['ToolkitExitCode']) { [int]$_.Exception.Data['ToolkitExitCode'] } else { 1 }
        Complete-ToolkitStep -Result failed -ExitCode $failureCode -ErrorText $_.Exception.Message
        throw
    } finally {
        # Removing the user-owned session makes the root watcher exit itself.
        Set-ToolkitStep 'Cleaning up USB support'
        $cleanupError = $null
        try { Native -Arguments @('--distribution', $Distro, '--user', $linuxUser, '--exec', 'rm', '-f', '--', $session) -TimeoutSeconds 30 | Out-Null }
        catch { $cleanupError = $_ }
        if ($permissions -and -not $permissions.HasExited) {
            if (-not $permissions.WaitForExit(2000)) { Stop-Process -Id $permissions.Id; $null = $permissions.WaitForExit(5000) }
        }
        if ($monitor -and -not $monitor.HasExited) { Stop-Process -Id $monitor.Id; $null = $monitor.WaitForExit(5000) }
        if ($cleanupError -and -not $script:ToolkitFailedStep) { throw $cleanupError }
        if ($cleanupError) {
            Write-ToolkitLog 'cleanup-failed' @{ error=$cleanupError.Exception.Message }
            Complete-ToolkitStep -Result failed -ExitCode 1 -ErrorText $cleanupError.Exception.Message
        } else { Complete-ToolkitStep }
    }
    if ($code -ne 0) { throw "GUI or USB support exited with code $code." }
    Complete-ToolkitStep
    Write-ToolkitLog 'setup-end' @{ result='ok'; exit_code=0 }
    exit $code
} catch {
    $failure = $_.Exception
    $failureCode = if ($failure.Data['ToolkitExitCode']) { [int]$failure.Data['ToolkitExitCode'] } else { $launcherExitCode }
    Complete-ToolkitStep -Result failed -ExitCode $failureCode -ErrorText $failure.Message
    Write-ToolkitLog 'setup-end' @{ result='failed'; exit_code=$failureCode; step=$script:ToolkitFailedStep; error=$failure.Message; build=$script:ToolkitBuild; windows=$script:ToolkitWindowsVersion; wsl=$script:ToolkitWslVersion }
    if (Get-Command Show-ToolkitFailure -ErrorAction SilentlyContinue) { Show-ToolkitFailure $failure.Message }
    else { Write-Host "Launcher: $($failure.Message)" -ForegroundColor Red }
    exit $launcherExitCode
} finally {
    Stop-ToolkitSetup
}
