# 8021 看板服务守护：端口不响应才启动（幂等，可高频调用）。
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File ensure_server.ps1
$port = 8021
$wlog = "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\ensure_server.log"
function Log($msg) { Add-Content -Path $wlog -Value ("[" + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + "] " + $msg) }
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$port/" -ErrorAction Stop
    Log ("8021 alive (HTTP " + $r.StatusCode + "), skip")
    exit 0
} catch {
    Log "8021 down, starting server..."
}
$py  = "C:\Users\ricky.sun\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\pythonw.exe"
$cwd = "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica"
$procs = Get-CimInstance Win32_Process -Filter "Name='python3.13.exe' or Name='python.exe' or Name='pythonw3.13.exe' or Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like '*server.py*' -and $_.CommandLine -notlike '*ensure_server*' }
if ($procs) {
    # 有 server.py 进程但端口不通（加载了坏代码/半死）→ 杀掉再拉
    foreach ($pp in $procs) { Stop-Process -Id $pp.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
}
Start-Process -FilePath $py -ArgumentList "-u", "server.py" -WorkingDirectory $cwd `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $cwd "server_run.log") `
    -RedirectStandardError  (Join-Path $cwd "server_err.log")
Start-Sleep -Seconds 8
try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 8 "http://127.0.0.1:$port/" -ErrorAction Stop
    Log ("8021 up: HTTP " + $r.StatusCode)
} catch {
    Log ("8021 still down: " + $_.Exception.Message)
    exit 1
}
