[CmdletBinding()]
param([switch]$Tunnel, [int]$Port = 8090)

$ErrorActionPreference = 'Stop'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Venv = Join-Path $Root '.venv'
$Python = Join-Path $Venv 'Scripts\python.exe'
$LocalUrl = "http://127.0.0.1:$Port"
$AppProcess = $null
$TunnelProcess = $null
$PreviousPreviewMonitor = [Environment]::GetEnvironmentVariable('PREVIEW_TELEMETRY_MONITOR', 'Process')
$PreviousPort = [Environment]::GetEnvironmentVariable('PORT', 'Process')

try {
    if (-not (Test-Path $Python)) {
        $PythonLauncher = Get-Command py -ErrorAction SilentlyContinue
        if ($PythonLauncher) {
            & $PythonLauncher.Source -3.11 -m venv $Venv
        } else {
            $SystemPython = Get-Command python -ErrorAction SilentlyContinue
            if (-not $SystemPython) { throw 'Python 3.11 or later is required. Install Python from python.org.' }
            & $SystemPython.Source -m venv $Venv
        }
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the Python virtual environment.' }
    }
    $PythonVersion = & $Python -c 'import sys; print("%s.%s" % sys.version_info[:2])'
    if ($LASTEXITCODE -ne 0 -or [version]$PythonVersion -lt [version]'3.11') {
        throw "Python 3.11 or later is required. Found $PythonVersion."
    }
    & $Python -m pip install --disable-pip-version-check -r (Join-Path $Root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    $PortCheck = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    try { $PortCheck.Start() } catch { throw "Port $Port is already in use. Stop the existing service or select another port." }
    finally { $PortCheck.Stop() }

    $env:PREVIEW_TELEMETRY_MONITOR = 'true'
    $env:PORT = "$Port"
    $Stdout = Join-Path $Venv 'preview.out.log'
    $Stderr = Join-Path $Venv 'preview.err.log'
    $AppArgs = @('"' + (Join-Path $Root 'scripts/local_preview.py') + '"')
    $AppProcess = Start-Process -FilePath $Python -ArgumentList $AppArgs -WorkingDirectory $Root -WindowStyle Hidden -PassThru -RedirectStandardOutput $Stdout -RedirectStandardError $Stderr

    $Deadline = (Get-Date).AddSeconds(180)
    $Healthy = $false
    while ((Get-Date) -lt $Deadline -and -not $AppProcess.HasExited) {
        try {
            $Health = Invoke-RestMethod -Uri "$LocalUrl/health" -TimeoutSec 3
            if ($Health.status -eq 'healthy') { $Healthy = $true; break }
        } catch {}
        Start-Sleep -Seconds 2
    }
    if (-not $Healthy) { throw "Dashboard did not become healthy. Inspect $Stderr" }
    Write-Host "Dashboard is ready: $LocalUrl"

    if ($Tunnel) {
        $ToolsDir = Join-Path $Root '.tools'
        New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
        $Cloudflared = Join-Path $ToolsDir 'cloudflared.exe'
        $RefreshCloudflared = -not (Test-Path $Cloudflared)
        if (-not $RefreshCloudflared) {
            $RefreshCloudflared = (Get-Item -LiteralPath $Cloudflared).LastWriteTimeUtc -lt (Get-Date).ToUniversalTime().AddDays(-30)
        }
        if ($RefreshCloudflared) {
            $Arch = if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -eq 'Arm64') { 'cloudflared-windows-arm64.exe' } else { 'cloudflared-windows-amd64.exe' }
            Write-Host 'Downloading Cloudflare Tunnel client...'
            $TemporaryDownload = "$Cloudflared.download"
            Invoke-WebRequest -Uri "https://github.com/cloudflare/cloudflared/releases/latest/download/$Arch" -OutFile $TemporaryDownload
            & $TemporaryDownload --version | Out-Null
            if ($LASTEXITCODE -ne 0) { Remove-Item -LiteralPath $TemporaryDownload -Force; throw 'Downloaded Cloudflare Tunnel client failed its version check.' }
            Move-Item -LiteralPath $TemporaryDownload -Destination $Cloudflared -Force
        }
        $TunnelLog = Join-Path $Venv 'tunnel.log'
        if (Test-Path $TunnelLog) { Remove-Item -LiteralPath $TunnelLog -Force }
        $TunnelArgs = @('tunnel', '--no-autoupdate', '--url', $LocalUrl)
        $TunnelErr = Join-Path $Venv 'tunnel.err.log'
        $TunnelProcess = Start-Process -FilePath $Cloudflared -ArgumentList $TunnelArgs -WorkingDirectory $Root -WindowStyle Hidden -PassThru -RedirectStandardOutput $TunnelLog -RedirectStandardError $TunnelErr
        Write-Host 'Waiting for the temporary dashboard link...'
        $Deadline = (Get-Date).AddSeconds(90)
        $Link = $null
        while ((Get-Date) -lt $Deadline -and -not $TunnelProcess.HasExited) {
            $Logs = @($TunnelLog, $TunnelErr) | Where-Object { Test-Path $_ }
            if ($Logs) {
                $Match = Select-String -Path $Logs -Pattern 'https://[a-zA-Z0-9-]+\.trycloudflare\.com' | Select-Object -First 1
                if ($Match) { $Link = $Match.Matches[0].Value; break }
            }
            Start-Sleep -Seconds 2
        }
        if (-not $Link) { throw "Tunnel failed to provide a link. Inspect $TunnelLog" }
        Write-Host "Public dashboard link: $Link"
        Write-Host 'Temporary link. Available only while this process runs. Press Ctrl+C to stop.'
    } else {
        Write-Host 'Press Ctrl+C to stop the preview.'
    }

    while (-not $AppProcess.HasExited -and (-not $TunnelProcess -or -not $TunnelProcess.HasExited)) { Start-Sleep -Seconds 2 }
} finally {
    if ($TunnelProcess -and -not $TunnelProcess.HasExited) { Stop-Process -Id $TunnelProcess.Id -Force -ErrorAction SilentlyContinue }
    if ($AppProcess -and -not $AppProcess.HasExited) { Stop-Process -Id $AppProcess.Id -Force -ErrorAction SilentlyContinue }
    [Environment]::SetEnvironmentVariable('PREVIEW_TELEMETRY_MONITOR', $PreviousPreviewMonitor, 'Process')
    [Environment]::SetEnvironmentVariable('PORT', $PreviousPort, 'Process')
}
