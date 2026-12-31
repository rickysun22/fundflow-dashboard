@echo off
rem 12-03 09:30 one-shot auction verify: run verify_ac_1203.py, append output to log
cd /d "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica"
set PYTHONIOENCODING=utf-8
"C:\Users\ricky.sun\AppData\Local\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0\python.exe" "tools\verify_ac_1203.py" >> "C:\Users\ricky.sun\AppData\Local\Temp\ac_probe\verify_ac_1203.log" 2>&1
