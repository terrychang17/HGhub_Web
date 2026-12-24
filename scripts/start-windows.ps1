# Start HGhub proxy (8080) and web (8081) in the background on Windows.
$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$LogDir = Join-Path $RepoDir "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $PythonExe) {
    $PythonExe = "C:\Users\Terry\AppData\Local\Programs\Python\Python314\python.exe"
}

$GitBin = "C:\Program Files\Git\usr\bin"
if ((Test-Path $GitBin) -and ($env:PATH -notlike "*$GitBin*")) {
    $env:PATH = "$env:PATH;$GitBin"
}

function Test-PortListening([int]$Port) {
    $hits = netstat -ano | Select-String "0\.0\.0\.0:$Port\s+.*LISTENING|127\.0\.0\.1:$Port\s+.*LISTENING"
    return [bool]$hits
}

if (-not (Test-PortListening 8080)) {
    Start-Process -FilePath $PythonExe `
        -ArgumentList "`"$RepoDir\proxy\server.py`"" `
        -WorkingDirectory $RepoDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "proxy.out.log") `
        -RedirectStandardError (Join-Path $LogDir "proxy.err.log")
    Start-Sleep -Milliseconds 500
}

if (-not (Test-PortListening 8081)) {
    Start-Process -FilePath $PythonExe `
        -ArgumentList "`"$RepoDir\web\server.py`"" `
        -WorkingDirectory $RepoDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "web.out.log") `
        -RedirectStandardError (Join-Path $LogDir "web.err.log")
    Start-Sleep -Milliseconds 500
}
