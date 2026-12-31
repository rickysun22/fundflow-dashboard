import io, os, re

ROOT = r"C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd"

# 1) 全工作区找 fetch_netflow / netflow 相关脚本
print("== 找 netflow 脚本 ==")
for dirpath, dirnames, filenames in os.walk(ROOT):
    dirnames[:] = [d for d in dirnames if d not in (".git", "node_modules", "__pycache__")]
    for fn in filenames:
        if "netflow" in fn.lower():
            p = os.path.join(dirpath, fn)
            print(" ", os.path.relpath(p, ROOT), os.path.getsize(p))

# 2) app.js 里的提示条与数据消费逻辑
print("== app.js 净流入相关行 ==")
aj = os.path.join(ROOT, "etf-board-replica", "site", "app.js")
for i, l in enumerate(io.open(aj, encoding="utf-8", errors="replace"), 1):
    if re.search(r"netflow|待更新|净流入|cumdays|data\.js", l):
        print(" ", i, l.rstrip()[:150])
