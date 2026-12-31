' ETFBoard8021 watchdog 无窗口执行器。
' wscript 本身无窗口；Run 的第 2 参 0 = SW_HIDE（进程从一开始就隐藏，不会闪）。
' 计划任务 action 用: wscript.exe "C:\...\watchdog.vbs"
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File ""C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\ensure_server.ps1""", 0, False
