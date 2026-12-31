@echo off
rem ETF资金看板 · 单实例启动（8021）—— 登录自启任务 ETFBoard8021 调用本文件
rem 手动管理：双击运行即启动；停止=任务管理器结束 python3.13；改局域网访问见下
rem 局域网/手机访问：把下面 start 行末尾加上  --host 0.0.0.0  （看板有密码保护）
cd /d "C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica"
start "ETF看板 8021" /min python3.13 -u server.py
