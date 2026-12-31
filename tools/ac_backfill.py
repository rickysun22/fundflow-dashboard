#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""16:30 盘后竞价主力净额兜底回填（持久脚本，替代已随 TEMP 清理丢失的 %TEMP%\\ac_probe\\backfill.vbs）。
计划任务 ETFBoard8021AuctionBackfill（交易日 16:30）经 wscript 无窗口跑本脚本。

作用：确保「当天」竞价 main_net 不缺失、picks 按主力净额出命中——
· 文件缺失 → 池内重建（东财正常则 live，限流则 rebuild-approx）。
· main_net 缺失（今早 ssggzj 抓失败/限流）→ 用新浪主力代理补齐（16:30 已收盘＝全日累计，比盘中更完整）。
· 重算 picks（main_net 齐则全卡按主力净额重排）。
幂等：main_net 已充分覆盖（nurse 盘中已回填）→ 直接跳过，不重复打新浪。
兼容 locked 档：_ac_sina_ff_fill_if_needed 自身不看 lock，2026-12-15 起锁定日也放行。"""
import os
import sys
import time
import json

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # .../etf-board-replica
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)
import server  # noqa: E402  仅 import，不启动服务/线程（main() 在 __main__ 下）

LOG = server._wpath("auction_backfill.log")


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    sys.stdout.write(line + "\n")
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def main():
    day = time.strftime("%Y-%m-%d")
    p = os.path.join(server.AC_MARKET_DIR, day + ".json")
    if not os.path.isfile(p):
        # 当天文件缺失（服务当天没跑/东财全天限流）→ 池内兜底重建
        st = server._ac_rebuild_day(day, deep=False)
        log("rebuild %s -> %s" % (day, st.get("status")))
    # main_net 兜底回填（锁定档也放行；已覆盖充分则 no-op）
    sf = server._ac_sina_ff_fill_if_needed(day)
    log("sinaff %s -> %s" % (day, sf))
    # 重算 picks：main_net 齐 → 全卡按主力净额重排；缺失 → 竞价额近似（带注记）
    server._ac_compute_picks(day)
    log("picks recomputed for %s" % day)
    m = server._json_load(p, {}) or {}
    rows = m.get("rows") or {}
    none_cnt = sum(1 for r in rows.values() if r.get("main_net") is None)
    log("DONE %s quality=%s locked=%s main_net_none=%d/%d" % (
        day, server._ac_market_quality(m), m.get("locked"), none_cnt, len(rows)))


if __name__ == "__main__":
    main()
