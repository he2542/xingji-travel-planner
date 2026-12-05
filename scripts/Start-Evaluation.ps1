$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
if (Get-NetTCPConnection -LocalPort 5173 -State Listen -ErrorAction SilentlyContinue) { throw '5173 已被占用，请使用已有本地前端或先核对进程。' }
$pythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe'
& $pythonPath "$projectRoot\evaluations\engine.py"
if ($LASTEXITCODE -ne 0) { throw '离线评测失败' }
$nodePath = (Get-Command node.exe).Source
$process = Start-Process -FilePath $nodePath -ArgumentList @('node_modules/vite/bin/vite.js','--host','127.0.0.1') -WorkingDirectory "$projectRoot\frontend" -WindowStyle Hidden -PassThru -RedirectStandardOutput "$projectRoot\outputs\evaluation-vite.log" -RedirectStandardError "$projectRoot\outputs\evaluation-vite-error.log"
@{id=$process.Id;started=$process.StartTime.ToUniversalTime().ToString('o')} | ConvertTo-Json | Set-Content -LiteralPath "$projectRoot\outputs\evaluation-process.json"
Write-Output '本地评测回放：http://127.0.0.1:5173/travel/lab （不启动后端、不读取模型配置）'
