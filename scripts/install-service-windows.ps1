# Fan Control - Windows Service / Task Installer
# Run in PowerShell as Administrator
#
# NOTE on stopping the task: Stop-ScheduledTask terminates the daemon process
# hard (TerminateProcess), so no in-process cleanup can run. The daemon's
# software watchdog (10 s without a controller commit while manual mode is
# asserted) releases the EC back to firmware after such a hard stop; the
# uninstall path below additionally clears the manual bit directly. A true
# graceful console stop is handled inside fan-daemon.py via
# SetConsoleCtrlHandler (CTRL_CLOSE_EVENT and friends).

[CmdletBinding()]
param (
    [switch]$Uninstall,
    [switch]$GracefulStop,
    [string]$PythonPath = "",
    [string]$ConfigPath = ""
)

$TaskName = "FanControlDaemon"
$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Release-ManualEcFanControl {
    # Clear the Uniwill manual bit (0x40 of 0x0751) via AcpiTest_MULong so
    # firmware automatic control resumes. Best effort; never throws.
    #
    # 0xFEFEFEFE is the WMI method's failure sentinel (the Python transport
    # refuses it too, fan_backend.py). Masking it with 0xFF yields 0xFE, which
    # *looks* like a mode whose manual bit is set, so the old code wrote 0xBE
    # into 0x0751 - setting bits the daemon never touches - off a failed read.
    # The L suffix is load-bearing: PowerShell parses a bare 0xFEFEFEFE as a
    # wrapped negative Int32, and [uint64] of that throws. The throw left
    # $sentinel $null, which made the comparisons below always false and let a
    # failed read fall through to writing 0xBE into 0x0751 - the very bug they
    # exist to prevent. Verified against a shadowed Invoke-CimMethod returning
    # the sentinel: the write is no longer attempted.
    $sentinel = [uint64]0xFEFEFEFEL
    try {
        $obj = Get-CimInstance -Namespace root/wmi -ClassName AcpiTest_MULong -ErrorAction Stop | Select-Object -First 1
        $read = Invoke-CimMethod -InputObject $obj -MethodName GetSetULong -Arguments @{ Data = [uint64]0x0000010000000751 }
        if ([uint64]$read.Return -eq $sentinel) {
            Write-Host "Note: EC read failed (0xFEFEFEFE); leaving EC fan control untouched."
            return
        }
        $mode = [int]($read.Return -band 0xFF)
        if ($mode -band 0x40) {
            $data = [uint64](([int]($mode -band 0xBF) -shl 16) -bor 0x0751)
            $write = Invoke-CimMethod -InputObject $obj -MethodName GetSetULong -Arguments @{ Data = $data }
            if ([uint64]$write.Return -eq $sentinel) {
                Write-Host "Note: EC write failed (0xFEFEFEFE); manual fan control may still be set."
                return
            }
            Write-Host "Released manual EC fan control; firmware automatic control restored."
        }
    } catch {
        Write-Host "Note: could not release manual EC fan control automatically."
    }
}

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Error "Please run this script in an elevated PowerShell session (Run as Administrator)."
    exit 1
}

if ($GracefulStop) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Write-Host "Stopping Scheduled Task '$TaskName' and releasing EC fan control..."
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        # Give the dying process time to exit so it cannot re-assert the manual
        # bit after we clear it below.
        Start-Sleep -Seconds 2
    } else {
        Write-Host "No Scheduled Task '$TaskName' is installed; releasing EC fan control only."
    }
    Release-ManualEcFanControl
    Write-Host "Graceful stop complete (task stays installed; use Start-ScheduledTask to resume)."
    exit 0
}

if ($Uninstall) {
    Write-Host "Removing Scheduled Task '$TaskName'..."
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    # Give the dying process time to exit so it cannot re-assert the manual
    # bit after we clear it below.
    Start-Sleep -Seconds 2
    Release-ManualEcFanControl
    # -ErrorAction SilentlyContinue above makes a failed removal look exactly
    # like a successful one, and the task would be back at the next boot.
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Write-Warning "Task '$TaskName' is still registered and will start again at boot. Remove it with: schtasks /Delete /TN $TaskName /F"
    } else {
        Write-Host "Uninstallation complete."
    }
    exit 0
}

# A release or portable bundle ships fan-daemon.exe instead of a Python tree:
# next to the script (package-portable-windows.bat copies it to the bundle
# root), or under dist\ (release.yml uploads dist\fan-daemon.exe; build-exe.bat
# and `make windows-exe` write dist\ or dist\fan-control-windows\). Prefer it -
# it needs no Python on the target machine - and run it from its own directory:
# in a flat bundle $ProjectDir is the bundle's parent, not the app directory.
$DaemonExe = $null
foreach ($candidate in @(
    (Join-Path $PSScriptRoot "fan-daemon.exe"),
    (Join-Path $ProjectDir "fan-daemon.exe"),
    (Join-Path $ProjectDir "dist\fan-daemon.exe"),
    (Join-Path $ProjectDir "dist\fan-control-windows\fan-daemon.exe")
)) {
    if (Test-Path -LiteralPath $candidate) {
        $DaemonExe = (Resolve-Path -LiteralPath $candidate).Path
        break
    }
}

if ($DaemonExe) {
    $Execute = $DaemonExe
    $ArgsList = ""
    $WorkingDirectory = Split-Path -Parent $DaemonExe
    Write-Host "Using bundled daemon executable: $DaemonExe"
} else {
    if (-not $PythonPath) {
        $venvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
        $venvPythonAlt = Join-Path $ProjectDir "venv\Scripts\python.exe"
        if (Test-Path $venvPython) {
            $PythonPath = $venvPython
        } elseif (Test-Path $venvPythonAlt) {
            $PythonPath = $venvPythonAlt
        } else {
            $pythonCmd = (Get-Command python.exe -ErrorAction SilentlyContinue)
            if ($pythonCmd) {
                $PythonPath = $pythonCmd.Source
            }
        }
    }

    # The task must name an interpreter that exists: a bare command name (or a
    # stale path) is resolved by the Task Scheduler under SYSTEM's PATH, so a
    # typo here registers a task that reports success and then never starts.
    # Resolve whatever we were given to an absolute path, or stop with a clear
    # message.
    if ($PythonPath -and -not (Test-Path -LiteralPath $PythonPath)) {
        $resolved = Get-Command $PythonPath -ErrorAction SilentlyContinue
        if ($resolved -and $resolved.Source) {
            $PythonPath = $resolved.Source
        }
    }
    if (-not $PythonPath -or -not (Test-Path -LiteralPath $PythonPath)) {
        Write-Error "No usable fan-daemon.exe or Python interpreter found (looked for fan-daemon.exe beside this script and under dist\, .venv\Scripts\python.exe, venv\Scripts\python.exe, python.exe on PATH). Install Python 3.10+ or pass -PythonPath <full path to python.exe>."
        exit 1
    }

    $RequirementsFile = Join-Path $ProjectDir "requirements-windows.txt"
    if (Test-Path $RequirementsFile) {
        # Ask pip about the whole file instead of testing one sentinel module: a
        # venv created before a requirement was added (tzdata, for schedules)
        # passes `import clr` and then serves schedules with no zone database.
        # pip is a no-op when the file is already satisfied, and needs no index
        # to decide that, so it is safe to run on every install.
        Write-Host "Ensuring Python dependencies required for hardware control..."
        & $PythonPath -m pip install --no-warn-script-location -r $RequirementsFile
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "pip could not satisfy every requirement in $RequirementsFile; the daemon may start without hardware control or timezone data."
        }
    }

    $DaemonScript = Join-Path $ProjectDir "fan-daemon.py"
    if (-not (Test-Path $DaemonScript)) {
        Write-Error "fan-daemon.py not found at $DaemonScript"
        exit 1
    }
    $Execute = $PythonPath
    $ArgsList = "`"$DaemonScript`""
    $WorkingDirectory = Split-Path -Parent $DaemonScript
}

# Verify the EC is Uniwill/Tongfang-compatible before registering the task;
# otherwise the task would crash-loop on every boot. In that case run the
# daemon in demo mode so the UI stays functional.
$wmiOk = $false
try {
    $null = Get-CimClass -Namespace root/wmi -ClassName AcpiTest_MULong -ErrorAction Stop
    $wmiOk = $true
} catch {}

$ArgsList = $ArgsList.Trim()
if (-not $wmiOk) {
    Write-Warning "AcpiTest_MULong not found - this machine's EC is not Uniwill/Tongfang-compatible. Daemon will run in demo (release) mode only."
    $ArgsList += " --backend demo"
}
if ($ConfigPath) {
    # A quote would end the argument early and register a task that reports
    # success and then runs with mangled arguments.
    if ($ConfigPath.Contains('"')) {
        Write-Error "ConfigPath must not contain a double quote: it is embedded in the task's argument line. Got: $ConfigPath"
        exit 1
    }
    $ArgsList += " --config `"$ConfigPath`""
}

Write-Host "Configuring Windows Scheduled Task '$TaskName' to run at system startup..."
# -Argument rejects an empty string, and a bundled exe needs no arguments.
$actionParams = @{ Execute = $Execute; WorkingDirectory = $WorkingDirectory }
if ($ArgsList) {
    $actionParams["Argument"] = $ArgsList
}
$Action = New-ScheduledTaskAction @actionParams
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null

Write-Host "Starting '$TaskName'..."
Start-ScheduledTask -TaskName $TaskName

Write-Host "Fan Control daemon successfully installed and started as a background system task."
Write-Host "To view task status: Get-ScheduledTask -TaskName $TaskName"
Write-Host "To stop fans-control gracefully but keep it installed: .\install-service-windows.ps1 -GracefulStop"
Write-Host "To uninstall: .\install-service-windows.ps1 -Uninstall"
