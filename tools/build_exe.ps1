<#
.SYNOPSIS
    Builds a single-file portable PerfMon.exe using PerfMon.spec, which bundles
    PresentMon, filtered Windows-only LibreHardwareMonitor binaries, filtered
    RTSS runtime files (excluding SDK/Redist/Docs), custom app icon, and UAC
    elevation into dist\PerfMon.exe.
#>

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
if (-not $Root) { $Root = Get-Location }
Set-Location $Root

$PyInstaller = Join-Path $Root ".venv\Scripts\pyinstaller.exe"
if (-not (Test-Path $PyInstaller)) {
    Write-Error "PyInstaller not found in .venv\Scripts\. Run: .\.venv\Scripts\pip.exe install pyinstaller"
}

$SpecPath = Join-Path $Root "PerfMon.spec"
Write-Host "`nBuilding filtered all-in-one dist\PerfMon.exe via PerfMon.spec..." -ForegroundColor Yellow

& $PyInstaller --noconfirm --clean $SpecPath

if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller build failed with exit code $LASTEXITCODE"
}

$OutExe = Join-Path $Root "dist\PerfMon.exe"
if (Test-Path $OutExe) {
    $SizeMB = [math]::Round((Get-Item $OutExe).Length / 1MB, 1)
    Write-Host "`nBuild succeeded: $OutExe ($SizeMB MB)" -ForegroundColor Green
}
