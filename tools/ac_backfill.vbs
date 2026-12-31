' Auction main-net 16:30 backfill, windowless host (wscript): hidden(0) + wait(True).
' Runs persistent tools\ac_backfill.py (replaces the dead %TEMP%\ac_probe\backfill.vbs).
' stdout/stderr appended to data\ac_backfill_run.log; no console flash.
Set sh = CreateObject("Wscript.Shell")
cmd = "cmd /c C:\Users\ricky.sun\AppData\Local\Microsoft\WindowsApps\python.exe -I C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\tools\ac_backfill.py >> C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\data\ac_backfill_run.log 2>&1"
sh.Run cmd, 0, True
