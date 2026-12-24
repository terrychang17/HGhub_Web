# Stop HGhub proxy (8080) and web (8081) background processes.
$procs = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^python' -and ($_.CommandLine -match 'proxy[\\/]server\.py|web[\\/]server\.py')
}
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
