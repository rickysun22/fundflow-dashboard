#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/fetch_sector_minute.py —— 一键采集板块级分钟资金流真值并落盘定局存档

2026-12-25 实测：东财 push2.eastmoney.com 的
  /api/qt/stock/fflow/kline/get?secid=90.BKxxxx&klt=1
直接返回板块级 239~240 条分钟累计五档（主力/小单/中单/大单/超大单），
无需再按「Top10 成分股」聚合 220 次请求。

本机出口被东财 WAF 临时限流时，可换网络/等解封后运行本脚本：
  python tools/fetch_sector_minute.py
成功后写入 data/sector_ff/{today}.json，网页端 /api/sector/ffcurves 直读该存档，
立刻显示完整分钟级板块资金流（真实口径），无需重启服务。
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import server  # noqa: E402


def main():
    t0 = time.time()
    secs = json.loads(server.cached_json("sector:list", 30, server.up_em_sectors)).get("sectors") or []
    need = server.SECTOR_CURVE_UP + server.SECTOR_CURVE_DOWN
    picks = secs if len(secs) < need else secs[:server.SECTOR_CURVE_UP] + secs[-server.SECTOR_CURVE_DOWN:]
    print("板块候选:", len(picks), "（直连模式：1 请求/板块）", flush=True)
    out, date, last = server._sector_ff_direct_curves(picks)
    if len(out) < 18:
        print("失败：仅取得 %d/%d 个板块，东财出口可能仍在限流；稍后重试或换网络" % (len(out), len(picks)))
        sys.exit(1)
    m = max((len(x["points"]) for x in out), default=0)
    def tot(ci):
        key = ("points", "small", "mid", "big", "sup")[ci]
        return [round(sum((x[key][i] if i < len(x[key]) else (x[key][-1] if x[key] else 0.0))
                          for x in out), 3) for i in range(m)]
    payload = {
        "ok": True, "date": date, "last": last, "sectors": out,
        "caliber": "em_direct",
        "totals": {"main": tot(0), "small": tot(1), "mid": tot(2),
                   "big": tot(3), "super": tot(4)},
    }
    p = os.path.join(server.SECTOR_FF_DIR, time.strftime("%Y-%m-%d") + ".json")
    os.makedirs(server.SECTOR_FF_DIR, exist_ok=True)
    txt = json.dumps(payload, ensure_ascii=False)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(txt)
    os.replace(p + ".tmp", p)
    print("已写入", p, "板块=%d 最长=%d 点 last=%s 用时=%.1fs" % (len(out), m, last, time.time() - t0))
    for s in out:
        print("  %-12s trunc=%d" % (s["name"], s["trunc"]))


if __name__ == "__main__":
    main()
