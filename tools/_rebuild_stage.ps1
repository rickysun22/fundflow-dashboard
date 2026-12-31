$root = "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica"
Set-Location $root
$stage = ".zcode-site\stage"
if (Test-Path "$stage\site") { Remove-Item -Recurse -Force "$stage\site" }
Copy-Item -Recurse -Force "site" "$stage\site"
Copy-Item -Force "server.py" "$stage\server.py"
$a = (Get-FileHash "server.py" -Algorithm SHA256).Hash
$b = (Get-FileHash "$stage\server.py" -Algorithm SHA256).Hash
Write-Host ("server.py hash match=" + ($a -eq $b))
Write-Host ("stage has data/=" + (Test-Path "$stage\data") + " mxkey=" + (Test-Path "$stage\mx_key.txt") + " relaycfg=" + (Test-Path "$stage\relay_config.json"))
$sh = Get-Content "$stage\start.sh" -Raw
Write-Host ("start.sh TZ=" + ($sh -match "export TZ=Asia/Shanghai") + " PWD=" + ($sh -match "ETF_BOARD_PWD"))
Write-Host ("stage top: " + ((Get-ChildItem $stage -Name) -join ', '))
