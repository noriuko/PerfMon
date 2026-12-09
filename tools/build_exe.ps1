<#
.SYNOPSIS
    Builds a single-file portable PerfMon.exe bundling PresentMon,
    LibreHardwareMonitor (CPU/GPU sensors), custom app icon, and UAC elevation
    into dist\PerfMon.exe.
#>

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = Get-Location }
Set-Location $Root

$PyInstaller = Join-Path $Root ".venv\Scripts\pyinstaller.exe"
if (-not (Test-Path $PyInstaller)) {
    Write-Error "PyInstaller not found in .venv\Scripts\. Run: .\.venv\Scripts\pip.exe install pyinstaller"
}

$AddArgs = @()

# 1. Bundle PresentMon CLI
$PresentMon = Get-ChildItem -Path (Join-Path $Root "tools") -Filter "PresentMon*.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($PresentMon) {
    Write-Host "Bundling PresentMon       : $($PresentMon.Name)" -ForegroundColor Cyan
    $AddArgs += @("--add-binary", "$($PresentMon.FullName);tools")
} else {
    Write-Warning "No PresentMon*.exe found in tools\"
}

# 2. Bundle LibreHardwareMonitor (CPU temps, per-core clocks, fallback GPU sensors)
$LhmDir = Join-Path $Root "tools\lhm"
if (Test-Path (Join-Path $LhmDir "LibreHardwareMonitor.exe")) {
    Write-Host "Bundling LibreHardwareMon : tools\lhm" -ForegroundColor Cyan
    $AddArgs += @("--add-data", "$LhmDir;tools\lhm")
} else {
    Write-Warning "tools\lhm\LibreHardwareMonitor.exe not found"
}

# 3. Bundle RTSS (optional Full-Screen Mode OSD; only started when enabled)
$RtssDir = Join-Path $Root "tools\rtss"
if (Test-Path (Join-Path $RtssDir "RTSS.exe")) {
    Write-Host "Bundling RTSS             : tools\rtss" -ForegroundColor Cyan
    $AddArgs += @("--add-data", "$RtssDir;tools\rtss")
} else {
    Write-Host "RTSS not in tools\rtss    : Copy RivaTuner Statistics Server folder into tools\rtss\ to bundle it (or install RTSS on the laptop)." -ForegroundColor DarkGray
}

# 4. Custom multi-resolution app icon
$IconPath = Join-Path $Root "assets\perfmon.ico"
if (Test-Path $IconPath) {
    Write-Host "Applying custom icon      : assets\perfmon.ico" -ForegroundColor Cyan
    $AddArgs += @("--icon", $IconPath, "--add-data", "$IconPath;assets")
}

Write-Host "`nBuilding all-in-one dist\PerfMon.exe..." -ForegroundColor Yellow

$Args = @(
    "--noconfirm",
    "--clean",
    "--onefile",
    "--windowed",
    "--uac-admin",
    "--name", "PerfMon",
    "--hidden-import", "pynvml",
    "--hidden-import", "psutil",
    "--exclude-module", "pytest",
    "--exclude-module", "IPython"
) + $AddArgs + @("main.py")

& $PyInstaller @Args

if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller build failed with exit code $LASTEXITCODE"
}

$OutExe = Join-Path $Root "dist\PerfMon.exe"
if (Test-Path $OutExe) {
    $SizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 1)
    Write-Host "`nBuild succeeded: $OutExe ($SizeMB MB)" -ForegroundColor Green
}
