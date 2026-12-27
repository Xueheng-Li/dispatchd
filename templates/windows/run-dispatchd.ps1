#requires -Version 5.1
<#
.SYNOPSIS
  Static Windows background supervisor loop for dispatchd.
  Relaunches automatically on exit code 75 (planned hot restart) and crashes.
#>
[CmdletBinding()]
param(
    [string]$Binary = "",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8420,
    [string]$ConfigPath = (Join-Path $env:LOCALAPPDATA "dispatchd\config\dispatchd.yaml"),
    [string]$DataDir = (Join-Path $env:LOCALAPPDATA "dispatchd\tasks"),
    [string]$EnvFile = (Join-Path $env:LOCALAPPDATA "dispatchd\config\env"),
    [string]$LogDir = (Join-Path $env:LOCALAPPDATA "dispatchd\logs")
)

$ErrorActionPreference = "Stop"

if (-not $Binary) {
    $cmd = Get-Command dispatchd.exe -ErrorAction SilentlyContinue
    if (-not $cmd) { $cmd = Get-Command dispatchd -ErrorAction SilentlyContinue }
    if ($cmd) {
        $Binary = $cmd.Source
    } else {
        throw "Could not locate dispatchd on PATH. Pass -Binary C:\Path\To\dispatchd.exe."
    }
}

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
$env:DISPATCHD_DATA_DIR = $DataDir

$stdoutLog = Join-Path $LogDir "dispatchd.stdout.log"
$stderrLog = Join-Path $LogDir "dispatchd.stderr.log"
$backoff = 2

function Quote-WinArg([string]$Value) {
    if ($null -eq $Value -or $Value -eq "") { return '""' }
    if ($Value -notmatch '[\s"]') { return $Value }
    $escaped = ($Value -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

while ($true) {
    $argsList = @("serve", "--host", $BindHost, "--port", "$Port")
    if ($ConfigPath -and (Test-Path -LiteralPath $ConfigPath)) {
        $argsList += @("--config", $ConfigPath)
    }
    if ($EnvFile -and (Test-Path -LiteralPath $EnvFile)) {
        $argsList += @("--env-file", $EnvFile)
    }
    $quotedArgs = ($argsList | ForEach-Object { Quote-WinArg $_ }) -join ' '

    $proc = Start-Process -FilePath $Binary `
        -ArgumentList $quotedArgs `
        -NoNewWindow `
        -PassThru `
        -RedirectStandardOutput $stdoutLog `
        -RedirectStandardError $stderrLog
    # Access Handle before WaitForExit so PowerShell 5.1 populates ExitCode reliably (PowerShell #5421).
    $null = $proc.Handle
    $proc.WaitForExit()
    $code = $proc.ExitCode
    $proc.Dispose()

    if ($null -ne $code -and $code -eq 0) {
        break
    }
    if ($null -ne $code -and $code -eq 75) {
        # Exit code 75 signals a planned hot restart; relaunch promptly.
        $backoff = 2
        Start-Sleep -Seconds 2
        continue
    }

    Start-Sleep -Seconds $backoff
    $backoff = [Math]::Min($backoff * 2, 30)
}
