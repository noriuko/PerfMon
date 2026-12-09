<#
.SYNOPSIS
    Checks or downloads optional external tools for PerfMon:
      - Intel PresentMon CLI (anti-cheat-safe ETW game FPS & frame-time capture)
      - LibreHardwareMonitorLib.dll (ring-0 CPU temperature & per-core clock sensors)
#>

param(
    [switch]$DownloadPresentMon,
    [switch]$DownloadLHM
)

$ErrorActionPreference = "Stop"
$ToolsDir = Join-Path $PSScriptRoot "."

Write-Host "=== PerfMon Optional External Tools Helper ===" -ForegroundColor Cyan

# Check current status
$pm = Get-ChildItem -Path $ToolsDir -Filter "PresentMon*.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
$lhm = Get-ChildItem -Path $ToolsDir -Filter "LibreHardwareMonitorLib.dll" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
$rtssLocal = Join-Path $ToolsDir "rtss\RTSS.exe"
$rtssSys = "C:\Program Files (x86)\RivaTuner Statistics Server\RTSS.exe"
$rtssFound = if (Test-Path $rtssLocal) { $rtssLocal } elseif (Test-Path $rtssSys) { $rtssSys } else { $null }

Write-Host ("PresentMon CLI            : " + ($(if ($pm) { $pm.FullName } else { "Not found in tools\" })))
Write-Host ("LibreHardwareMonitorLib   : " + ($(if ($lhm) { $lhm.FullName } else { "Not found in tools\" })))
Write-Host ("RTSS (Full-Screen OSD)    : " + ($(if ($rtssFound) { $rtssFound } else { "Not found (optional — copy RTSS folder into tools\rtss\ to bundle)" })))

if ($DownloadPresentMon) {
    Write-Host "`nFetching latest Intel PresentMon release from GitHub..." -ForegroundColor Yellow
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/GameTechDev/PresentMon/releases/latest" -Headers @{ "User-Agent" = "PerfMon-Setup" }
    $asset = $release.assets | Where-Object { $_.name -match "PresentMon-.*-x64\.exe$" } | Select-Object -First 1
    if (-not $asset) {
        $asset = $release.assets | Where-Object { $_.name -match "\.exe$" } | Select-Object -First 1
    }
    if ($asset) {
        $dest = Join-Path $ToolsDir $asset.name
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $dest
        Write-Host "Downloaded PresentMon to $dest" -ForegroundColor Green
    } else {
        Write-Warning "Could not locate PresentMon x64 exe in latest release. Download manually from https://github.com/GameTechDev/PresentMon/releases"
    }
}

if ($DownloadLHM) {
    Write-Host "`nFetching latest LibreHardwareMonitor release from GitHub..." -ForegroundColor Yellow
    $release = Invoke-RestMethod -Uri "https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest" -Headers @{ "User-Agent" = "PerfMon-Setup" }
    $asset = $release.assets | Where-Object { $_.name -match "\.zip$" } | Select-Object -First 1
    if ($asset) {
        $zipPath = Join-Path $ToolsDir $asset.name
        $extractDir = Join-Path $ToolsDir "lhm"
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zipPath
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force
        Remove-Item $zipPath -Force
        Write-Host "Extracted LibreHardwareMonitor into $extractDir" -ForegroundColor Green
        Write-Host "Note: For direct DLL loading, install pythonnet and run PerfMon as Administrator," -ForegroundColor Gray
        Write-Host "      OR launch LibreHardwareMonitor.exe with Options -> Remote Web Server -> Run (port 8085)." -ForegroundColor Gray
    } else {
        Write-Warning "Could not locate LibreHardwareMonitor zip in latest release. Download manually from https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases"
    }
}

if (-not $DownloadPresentMon -and -not $DownloadLHM) {
    Write-Host "`nUsage:" -ForegroundColor Gray
    Write-Host "  .\tools\setup_externals.ps1 -DownloadPresentMon"
    Write-Host "  .\tools\setup_externals.ps1 -DownloadLHM"
}
