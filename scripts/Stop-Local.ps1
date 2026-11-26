$ErrorActionPreference='Stop'
$projectRoot=Split-Path -Parent $PSScriptRoot
$receipt=Join-Path $projectRoot 'outputs\processes.json'
if (-not (Test-Path -LiteralPath $receipt)) { Write-Output '没有本项目的进程记录'; return }
foreach($record in (Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json)) {
    $process=Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($process -and $process.StartTime.ToUniversalTime().ToString('o') -eq $record.started) {
        $commandLine=(Get-CimInstance Win32_Process -Filter "ProcessId=$($record.id)").CommandLine
        if($commandLine -match 'uvicorn|vite') { Stop-Process -Id $record.id }
    }
}
Remove-Item -LiteralPath $receipt
Write-Output '行迹本地服务已停止'
