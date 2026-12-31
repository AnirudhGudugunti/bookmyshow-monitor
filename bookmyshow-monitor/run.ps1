# Starts the BookMyShow Monitor dashboard at http://127.0.0.1:8787 (Ctrl+C to stop).
# Uses the portable Python in %USERPROFILE%\devtools\python312 if present, else `python` on PATH.
$ErrorActionPreference = 'Continue'
Set-Location (Split-Path -Parent $MyInvocation.MyCommand.Path)
$py = Join-Path $env:USERPROFILE 'devtools\python312\python.exe'
if (-not (Test-Path $py)) { $py = 'python' }
& $py -c "import curl_cffi, Crypto" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Installing Python dependencies...'
    & $py -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }
}
& $py -m server.app
