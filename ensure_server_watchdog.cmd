@echo off
rem 8021 watchdog for scheduled task ETFBoard8021
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\ensure_server.ps1" >> "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica\ensure_server_task.log" 2>&1
