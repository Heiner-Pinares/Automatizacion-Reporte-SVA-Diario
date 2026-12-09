$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $ProjectRoot

& '.\.venv\Scripts\python.exe' -m sva_report scheduled
exit $LASTEXITCODE

