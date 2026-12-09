$ErrorActionPreference = 'Stop'
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
Set-Location -LiteralPath $ProjectRoot

py -3.12 -m venv .venv
& '.\.venv\Scripts\python.exe' -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if (Test-Path -LiteralPath '.\requirements.lock') {
    $RequirementsFile = '.\requirements.lock'
} elseif (Test-Path -LiteralPath '.\requirements.txt') {
    $RequirementsFile = '.\requirements.txt'
} else {
    throw 'No se encontro requirements.lock ni requirements.txt.'
}

& '.\.venv\Scripts\python.exe' -m pip install -r $RequirementsFile
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& '.\.venv\Scripts\python.exe' -m pip install --no-deps -e .
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host 'Instalacion terminada. Copie .env.example a .env y complete la configuracion privada.'

