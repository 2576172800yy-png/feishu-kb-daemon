$ErrorActionPreference = "Stop"
$RootDir = Split-Path -Parent $PSScriptRoot
Set-Location $RootDir
$env:PYTHONPATH = Join-Path $RootDir "src"
& (Join-Path $RootDir ".venv\Scripts\python.exe") -m kb_daemon.main @args
