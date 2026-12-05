$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$recordPath = Join-Path $projectRoot 'outputs\evaluation-process.json'
if (-not (Test-Path -LiteralPath $recordPath)) { return }
$record = Get-Content -LiteralPath $recordPath -Raw | ConvertFrom-Json
$process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
if ($process -and $process.StartTime.ToUniversalTime().ToString('o') -eq $record.started) { Stop-Process -Id $process.Id }
Remove-Item -LiteralPath $recordPath
