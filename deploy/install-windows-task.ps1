<#
.SYNOPSIS
    Install (or remove) the Ayane Panel Windows Scheduled Task.

.DESCRIPTION
    Creates a Scheduled Task named "AyanePanel" (default) that starts the panel
    at logon of the current user with the highest privileges available
    (schtasks /SC ONLOGON /RL HIGHEST), so the panel runs inside the logged-on
    administrator session.

    Why ONLOGON + HIGHEST is the default:
      - Startup items (HKCU\Software\Microsoft\Windows\CurrentVersion\Run),
        user-scoped modules and the web terminal all act on the logged-on
        administrator account.
      - ConPTY (the full interactive web terminal) needs an interactive
        session; with ONLOGON it works (Windows 10 1809+). Without an
        interactive session the terminal falls back to a line-by-line
        PowerShell pipe.
      - Scheduled tasks created from the panel and the cleanup of Startup
        entries work against that same administrator account.

    Headless / SYSTEM alternative (only when nobody logs on interactively):
      schtasks --% /Create /TN AyanePanel /SC ONSTART /RU SYSTEM /RL HIGHEST /TR "\"C:\Python311\python.exe\" \"C:\ayane-panel\panel.py\"" /F
      Notes on the --% token:
        - This file is a PowerShell script, so the example above is written for
          PowerShell: the --% stop-parsing token passes everything after it to
          schtasks verbatim. Without --%, PowerShell consumes the \" escapes
          itself and /TR ends up as a lone backslash (broken).
        - From cmd.exe use the same command without --% (\" is the usual
          cmd.exe / C runtime escaping there).
      With SYSTEM:
        - HKCU Run startup items and other per-user data belong to the SYSTEM
          profile, not to your account;
        - The web terminal runs in session 0: ConPTY requires an interactive
          session, so it falls back to pipe mode (no vim/htop/top style
          full-screen programs);
        - Scheduled tasks created from the panel run as SYSTEM by default.
      Use -SC ONSTART /RU SYSTEM only on a headless server.

    Requirements:
      - Run from an elevated PowerShell ("Run as administrator") on the
        administrator account that logs on to this machine.
      - Before installing, start the panel once in a console or run
        "panel.py --set-password". The first start generates a random admin
        password and prints it only once; the Scheduled Task has no visible
        console, so that password would otherwise be lost.

    Note: python.exe opens a console window at logon. Pass
    -PythonPath "...\pythonw.exe" to start without a window (stdout/stderr
    are then discarded).

.PARAMETER PythonPath
    Full path to python.exe / pythonw.exe / py.exe. Default: the first working
    Python 3.9+ found via Get-Command python, then Get-Command py (used as
    "py -3").

.PARAMETER PanelPath
    Full path to panel.py. Default: panel.py in the parent folder of this
    script (the repository root).

.PARAMETER TaskName
    Scheduled Task name. Default: AyanePanel.

.PARAMETER Uninstall
    Delete the Scheduled Task instead of creating it.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\install-windows-task.ps1

.EXAMPLE
    .\deploy\install-windows-task.ps1 -PythonPath "C:\Python311\pythonw.exe" -PanelPath "C:\ayane-panel\panel.py"

.EXAMPLE
    .\deploy\install-windows-task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$PythonPath = "",
    [string]$PanelPath = "",
    [string]$TaskName = "AyanePanel",
    [switch]$Uninstall
)

# Keep native commands (schtasks.exe) non-terminating when they write to
# stderr; this script checks their exit codes explicitly instead.
$ErrorActionPreference = 'Continue'

#region helpers

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-PythonCandidate {
    param(
        [string]$Exe,
        [string[]]$PrefixArgs = @()
    )
    try {
        $probe = 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)'
        # Pipe an empty stdin so a wrong/interactive executable cannot block forever.
        '' | & $Exe @PrefixArgs -c $probe 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    }
    catch {
        return $false
    }
}

function Resolve-Python {
    param([string]$ExplicitPath)

    if ($ExplicitPath) {
        if (-not (Test-Path -LiteralPath $ExplicitPath -PathType Leaf)) {
            throw "Python executable not found: $ExplicitPath"
        }
        $full = (Resolve-Path -LiteralPath $ExplicitPath).Path
        $leaf = [IO.Path]::GetFileName($full).ToLowerInvariant()
        $prefix = @()
        if ($leaf -eq 'py.exe') {
            $prefix = @('-3')
        }
        elseif ($leaf -notmatch '^(python|pythonw|pypy)[0-9.]*\.exe$') {
            throw "Not a Python executable: $full (expected python.exe, pythonw.exe, py.exe or pypy*.exe)."
        }
        if (-not (Test-PythonCandidate -Exe $full -PrefixArgs $prefix)) {
            throw "Not a working Python 3.9+ executable: $full"
        }
        return [pscustomobject]@{ Exe = $full; Prefix = $prefix }
    }

    $candidates = @()
    $pythonCmds = @(Get-Command python -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $pythonCmds) {
        $candidates += [pscustomobject]@{ Exe = $cmd.Source; Prefix = @() }
    }
    $pyCmd = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pyCmd) {
        $candidates += [pscustomobject]@{ Exe = $pyCmd.Source; Prefix = @('-3') }
    }

    foreach ($cand in $candidates) {
        if (Test-PythonCandidate -Exe $cand.Exe -PrefixArgs $cand.Prefix) {
            return $cand
        }
    }
    throw 'Python 3.9+ not found. Install Python from https://www.python.org/downloads/ (tick "Add python.exe to PATH") or pass -PythonPath.'
}

function Edit-ScheduledTask {
    param(
        [string]$Schtasks,
        [string[]]$SchtasksArgs
    )
    $proc = Start-Process -FilePath $Schtasks -ArgumentList $SchtasksArgs -NoNewWindow -Wait -PassThru
    if ($null -eq $proc) {
        throw "Failed to start $Schtasks."
    }
    return $proc.ExitCode
}

#endregion helpers

#region main

if (-not (Test-IsAdmin)) {
    throw 'Administrator privileges are required. Right-click Windows PowerShell, choose "Run as administrator", then run this script again.'
}

if ($TaskName -notmatch '^[A-Za-z0-9_.\- ]{1,64}$' -or $TaskName.Trim() -ne $TaskName -or $TaskName -eq '.' -or $TaskName -eq '..') {
    throw "Invalid -TaskName '$TaskName'. Use 1-64 letters, digits, spaces, '.', '_' or '-'."
}

$schtasks = Join-Path $env:SystemRoot 'System32\schtasks.exe'
if (-not (Test-Path -LiteralPath $schtasks)) {
    $schtasks = 'schtasks.exe'
}

if ($Uninstall) {
    & $schtasks /Query /TN $TaskName 2>$null | Out-Null
    $exists = ($LASTEXITCODE -eq 0)
    if (-not $exists) {
        Write-Host "Scheduled Task '$TaskName' does not exist; nothing to remove."
        exit 0
    }
    $deleteArgs = @('/Delete', '/TN', ('"' + $TaskName + '"'), '/F')
    $code = Edit-ScheduledTask -Schtasks $schtasks -SchtasksArgs $deleteArgs
    if ($code -ne 0) {
        throw "schtasks /Delete failed with exit code $code."
    }
    Write-Host "Removed Scheduled Task '$TaskName'."
    exit 0
}

# Resolve panel.py (default: repository root = parent of deploy\).
$repoDir = (Get-Location).Path
if ($PSScriptRoot) {
    $repoDir = Split-Path -Parent $PSScriptRoot
}
if (-not $PanelPath) {
    $PanelPath = Join-Path $repoDir 'panel.py'
}
if (-not (Test-Path -LiteralPath $PanelPath -PathType Leaf)) {
    throw "panel.py not found: $PanelPath. Pass -PanelPath <full path to panel.py>."
}
$PanelPath = (Resolve-Path -LiteralPath $PanelPath).Path
$PanelDir = Split-Path -Parent $PanelPath

$py = Resolve-Python -ExplicitPath $PythonPath

# Command line stored in the task, e.g.  "C:\Python311\python.exe" "C:\ayane-panel\panel.py"
# (or  "C:\Windows\py.exe" -3 "C:\ayane-panel\panel.py"  when only the py launcher is available).
$inner = '"' + $py.Exe + '"'
if ($py.Prefix.Count -gt 0) {
    $inner = $inner + ' ' + ($py.Prefix -join ' ')
}
$inner = $inner + ' "' + $PanelPath + '"'

# /TR takes the command line as one argument. Escape its inner quotes so the
# Windows command-line parser hands  "/TR"  the value
#   "C:\Python311\python.exe" "C:\ayane-panel\panel.py"
# unchanged, including paths with spaces.
$trArg = '"' + $inner.Replace('"', '\"') + '"'
$createArgs = @(
    '/Create',
    '/TN', ('"' + $TaskName + '"'),
    '/SC', 'ONLOGON',
    '/RL', 'HIGHEST',
    '/TR', $trArg,
    '/F'
)
$code = Edit-ScheduledTask -Schtasks $schtasks -SchtasksArgs $createArgs
if ($code -ne 0) {
    throw "schtasks /Create failed with exit code $code. Make sure this PowerShell window is elevated (Run as administrator)."
}

$pyDisplay = '"' + $py.Exe + '"'
if ($py.Prefix.Count -gt 0) {
    $pyDisplay = $pyDisplay + ' ' + ($py.Prefix -join ' ')
}
$display = $pyDisplay + ' "' + $PanelPath + '"'

Write-Host ''
Write-Host "Scheduled Task '$TaskName' installed."
Write-Host "  Command   : $inner"
Write-Host '  Trigger   : at logon of the current user, highest privileges (interactive session)'
Write-Host ("  Start now : schtasks /Run /TN `"$TaskName`"")
Write-Host ("  Web UI    : http://127.0.0.1:8098  (default host/port in config.json)")
Write-Host "  Uninstall : run this script again with -Uninstall  (or: $TaskName in Task Scheduler)"
Write-Host ''

$configPath = Join-Path $PanelDir 'config.json'
if (-not (Test-Path -LiteralPath $configPath)) {
    Write-Warning ("config.json was not found next to panel.py ($configPath). The first start generates a random 16-character admin password and prints it only once; started from the Scheduled Task that output is lost. Start the panel once in a console, or set a password first:`n  $display`n  $display --set-password")
}

#endregion main
