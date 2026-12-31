# -*- coding: utf-8 -*-
"""重算策略命中：AC_RULE_VERSION 变更后，对 rv 过期的日期重算 picks（纯本地，只读 market 文件）。

用法:
    python tools/recompute_picks.py            # 重算所有 picks rv 过期的日期
    python tools/recompute_picks.py 2026-11-24 2026-11-23   # 指定日期

与服务守护配合：停服务 → 跑本工具 → 起服务（nurse 之后按新 rv 接管）。
"""
import importlib.util
import json
import os
import sys

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("server", os.path.join(PROJ, "server.py"))
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

picks = json.load(open(os.path.join(PROJ, "data", "auction_picks.json"), encoding="utf-8"))
args = [a for a in sys.argv[1:]]
if args:
    days = sorted(args)
else:
    days = sorted(d for d, rec in picks.items() if rec.get("rv") != srv.AC_RULE_VERSION)
if not days:
    print("无 rv 过期的日期（当前 AC_RULE_VERSION=%d）" % srv.AC_RULE_VERSION)
    sys.exit(0)

for d in days:
    mkt = srv._json_load(os.path.join(srv.AC_MARKET_DIR, d + ".json"), {})
    if not mkt.get("rows"):
        print("%s: 无 market 文件/无行，跳过" % d)
        continue
    srv._ac_compute_picks(d)
    p = (json.load(open(os.path.join(PROJ, "data", "auction_picks.json"), encoding="utf-8"))
         .get(d, {}).get("picks") or {})
    summary = {sid: [x.get("n") or x.get("c") for x in lst] for sid, lst in p.items() if lst}
    print("%s: 完成 → %s" % (d, json.dumps(summary, ensure_ascii=False)))
