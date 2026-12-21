param([switch]$SkipInstall)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $projectRoot
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) {
    $basePython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
    if (-not (Test-Path -LiteralPath $basePython)) { throw '请先用 Python 3.12 创建 .venv：py -3.12 -m venv .venv' }
    & $basePython -m venv .venv
}
if (-not $SkipInstall) {
    & $pythonPath -m pip install -r backend\requirements.lock
    if ($LASTEXITCODE -ne 0) { throw 'Python 依赖安装失败' }
    Push-Location frontend
    try { & npm.cmd ci --no-audit --no-fund; if ($LASTEXITCODE -ne 0) {throw '前端依赖安装失败'} } finally { Pop-Location }
    & $pythonPath scripts\export_schema.py
    Push-Location frontend
    try { & npm.cmd run api:types; if ($LASTEXITCODE -ne 0) {throw '接口类型生成失败'} } finally { Pop-Location }
}
$occupied = Get-NetTCPConnection -LocalPort 8130,5173 -State Listen -ErrorAction SilentlyContinue
if ($occupied) { throw '8130 或 5173 端口已有服务，请先核对或执行 Stop-Local.ps1' }
$backend = Start-Process -FilePath $pythonPath -ArgumentList @('-m','uvicorn','app.main:app','--app-dir','backend','--host','127.0.0.1','--port','8130','--no-proxy-headers') -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput "$projectRoot\outputs\backend.log" -RedirectStandardError "$projectRoot\outputs\backend-error.log"
$nodePath=(Get-Command node.exe).Source
$frontend = Start-Process -FilePath $nodePath -ArgumentList @('node_modules/vite/bin/vite.js','--host','127.0.0.1') -WorkingDirectory "$projectRoot\frontend" -WindowStyle Hidden -PassThru -RedirectStandardOutput "$projectRoot\outputs\frontend.log" -RedirectStandardError "$projectRoot\outputs\frontend-error.log"
@(@{id=$backend.Id;started=$backend.StartTime.ToUniversalTime().ToString('o')},@{id=$frontend.Id;started=$frontend.StartTime.ToUniversalTime().ToString('o')}) | ConvertTo-Json | Set-Content -LiteralPath "$projectRoot\outputs\processes.json"
Write-Output '行迹已启动：http://127.0.0.1:5173/travel/'
