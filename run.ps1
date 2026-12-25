# Starts the Call Analysis Module locally (creates the venv on first run).
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment..."
    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
}
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example - fill in the Data Portal credentials."
}

$port = 3007
$line = Select-String -Path ".env" -Pattern '^\s*APP_PORT\s*=\s*(\d+)' | Select-Object -First 1
if ($line) { $port = [int]$line.Matches[0].Groups[1].Value }

Write-Host "Call Analysis Module on http://localhost:$port"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port $port
