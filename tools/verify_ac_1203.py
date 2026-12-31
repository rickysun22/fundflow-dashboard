# -*- coding: utf-8 -*-
"""12-03 盘前（09:30）核验：竞价模块「东财恢复→升级锁定 / 仍限流→近似稳定」行为。
12-02 修复（锁定质量感知 + 防抖 churn guard）后的首次盘前验证。
由 Windows 计划任务在 09:30 跑，输出重定向到日志。只读，不改代码。"""
import json, io, os, sys, urllib.request, urllib.parse, time

PROJ = r"C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica"
DAY = "2026-12-03"
DAY8 = "20261203"
PREV8 = "20261202"          # 昨日涨停池（策略 filter 源）
CLOUD = "https://fundflow-ulzj.zai-ai.site"
AUTH = ("live", "rebuild-exact")   # 权威口径 → 应锁
DEGRADE = ("rebuild-approx", "backfill-sina")  # 近似口径 → 不锁、防抖稳定


def read_json(p, default=None):
    try:
        with io.open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def http_json(url, timeout=30):
    try:
        body = urllib.request.urlopen(url, timeout=timeout).read().decode("utf-8", "replace")
        return json.loads(body)
    except Exception as e:
        return {"__err__": "%s: %s" % (type(e).__name__, e)}


def verdict_for(quality, locked):
    """返回 (判定, 是否异常)。12-02 终版设计：9:25:30 起无条件锁（定死），
    所以 09:30 时 locked=True 是预期（不管 live 还是 approx）；locked=False 才异常。
    quality 只用于描述口径（东财是否恢复）。"""
    if quality in AUTH:
        label = "东财已恢复→权威口径(live/exact)"
    elif quality in DEGRADE:
        label = "东财仍限流→近似口径(rebuild-approx)，已冻结在 9:25:30 竞价快照"
    elif quality in ("", None):
        label = "market 文件缺失/未建"
    else:
        label = "未知 quality=%s" % quality
    abnormal = not bool(locked)
    return label, abnormal


def main():
    out = []
    out.append("=== 竞价核验 %s @ %s ===" % (DAY, time.strftime("%H:%M:%S")))

    # ---- 本地 ----
    lm = read_json(os.path.join(PROJ, "data", "auction_market", DAY + ".json"), {}) or {}
    lp = read_json(os.path.join(PROJ, "data", "auction_picks.json"), {}) or {}
    lrec = lp.get(DAY) or {}
    lq = lm.get("quality")
    llocked = bool(lm.get("locked"))
    lpicks = lrec.get("picks") or {}
    lnames = {k: [x.get("n") for x in v] for k, v in lpicks.items()}
    label, abnormal = verdict_for(lq, llocked)
    out.append("[本地] quality=%s locked=%s ts=%s count=%s" % (lq, llocked, lm.get("ts"), lm.get("count")))
    out.append("[本地] picks: %s" % ("MISSING" if not lpicks else json.dumps(lnames, ensure_ascii=False)))
    out.append("[本地] 判定: %s | 异常=%s" % (label, abnormal))

    # ---- 云端 ----
    cb = http_json(CLOUD + "/api/auction/board")
    if "__err__" in cb:
        out.append("[云端] board ERR: %s" % cb["__err__"])
    else:
        cq = cb.get("market_quality")
        cts = cb.get("market_ts")
        cnote = cb.get("market_note")
        clocked = bool(cb.get("market_locked"))
        out.append("[云端] date=%s quality=%s locked=%s ts=%s count=%s" % (cb.get("date"), cq, clocked, cts, cb.get("market_count")))
        out.append("[云端] note: %s" % cnote)
        clabel, cabnormal = verdict_for(cq, clocked)
        out.append("[云端] 判定: %s | 异常=%s" % (clabel, cabnormal))
        out.append("[云端] picks(daily_one/two_guns):")
        for s in ("daily_one", "two_guns"):
            r = http_json(CLOUD + "/api/auction/rows?strategy=" + s)
            if "__err__" in r:
                out.append("   %s ERR: %s" % (s, r["__err__"]))
            else:
                names = [x.get("n") + "(" + str(x.get("c")) + ")" for x in (r.get("items") or [])]
                out.append("   %s: %s" % (s, (", ".join(names)) if names else "空"))

    # ---- 涨停池陈旧核对（昨日=12-02 池）----
    zc = read_json(os.path.join(PROJ, "data", "auction_zt_%s.json" % PREV8), None)
    zcache_n = len(zc) if zc else 0
    u = ("https://push2ex.eastmoney.com/getTopicZTPool?" + urllib.parse.urlencode(
        {"ut": "7eea3edcaed734bea9cbfc24409ed989", "dpt": "wz.ztzt", "Pageindex": "0",
         "pagesize": "10000", "sort": "fbt:asc", "date": PREV8}))
    live = http_json(u)
    if "__err__" in live:
        live_n = None
        out.append("[zt池%s] 实时获取失败: %s" % (PREV8, live["__err__"]))
    else:
        live_n = len((live.get("data") or {}).get("pool") or [])
        if zcache_n == 0:
            out.append("[zt池%s] 本地缓存缺失(0)，实时=%s（nurse 应已重取）" % (PREV8, live_n))
        elif live_n and zcache_n < live_n * 0.8:
            out.append("[zt池%s] ⚠ 陈旧：本地缓存=%d 但东财实时=%d（本地 picks 可能在错误集合里选）" % (PREV8, zcache_n, live_n))
        else:
            out.append("[zt池%s] 正常：本地缓存=%d / 东财实时=%d" % (PREV8, zcache_n, live_n))

    out.append("=== 完 ===")
    print("\n".join(out))


if __name__ == "__main__":
    main()
