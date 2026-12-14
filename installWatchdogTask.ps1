# SPDX-License-Identifier: MIT
<#
.SYNOPSIS
Registers watchdog.py as a per-user Windows Scheduled Task that runs at logon.

.DESCRIPTION
The dashboard already ticks the watchdog while it is open, and `python watchdog.py`
ticks it from a console. This installer adds the third form: a scheduled task owned by
the current user that starts the same console loop at every logon, so a machine with no
dashboard and no open terminal still reaches its due trigger slots.

The task is created from an explicit XML definition rather than from `schtasks /Create`
switches, because the switches cannot express three things this loop needs: no execution
time limit (the default stops a task after 72 hours of run time), starting on battery
(the default refuses to start while the machine is unplugged), and a working directory
(the default keeps the process where it is, which `schtasks` cannot set at all).

The task runs as the current user with the LIMITED run level and needs no administrator
rights. It starts at logon, not at install time. Task Scheduler does not restart a dead
process; the next logon starts it again.

.PARAMETER Action
Install (default) creates or replaces the task, Uninstall deletes it, Status reports
whether it exists and which command it runs.

.PARAMETER IntervalSeconds
Watchdog interval in seconds, 15..3600. Default 300.

.PARAMETER PythonPath
Interpreter to register. Default: resolve `python` from PATH.

.PARAMETER TaskName
Scheduled task name. Default RouteYardWatchdog.

.PARAMETER DryRun
Print the resolved command, the task XML and the schtasks command line without changing
anything. Works on hosts without Task Scheduler.

.EXAMPLE
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Install -IntervalSeconds 300

.EXAMPLE
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Status

.EXAMPLE
pwsh -NoProfile -File .\installWatchdogTask.ps1 -Action Uninstall
#>
param(
    [ValidateSet('Install', 'Uninstall', 'Status')]
    [string]$Action = 'Install',
    [int]$IntervalSeconds = 300,
    [string]$PythonPath,
    [string]$TaskName = 'RouteYardWatchdog',
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

# The watchdog's own bounds. Kept in this script so an invalid interval fails here, with
# one readable line, instead of inside a scheduled run whose output nobody sees.
$MinimumIntervalSeconds = 15
$MaximumIntervalSeconds = 3600

$RepoRoot = if ($PSScriptRoot) { $PSScriptRoot } else { (Get-Location).ProviderPath }
$WatchdogScript = Join-Path $RepoRoot 'watchdog.py'

function Stop-Installer([string]$Message) {
    [Console]::Error.WriteLine("installWatchdogTask: $Message")
    exit 1
}

function Resolve-Python([string]$Candidate) {
    if ($Candidate) {
        if (-not (Test-Path -LiteralPath $Candidate -PathType Leaf)) {
            Stop-Installer "PythonPath does not point to a file: $Candidate"
        }
        return (Resolve-Path -LiteralPath $Candidate).ProviderPath
    }
    $command = Get-Command python -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $command) {
        Stop-Installer 'python was not found on PATH; pass -PythonPath <interpreter>.'
    }
    $resolved = if ($command.Path) { $command.Path } else { $command.Source }
    if (-not $resolved) {
        Stop-Installer 'python was found on PATH but its interpreter path is empty.'
    }
    return (Resolve-Path -LiteralPath $resolved).ProviderPath
}

# Windows argv quoting for ProcessStartInfo.Arguments. The XML file path and the task name
# can contain spaces, and PowerShell 5.1 does not quote for native calls.
function ConvertTo-CommandLineArgument([string]$Value) {
    if ($Value -eq '') { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = $Value -replace '(\\*)"', '$1$1\"'
    $escaped = $escaped -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

function Format-SchtasksCommand([string[]]$Arguments) {
    $parts = @($SchtasksPath) + @($Arguments | ForEach-Object { ConvertTo-CommandLineArgument $_ })
    return ($parts -join ' ')
}

function Invoke-Schtasks([string[]]$Arguments) {
    $argumentLine = (@($Arguments) | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' '
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $SchtasksPath
    $startInfo.Arguments = $argumentLine
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.CreateNoWindow = $true
    try {
        $process = [System.Diagnostics.Process]::Start($startInfo)
    } catch {
        Stop-Installer "could not start schtasks: $($_.Exception.Message)"
    }
    $stdout = $process.StandardOutput.ReadToEnd()
    $stderr = $process.StandardError.ReadToEnd()
    $process.WaitForExit()
    return [pscustomobject]@{
        ExitCode = $process.ExitCode
        Output = $stdout
        Error = $stderr
    }
}

function Get-FirstLine([string]$Text) {
    foreach ($line in ($Text -split '\r?\n')) {
        $trimmed = $line.Trim()
        if ($trimmed) { return $trimmed }
    }
    return ''
}

# schtasks /Query /XML is locale-independent: the labels of /FO LIST are translated on a
# non-English Windows, while the element names are not.
function Get-TaskAction([string]$Xml) {
    $command = [regex]::Match($Xml, '<Command>(.*?)</Command>', 'Singleline')
    if (-not $command.Success) { return '' }
    $text = [System.Net.WebUtility]::HtmlDecode($command.Groups[1].Value).Trim()
    $arguments = [regex]::Match($Xml, '<Arguments>(.*?)</Arguments>', 'Singleline')
    if ($arguments.Success) {
        $decoded = [System.Net.WebUtility]::HtmlDecode($arguments.Groups[1].Value).Trim()
        if ($decoded) { $text = "$text $decoded" }
    }
    $directory = [regex]::Match($Xml, '<WorkingDirectory>(.*?)</WorkingDirectory>', 'Singleline')
    if ($directory.Success) {
        $decoded = [System.Net.WebUtility]::HtmlDecode($directory.Groups[1].Value).Trim()
        if ($decoded) { $text = "$text  (in $decoded)" }
    }
    return $text
}

function Write-TaskDetails([string]$State, [string]$ActionText) {
    Write-Host "Task: $TaskName"
    Write-Host "State: $State"
    if ($ActionText) { Write-Host "Action: $ActionText" }
}

# The task definition. Three settings differ from the `schtasks /Create` defaults on
# purpose (see .DESCRIPTION); the rest are the per-user defaults written out so the task
# does not inherit a machine policy the installer did not choose.
function New-TaskXml([string]$Python, [int]$Interval, [string]$UserSid) {
    $xmlCommand = [System.Security.SecurityElement]::Escape($Python)
    $xmlDirectory = [System.Security.SecurityElement]::Escape($RepoRoot)
    $xmlSid = [System.Security.SecurityElement]::Escape($UserSid)
    $xmlArguments = [System.Security.SecurityElement]::Escape("-B watchdog.py --interval $Interval")
    return @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>RouteYard watchdog: tick due trigger slots without the dashboard.</Description>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>$xmlSid</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$xmlSid</UserId>
    </LogonTrigger>
  </Triggers>
  <Actions Context="Author">
    <Exec>
      <Command>$xmlCommand</Command>
      <Arguments>$xmlArguments</Arguments>
      <WorkingDirectory>$xmlDirectory</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
}

if ([string]::IsNullOrWhiteSpace($TaskName)) {
    Stop-Installer 'TaskName must not be empty.'
}
if (($IntervalSeconds -lt $MinimumIntervalSeconds) -or ($IntervalSeconds -gt $MaximumIntervalSeconds)) {
    Stop-Installer ("IntervalSeconds must be between $MinimumIntervalSeconds and " +
        "$MaximumIntervalSeconds seconds (got $IntervalSeconds).")
}
if (-not (Test-Path -LiteralPath $WatchdogScript -PathType Leaf)) {
    Stop-Installer "watchdog.py was not found beside this script: $WatchdogScript"
}

$isWindowsHost = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
if (-not $isWindowsHost -and -not $DryRun) {
    Stop-Installer 'scheduled tasks require Windows; use -DryRun to inspect the command on this host.'
}

$SchtasksPath = 'schtasks.exe'
if ($isWindowsHost) {
    $systemSchtasks = Join-Path $env:SystemRoot 'System32\schtasks.exe'
    if (Test-Path -LiteralPath $systemSchtasks -PathType Leaf) {
        $SchtasksPath = $systemSchtasks
    }
}

# schtasks.exe /Create /F /TN <name> /XML <file>
# schtasks.exe /Query /TN <name> /XML
# schtasks.exe /Delete /TN <name> /F

# A task registered under the old product name is managed in place, so a reinstall never
# leaves two watchdogs running.
if (-not $DryRun -and -not $PSBoundParameters.ContainsKey('TaskName') -and
        (Invoke-Schtasks @('/Query', '/TN', $TaskName)).ExitCode -ne 0 -and
        (Invoke-Schtasks @('/Query', '/TN', 'OpenClaudeWatchdog')).ExitCode -eq 0) {
    $TaskName = 'OpenClaudeWatchdog'
}

switch ($Action) {
    'Install' {
        $ResolvedPython = Resolve-Python $PythonPath
        $UserSid = ''
        if ($isWindowsHost) {
            $UserSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        } else {
            $UserSid = 'S-1-5-21-0-0-0-1000'
        }
        if (-not $UserSid) {
            Stop-Installer 'could not resolve the current user SID.'
        }

        $taskXml = New-TaskXml $ResolvedPython $IntervalSeconds $UserSid
        try {
            [xml]$parsed = $taskXml
            if (-not $parsed.Task) { Stop-Installer 'the generated task definition is empty.' }
        } catch {
            Stop-Installer "the generated task definition is not well-formed XML: $($_.Exception.Message)"
        }

        $xmlPath = Join-Path ([System.IO.Path]::GetTempPath()) (
            'routeyard-watchdog-' + [guid]::NewGuid().ToString('N') + '.xml')
        $createArgs = @('/Create', '/F', '/TN', $TaskName, '/XML', $xmlPath)

        Write-Host "Task: $TaskName"
        Write-Host "Directory: $RepoRoot"
        Write-Host "Interpreter: $ResolvedPython"
        Write-Host "Interval: $IntervalSeconds seconds"
        Write-Host 'Xml:'
        Write-Host $taskXml
        Write-Host "Register: $(Format-SchtasksCommand $createArgs)"
        Write-Host 'Run level: LeastPrivilege (no elevation), logon trigger, no execution time limit.'

        if ($DryRun) {
            Write-Host 'DryRun: schtasks was not called; the task was not created.'
            exit 0
        }

        # schtasks only accepts a Unicode XML file.
        [System.IO.File]::WriteAllText($xmlPath, $taskXml, (New-Object System.Text.UnicodeEncoding($false, $true)))
        try {
            $created = Invoke-Schtasks $createArgs
        } finally {
            Remove-Item -LiteralPath $xmlPath -Force -ErrorAction SilentlyContinue
        }
        if ($created.ExitCode -ne 0) {
            $detail = Get-FirstLine ($created.Error + "`n" + $created.Output)
            if (-not $detail) { $detail = 'no output' }
            Stop-Installer "schtasks /Create failed with exit code $($created.ExitCode): $detail"
        }

        $query = Invoke-Schtasks @('/Query', '/TN', $TaskName, '/XML')
        if ($query.ExitCode -ne 0) {
            Stop-Installer 'schtasks /Create reported success but the task could not be queried.'
        }
        Write-Host "State: present"
        $actionText = Get-TaskAction $query.Output
        if ($actionText) { Write-Host "Action: $actionText" }
        exit 0
    }
    'Uninstall' {
        $queryArgs = @('/Query', '/TN', $TaskName, '/XML')
        $deleteArgs = @('/Delete', '/TN', $TaskName, '/F')

        if ($DryRun) {
            Write-Host "Task: $TaskName"
            Write-Host 'State: unknown (dry run)'
            Write-Host "Delete: $(Format-SchtasksCommand $deleteArgs)"
            Write-Host 'DryRun: schtasks was not called; nothing was removed.'
            exit 0
        }

        $query = Invoke-Schtasks $queryArgs
        if ($query.ExitCode -ne 0) {
            Write-TaskDetails 'absent' ''
            Write-Host 'Nothing to remove.'
            exit 0
        }

        $deleted = Invoke-Schtasks $deleteArgs
        if ($deleted.ExitCode -ne 0) {
            # A task removed between the query and the delete is still success.
            $after = Invoke-Schtasks @('/Query', '/TN', $TaskName)
            if ($after.ExitCode -ne 0) {
                Write-TaskDetails 'absent' ''
                Write-Host 'Nothing to remove.'
                exit 0
            }
            $detail = Get-FirstLine ($deleted.Error + "`n" + $deleted.Output)
            if (-not $detail) { $detail = 'no output' }
            Stop-Installer "schtasks /Delete failed with exit code $($deleted.ExitCode): $detail"
        }

        $verify = Invoke-Schtasks @('/Query', '/TN', $TaskName)
        if ($verify.ExitCode -eq 0) {
            Stop-Installer 'schtasks /Delete reported success but the task is still present.'
        }
        Write-TaskDetails 'absent' ''
        Write-Host 'Removed.'
        exit 0
    }
    'Status' {
        $queryArgs = @('/Query', '/TN', $TaskName, '/XML')

        if ($DryRun) {
            Write-Host "Task: $TaskName"
            Write-Host 'State: unknown (dry run)'
            Write-Host "Query: $(Format-SchtasksCommand $queryArgs)"
            Write-Host 'DryRun: schtasks was not called.'
            exit 0
        }

        $query = Invoke-Schtasks $queryArgs
        if ($query.ExitCode -ne 0) {
            Write-TaskDetails 'absent' ''
            exit 0
        }
        Write-TaskDetails 'present' (Get-TaskAction $query.Output)
        exit 0
    }
}
