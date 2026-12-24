# Register HGhub Clone to start automatically on Windows logon (or boot if run as Admin).
$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$StartScript = Join-Path $RepoDir "scripts\start-windows.ps1"
$TaskName = "HGhub-Clone"

$IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)

$Arg = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$StartScript`""
$Schedule = if ($IsAdmin) { "ONSTART" } else { "ONLOGON" }

$ok = $false
try {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $Arg
    $trigger = if ($IsAdmin) { New-ScheduledTaskTrigger -AtStartup } else { New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME }
    if ($IsAdmin) {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -User "SYSTEM" -RunLevel Highest -Force | Out-Null
    } else {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Force | Out-Null
    }
    Write-Host "Registered Scheduled Task '$TaskName' ($Schedule)."
    $ok = $true
} catch {
    $ok = $false
}

if (-not $ok) {
    $StartupDir = [Environment]::GetFolderPath("Startup")
    $VbsPath = Join-Path $StartupDir "HGhub-Clone.vbs"
    $ArgEsc = $Arg.Replace('"', '""')
    $Vbs = "CreateObject(`"Wscript.Shell`").Run `"powershell.exe $ArgEsc`", 0, False"
    Set-Content -Path $VbsPath -Value $Vbs -Encoding ASCII
    Write-Host "Registered Startup script at: $VbsPath"
}
