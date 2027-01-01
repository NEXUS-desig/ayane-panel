<#
.SYNOPSIS
    Ayane Panel one-click installer / uninstaller for Windows.

.DESCRIPTION
    Downloads the latest Ayane Panel source (or uses the local checkout when this
    script sits next to panel.py), installs it to -InstallDir, creates config.json
    with a random admin password (or -Password), registers a Scheduled Task
    "AyanePanel" that starts it at logon with highest privileges and starts it now.
    Prints the URL and login once.

.PARAMETER InstallDir
    Where to install the panel. Default: C:\ayane-panel

.PARAMETER Port
    Port to write into a new config.json (0 = keep panel default 8098).
    For an existing config, passing -Port updates its port.

.PARAMETER Password
    Admin password. New config: default is a random 16-character password.
    Existing config: when given, resets the admin password.

.PARAMETER TaskName
    Scheduled Task name. Default: AyanePanel

.PARAMETER NoTask
    Do not create the Scheduled Task (only install files + config; start manually).

.PARAMETER Uninstall
    Remove the Scheduled Task (and stop it). Add -Purge to also delete -InstallDir.

.PARAMETER Purge
    With -Uninstall: also delete the install directory (including config.json/data).

.PARAMETER ZipUrl
    Override the source zip URL (default: GitHub main branch archive).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\install.ps1

.EXAMPLE
    .\install.ps1 -InstallDir "D:\ayane-panel" -Port 8098 -Password "MyPass12345"

.EXAMPLE
    .\install.ps1 -Uninstall -Purge
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "C:\ayane-panel",
    [int]$Port = 0,
    [string]$Password = "",
    [string]$TaskName = "AyanePanel",
    [switch]$NoTask,
    [switch]$Uninstall,
    [switch]$Purge,
    [string]$ZipUrl = "https://github.com/NEXUS-desig/ayane-panel/archive/refs/heads/main.zip"
)

$ErrorActionPreference = 'Stop'

function Write-Step([string]$msg) { Write-Host ("==> " + $msg) -ForegroundColor Yellow }
function Write-Warn([string]$msg) { Write-Host ("warning: " + $msg) -ForegroundColor Yellow }
function Fail([string]$msg) { Write-Host ("error: " + $msg) -ForegroundColor Red; exit 1 }

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $p = New-Object Security.Principal.WindowsPrincipal($id)
    return $p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Find-Python {
    $candidates = @()
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $candidates += @{ Exe = $cmd.Source; Prefix = @() } }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) { $candidates += @{ Exe = $py.Source; Prefix = @('-3') } }
    foreach ($c in $candidates) {
        try {
            $out = & $c.Exe @($c.Prefix) -c "import sys; print(sys.executable); sys.exit(0 if sys.version_info >= (3, 9) else 2)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $path = ($out | Select-Object -First 1).ToString().Trim()
                if ($path) { return $path }
            }
        } catch { }
    }
    return $null
}

function Normalize-Dir([string]$d) {
    if (-not $d) { return $d }
    return $d.TrimEnd('\', '/')
}

$InstallDir = Normalize-Dir $InstallDir
if (-not $InstallDir -or $InstallDir.Length -lt 3 -or $InstallDir -match '^[A-Za-z]:$') {
    Fail "invalid -InstallDir: '$InstallDir'"
}

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------
if ($Uninstall) {
    Write-Step "Removing Scheduled Task '$TaskName' (if present)"
    & schtasks /End /TN $TaskName 2>$null | Out-Null
    & schtasks /Delete /TN $TaskName /F 2>$null | Out-Null
    if ($Purge) {
        if (Test-Path $InstallDir) {
            Write-Step "Deleting $InstallDir"
            Remove-Item -Recurse -Force $InstallDir
        }
    } else {
        Write-Host ("Uninstalled. Files kept in {0} (add -Purge to delete them)." -f $InstallDir)
    }
    exit 0
}

if (-not (Test-Admin) -and -not $NoTask) {
    Fail "Please run PowerShell as Administrator (for the Scheduled Task), or use -NoTask."
}

$python = Find-Python
if (-not $python) {
    Fail "Python 3.9+ not found. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH') and re-run."
}
Write-Step ("Using Python: " + $python)

# ---------------------------------------------------------------------------
# Fetch source: local checkout next to this script, else download the zip
# ---------------------------------------------------------------------------
$localRoot = $null
if ($PSCommandPath) { $localRoot = Split-Path -Parent $PSCommandPath }
$useLocal = $localRoot -and (Test-Path (Join-Path $localRoot 'panel.py')) -and (Test-Path (Join-Path $localRoot 'ayane_panel'))

$tmpRoot = $null
if ($useLocal) {
    Write-Step ("Installing from local checkout: " + $localRoot)
    $srcRoot = $localRoot
} else {
    Write-Step ("Downloading: " + $ZipUrl)
    $tmpRoot = Join-Path $env:TEMP ("ayane-panel-install-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmpRoot -Force | Out-Null
    $zip = Join-Path $tmpRoot 'src.zip'
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $ZipUrl -OutFile $zip -UseBasicParsing
        Expand-Archive -Path $zip -DestinationPath $tmpRoot -Force
    } catch {
        Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue
        Fail ("download/extract failed: " + $_.Exception.Message + " (you can pass -ZipUrl with a mirror/proxy URL)")
    }
    $found = Get-ChildItem -Path $tmpRoot -Directory | Where-Object { Test-Path (Join-Path $_.FullName 'panel.py') } | Select-Object -First 1
    if (-not $found) {
        Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue
        Fail "panel.py not found in downloaded archive"
    }
    $srcRoot = $found.FullName
}

# ---------------------------------------------------------------------------
# Copy files
# ---------------------------------------------------------------------------
Write-Step ("Installing into " + $InstallDir)
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
$excludeTop = @('.git', '.superpowers', 'data', 'config.json')
Get-ChildItem -Path $srcRoot -Force | ForEach-Object {
    if ($excludeTop -contains $_.Name) { return }
    if ($_.Name -eq '__pycache__') { return }
    $dest = Join-Path $InstallDir $_.Name
    if ($_.PSIsContainer) {
        Copy-Item -Path $_.FullName -Destination $dest -Recurse -Force
    } else {
        Copy-Item -Path $_.FullName -Destination $dest -Force
    }
}
if ($tmpRoot) { Remove-Item -Recurse -Force $tmpRoot -ErrorAction SilentlyContinue }

# ---------------------------------------------------------------------------
# Config: config.json in InstallDir
# ---------------------------------------------------------------------------
$config = Join-Path $InstallDir 'config.json'
$panel = Join-Path $InstallDir 'panel.py'
$newConfig = $false
$showPassword = ""

function Set-ConfigPort {
    param([string]$ConfigPath, [int]$PortValue)
    $obj = Get-Content -Path $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $obj.port = $PortValue
    $json = $obj | ConvertTo-Json -Depth 6
    [IO.File]::WriteAllText($ConfigPath, $json + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
}

function New-RandomPassword {
    $chars = [char[]]((48..57) + (65..90) + (97..122))
    $picked = $chars | Get-Random -Count 16
    return (-join $picked)
}

if (-not (Test-Path $config)) {
    if (-not $Password) { $Password = New-RandomPassword }
    & $python $panel --config $config --set-password admin --password $Password | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "failed to create config: $config" }
    $newConfig = $true
    $showPassword = $Password
    if ($Port -gt 0) {
        Set-ConfigPort -ConfigPath $config -Port $Port
    }
    Write-Step ("Created config: " + $config)
} else {
    Write-Step ("Existing config found: " + $config + " (kept)")
    if ($Password) {
        & $python $panel --config $config --set-password admin --password $Password | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "failed to update password" }
        $showPassword = $Password
    }
    if ($Port -gt 0) {
        Set-ConfigPort -ConfigPath $config -Port $Port
    }
}

$effPort = 8098
try {
    $cfgObj = Get-Content -Path $config -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfgObj.port) { $effPort = [int]$cfgObj.port }
} catch { }
$effPort = [string]$effPort

# ---------------------------------------------------------------------------
# Scheduled Task + start
# ---------------------------------------------------------------------------
$started = $false
if ($NoTask) {
    Write-Warn "Skipped Scheduled Task (-NoTask). Start manually: $python `"$panel`" --config `"$config`""
} elseif (-not (Test-Admin)) {
    Write-Warn "Not elevated: skipped Scheduled Task. Re-run PowerShell as Administrator to install the service."
} else {
    $taskScript = Join-Path $InstallDir 'deploy\install-windows-task.ps1'
    if (-not (Test-Path $taskScript)) { Fail "missing task script: $taskScript" }
    Write-Step ("Registering Scheduled Task '" + $TaskName + "'")
    & powershell -NoProfile -ExecutionPolicy Bypass -File $taskScript -PythonPath $python -PanelPath $panel -TaskName $TaskName
    if ($LASTEXITCODE -ne 0) { Fail "failed to register Scheduled Task $TaskName" }
    & schtasks /Run /TN $TaskName 2>$null | Out-Null
    $started = $true
    Write-Step "Waiting for the panel to become ready ..."
    $ok = $false
    for ($i = 0; $i -lt 20; $i++) {
        try {
            $r = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/api/health" -f $effPort) -UseBasicParsing -TimeoutSec 2
            if ($r.StatusCode -eq 200) { $ok = $true; break }
        } catch { }
        Start-Sleep -Seconds 1
    }
    if (-not $ok) { Write-Warn ("Panel did not answer on http://127.0.0.1:{0}/api/health yet — check: schtasks /Query /TN {1} /V /FO LIST" -f $effPort, $TaskName) }
}

Write-Host ""
Write-Host "============================================================"
Write-Host " Ayane Panel installed"
Write-Host "============================================================"
Write-Host ("  URL:      http://localhost:{0}/" -f $effPort)
Write-Host "  Username: admin"
if ($showPassword) {
    Write-Host ("  Password: {0}   (shown once - save it now)" -f $showPassword)
} elseif ($newConfig) {
    Write-Host "  Password: (set by you)"
} else {
    Write-Host "  Password: (unchanged - existing config)"
}
Write-Host ("  Folder:   " + $InstallDir)
Write-Host ("  Config:   " + $config)
if ($started) {
    Write-Host ("  Task:     schtasks /Query /TN {0} /V /FO LIST   (runs at logon, highest privileges)" -f $TaskName)
} else {
    Write-Host ("  Start:    {0} `"{1}`" --config `"{2}`"" -f $python, $panel, $config)
}
Write-Host ("  Uninstall: .\install.ps1 -Uninstall [-Purge]")
Write-Host ""
