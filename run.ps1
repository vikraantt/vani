# Start the SEO Call Assistant and open it in the browser.
Set-Location $PSScriptRoot
$port = 8765
if (Test-Path .env) {
    $line = Select-String -Path .env -Pattern '^PORT=(\d+)' | Select-Object -First 1
    if ($line) { $port = $line.Matches[0].Groups[1].Value }
}
Start-Process "http://127.0.0.1:$port"
& .\.venv\Scripts\python.exe -m uvicorn app.server:app --host 127.0.0.1 --port $port
