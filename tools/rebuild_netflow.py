#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/rebuild_netflow.py —— 放量信号对比数据层自建回补（不依赖原站）

原站的 tools/fetch_netflow.py 不在本机，data.js/cumdays.json 是 2026-11-06 的一次性快照
（dailyData/netflow 停在 11-05）。本脚本用公开源把「能精确复刻的部分」补到最新：
  A. dailyData.amount/idx：东财日K逐只合计（20 只 ETF 成交额 + 上证综指收盘），
     netflow 置 null 等原站链接恢复后由 tools/sync_origin.py 整体覆盖恢复申赎口径；
  B. cumdays.json：新浪 1 分钟K重建缺失交易日的 20 只分钟累计成交额
     （曲线形状取新浪分钟、总量按东财日K成交额归一，与 cumData.prev 口径一致）；
  C. data.js cumData：prev=最近已收盘交易日的分钟累计、avg20=近20交易日逐分钟均值、
     prevDate/avgFrom/avgTo/builtAt 刷新（「较昨日同期」的分母不再错位）。

用法（在项目根目录）:
  python tools/rebuild_netflow.py            # 回补 dailyData + cumdays + cumData
  python tools/rebuild_netflow.py --check    # 只体检不写盘
"""
import argparse
import datetime
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402  复用 up_em_kline_daily / up_sina_kline_rows（server 有 __main__ 保护）

# 跑批进程内禁用熔断器（限流波动时逐只真打，不让首只失败把其余 19 只快速短路）；
# 只 patch 本进程，不影响常驻服务。
server._up_circuit_open = lambda netloc: False
server._up_circuit_note = lambda netloc, ok: None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
DATAJS = os.path.join(SITE, "data.js")
CUMDAYS = os.path.join(SITE, "cumdays.json")
TRAIL_START = "2026-11-06"        # 原站快照末日 11-05，之后为缺口

_XQ_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "Chrome/120.0 Safari/537.36", "Referer": "https://xueqiu.com/"}
_XQ_OPENER = None


def _xq_opener():
    """雪球匿名 cookie（访问首页一次拿 token，此后复用）。"""
    global _XQ_OPENER
    if _XQ_OPENER is None:
        _XQ_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        _XQ_OPENER.open(urllib.request.Request("https://xueqiu.com/", headers=_XQ_UA),
                        timeout=10).read()
    return _XQ_OPENER


def xq_daily_rows(secid, lmt=12):
    """雪球日K兜底（东财 push2his 深封时用）：[(date, amount元, close)]。
    口径互证：2026-11-16 东财 f6 与雪球一致（159915=111.85 亿、510310=7.94 亿）。"""
    code = secid.split(".")[1]
    sym = ("SH" if secid.startswith("1.") else "SZ") + code
    url = ("https://stock.xueqiu.com/v5/stock/chart/kline.json?symbol=" + sym +
           "&begin=%d&period=day&count=-%d&indicator=kline&fq=null" % (int(time.time() * 1000), lmt))
    with _xq_opener().open(urllib.request.Request(url, headers=_XQ_UA), timeout=10) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    item = d.get("data") or {}
    cols = item.get("column") or []
    ia = cols.index("amount")
    out = []
    for row in item.get("item") or []:
        day = datetime.datetime.fromtimestamp(row[0] / 1000).strftime("%Y-%m-%d")
        out.append((day, float(row[ia] or 0), float(row[cols.index("close")])))
    if not out:
        raise ValueError("xq empty kline")
    return out


_JS_KEY = re.compile(r"([\{,]\s*)([A-Za-z_]\w*)(\s*:)")   # data.js 是裸键 JS 对象


def _js_to_json(frag):
    return _JS_KEY.sub(r'\1"\2"\3', frag)


def _extract_obj(txt, anchor):
    i = txt.find(anchor)
    if i < 0:
        raise ValueError("anchor not found: " + anchor)
    i = txt.index("{", i)
    depth = 0
    for j in range(i, len(txt)):
        c = txt[j]
        if c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return json.loads(_js_to_json(txt[i:j + 1]))
    raise ValueError("unbalanced object at " + anchor)


def _replace_obj(txt, anchor, new_json):
    i = txt.find(anchor)
    i = txt.index("{", i)
    depth = 0
    for j in range(i, len(txt)):
        c = txt[j]
        if c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return txt[:i] + json.dumps(new_json, ensure_ascii=False,
                                            separators=(",", ":")) + txt[j + 1:]
    raise ValueError("unbalanced object at " + anchor)


def em_daily_rows(secid, lmt=12, tries=2, probe=False):
    """东财日K → [(date, amount元, close)]（f51=date, f53=close, f57=amount）。
    push2his 限流是波动的：整轮重试、间隔 3s。probe=True 时只跑 1 轮（探路用）。"""
    last = None
    for t in range(1 if probe else tries):
        try:
            d = json.loads(server.up_em_kline_daily(secid, lmt))
            out = []
            for line in (d.get("data") or {}).get("klines") or []:
                p = line.split(",")
                out.append((p[0], float(p[6]), float(p[2])))
            return out
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3)
    raise last


def em_minute_rows(code, days, lmt=1800):
    """东财 1 分钟K（klt=1，真值无复权缩放）→ {date: [(timeHHMM, amount元), ...]}。
    与新浪/雪球分钟K的区别：新浪对拆分过的 ETF（如 510310）把历史量额做复权还原，
    缩放因子随日期漂移 → 缺口日曲线形状失真；东财分钟K是真值，解封后用它覆盖。"""
    secid = ("1." if code[0] in "569" else "0.") + code
    q = urllib.parse.urlencode({
        "secid": secid, "klt": "1", "fqt": "0", "end": "20500101", "lmt": str(lmt),
        "fields1": "f1,f2,f3", "fields2": "f51,f52,f53,f54,f55,f56,f57", "ut": server.EM_UT,
    })
    out = {d: [] for d in days}
    for host in server.EM_HIS_UPSTREAMS:
        try:
            body = server.fetch_upstream(host + "/api/qt/stock/kline/get?" + q,
                                         "https://quote.eastmoney.com/", tries=1, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
            klines = (d.get("data") or {}).get("klines") or []
            for line in klines:
                p = line.split(",")
                day = p[0][:10]
                if day in out:
                    out[day].append((p[0][11:16], float(p[6])))
            if any(out.values()):
                return out
        except Exception:  # noqa: BLE001
            continue
    raise ValueError("em minute kline unavailable")


def sh_index_rows(lmt=15):
    """上证综指日K（新浪，不依赖东财）：[(date, None, close)]，提供交易日历与收盘。"""
    rows = server.up_sina_kline_rows("sh000001", 240, lmt)
    return [(str(r["day"])[:10], None, float(r["close"])) for r in rows]


def sina_sym(code):
    return ("sh" if code[0] in "569" else "sz") + code


def rebuild_daily(islands, idx_rows, days, log):
    """A：dailyData 追加缺失交易日的 amount/idx（netflow=null 等原站）。
    amount 源：东财日K优先，深封时雪球兜底（口径双源互证一致）。"""
    dd = islands["dailyData"]
    dates, amount, netflow, idx = dd["dates"], dd["amount"], dd["netflow"], dd["idx"]
    days = [d for d in days if d > dates[-1]]
    if not days:
        return log + ["dailyData 已是最新（末日 %s），跳过" % dates[-1]]
    log.append("A. dailyData 追加 %d 天: %s" % (len(days), ",".join(days)))
    print(log[-1], flush=True)
    idx_map = {d: c for d, _a, c in idx_rows}
    funds = islands["histData"]["funds"]
    amt_acc = {d: 0.0 for d in days}
    fail = []
    used_src = {}
    em_down = False                       # 东财首只失败后粘滞走雪球（深封时不逐只磨重试）
    lmt = max(15, len(days) + 2)          # 窗口随缺口自适应：补 N 天要取 ≥N+2 根日K，否则最旧一天拿不到→amount=0
    for f in funds:
        code = f["code"]
        secid = ("1." if code[0] in "569" else "0.") + code
        rows = None
        if not em_down:
            try:
                rows = em_daily_rows(secid, lmt)
                used_src[code] = "em"
            except Exception:  # noqa: BLE001
                em_down = True
        if rows is None:
            try:
                rows = xq_daily_rows(secid, lmt)
                used_src[code] = "xq"
            except Exception as e:  # noqa: BLE001
                fail.append("%s(%s)" % (code, str(e)[:40]))
                print("   ! %s 东财+雪球均失败 %s" % (code, str(e)[:44]), flush=True)
                continue
        for d, amt, _c in rows:
            if d in amt_acc:
                amt_acc[d] += amt
        print("   %s ok(%s)" % (code, used_src[code]), flush=True)
    if fail:
        raise SystemExit("dailyData 中止：日K失败 %d 只，避免写低值 → %s" % (len(fail), ";".join(fail)))
    for d in days:
        dates.append(d)
        amount.append(round(amt_acc[d] / 1e8, 2))
        netflow.append(None)                 # 申赎口径净流入待原站同步恢复
        idx.append(idx_map.get(d))
    xq_n = sum(1 for v in used_src.values() if v == "xq")
    log.append("   amount 合计: " + ", ".join("%s=%.1f亿" % (d, amt_acc[d] / 1e8) for d in days)
               + " ｜ 数据源: 东财%d 只 + 雪球%d 只" % (len(used_src) - xq_n, xq_n))
    print(log[-1], flush=True)
    assert len(dates) == len(amount) == len(netflow) == len(idx)
    return log


_SRC_FILE = os.path.join(ROOT, "data", "cumdays_src.json")


def _load_src():
    try:
        return json.load(io.open(_SRC_FILE, encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_src(src):
    io.open(_SRC_FILE, "w", encoding="utf-8").write(
        json.dumps(src, ensure_ascii=False, separators=(",", ":")))


def rebuild_cumdays(islands, cumdays, idx_rows, days, log):
    """B：cumdays 补缺口交易日（不含今日）的分时累计基准。
    数据源优先级：东财 1 分钟K（真值，无复权缩放）→ 新浪 1/5 分钟K兜底。
    新浪对拆分过的 ETF（510310 等）把历史量额复权还原、因子随日期漂移，形状会失真；
    东财解封后跑批自动用真值覆盖（src 记录于 data/cumdays_src.json，em 版不再被覆盖）。"""
    dd = islands["dailyData"]
    amt_map = {d: a for d, a in zip(dd["dates"], dd["amount"])}
    funds = islands["histData"]["funds"]
    today = idx_rows[-1][0] if time.localtime().tm_hour < 15 else None
    src = _load_src()
    todo = [d for d in days if TRAIL_START <= d and d != today and d in amt_map
            and (d not in cumdays or (isinstance(cumdays[d], list) and cumdays[d][-1] == 0)
                 or src.get(d) != "em")]
    if not todo:
        return log + ["cumdays 无需补"]
    log.append("B. cumdays 补 %d 天: %s" % (len(todo), ",".join(todo)))
    print(log[-1], flush=True)

    # 东财分钟K优先（一次拉全缺口日；真值，解封即可用）
    em_maps = None
    try:
        em_maps = {}
        lmt = min(240 * (len(todo) + 2), 1900)
        for f in funds:
            em_maps[f["code"]] = em_minute_rows(f["code"], todo, lmt=lmt)
            time.sleep(0.2)
        log.append("   东财分钟K可用（真值口径）")
        print("   东财分钟K可用（真值口径）", flush=True)
    except Exception as e:  # noqa: BLE001
        em_maps = None
        log.append("   东财分钟K不可用（%s）→ 新浪缩放版兜底，解封后自动覆盖" % str(e)[:50])
        print("   东财分钟K不可用（%s）→ 新浪兜底" % str(e)[:50], flush=True)

    oldest = todo[0] if em_maps is None else None   # 新浪兜底时最旧一天用 5 分钟K防窗口截断
    for day in todo:
        target = amt_map[day]
        scale, datalen = (5, 400) if day == oldest else (1, 1600)
        daily_sum, got = [0.0] * 241, 0
        for f in funds:
            if em_maps is not None:
                rows = em_maps[f["code"]].get(day) or []
                rows = [t for t in rows]
                if not rows:
                    log.append("   ! %s %s 东财无当日分钟行" % (day, f["code"]))
                    print("   ! %s %s 东财无当日分钟行" % (day, f["code"]), flush=True)
                    continue
            else:
                try:
                    rows = server.up_sina_kline_rows(sina_sym(f["code"]), scale, datalen)
                except Exception as e:  # noqa: BLE001
                    log.append("   ! %s %s 分钟K失败 %s" % (day, f["code"], str(e)[:44]))
                    print("   ! %s %s %s" % (day, f["code"], str(e)[:44]), flush=True)
                    continue
                rows = [(str(r.get("day", ""))[11:16], float(r.get("amount") or 0))
                        for r in rows if str(r.get("day", "")).startswith(day)]
                rows.sort(key=lambda t_: t_[0])   # 新浪个别日期行序乱 → 必须按时间排，否则累计非单调
                if not rows:
                    log.append("   ! %s %s 无当日分钟行" % (day, f["code"]))
                    print("   ! %s %s 无当日分钟行" % (day, f["code"]), flush=True)
                    continue
            got += 1
            acc = 0.0
            n = len(rows)
            for j, (t_, a_) in enumerate(rows):
                acc += a_
                # 按行数比例映射到 241 槽（与原站 cumdays 槽位对齐）
                slot = int(round(j * 240.0 / max(1, n - 1)))
                daily_sum[slot] = acc
        if got < len(funds):
            raise SystemExit("cumdays 中止：%s 仅 %d/%d 只有分钟数据，避免写残曲线"
                             % (day, got, len(funds)))
        raw = max(daily_sum)                 # 累计单调递增，max=当日末值
        if raw <= 0:
            raise SystemExit("cumdays 中止：%s 分钟累计为 0" % day)
        k = target / raw
        arr = [int(round(v * k)) for v in daily_sum]
        # 保真门：末槽必须对齐全天目标（部分只分钟行缺失会导致末槽塌陷、形状失真——
        # 这种半残数据比空缺更误导，跳过该日等东财分钟K解封后用真值覆盖）
        if arr[-1] < int(round(target)) - 1:
            msg = "   ~ %s 尾值 %d ≠ 目标 %d（部分只分钟行缺失）→ 跳过，待东财解封补真值" % (
                day, arr[-1], int(round(target)))
            log.append(msg)
            print(msg, flush=True)
            cumdays.pop(day, None)
            src.pop(day, None)
            continue
        cumdays[day] = arr
        src[day] = "em" if em_maps is not None else "sina"
        msg = "   %s [%s] raw=%.1f亿 目标=%.1f亿 → 尾值 %d" % (
            day, src[day], raw / 1e8, target, cumdays[day][-1])
        log.append(msg)
        print(msg, flush=True)
    _save_src(src)
    return log


def rebuild_cumdata(islands, cumdays, log):
    """C：cumData.prev=最近已收盘交易日；avg20=近20交易日逐分钟均值。"""
    cd = islands["cumData"]
    days = sorted(d for d in cumdays if re.match(r"^\d{4}-\d{2}-\d{2}$", d))
    if not days:
        return log + ["cumData 跳过：cumdays 无数据"]
    prev_day, prev_arr = days[-1], cumdays[days[-1]]
    win = days[-20:]
    n = min(len(prev_arr), len(cd["slots"]))
    avg = []
    for i in range(n):
        vals = [cumdays[d][i] for d in win if i < len(cumdays[d])]
        avg.append(round(sum(vals) / len(vals), 2) if vals else None)
    cd["slots"] = cd["slots"][:n]
    cd["prevDate"] = prev_day
    cd["prev"] = [float(v) for v in prev_arr[:n]]
    cd["avgDays"] = len(win)
    cd["avgFrom"], cd["avgTo"] = win[0], win[-1]
    cd["avg20"] = avg
    cd["builtAt"] = time.strftime("%Y-%m-%d %H:%M")
    log.append("C. cumData: prev=%s 尾值 %.1f | avg20 %s~%s 尾值 %s"
               % (prev_day, prev_arr[-1], win[0], win[-1], avg[-1]))
    return log


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只体检不写盘")
    args = ap.parse_args()

    txt = io.open(DATAJS, encoding="utf-8").read()
    islands = _extract_obj(txt, "window.__ISLANDS")
    cumdays = json.load(io.open(CUMDAYS, encoding="utf-8"))

    idx_rows = sh_index_rows(15)
    days = [d for d, _a, _c in idx_rows if d > "2026-11-05"]
    log = ["交易日候选（>11-05）: %s" % ",".join(days)]
    log = rebuild_daily(islands, idx_rows, days, log)
    cum_ok = True
    try:
        log = rebuild_cumdays(islands, cumdays, idx_rows, days, log)
        log = rebuild_cumdata(islands, cumdays, log)
    except SystemExit as e:
        # B 段完整性闸门：东财分钟K不可用 + 新浪窗口够不到最旧缺口日 → 拒写残曲线；
        # 但 A 段（dailyData 日度成交额/上证，公开源）与此独立，仍应落盘，cumdays/cumData 待东财分钟K恢复再补。
        cum_ok = False
        log.append("[cumdays] %s → 本轮不写 cumdays/cumData，待东财分钟K恢复自动补" % str(e))
    print("\n".join(log))
    if args.check:
        print("[check] 未写盘" + ("" if cum_ok else "（cumdays 待补）"))
        return
    new_txt = _replace_obj(txt, "dailyData", islands["dailyData"])
    new_txt = _replace_obj(new_txt, "cumData", islands["cumData"])
    _extract_obj(new_txt, "window.__ISLANDS")            # 全文可解析校验
    io.open(DATAJS, "w", encoding="utf-8").write(new_txt)
    if cum_ok:
        io.open(CUMDAYS, "w", encoding="utf-8").write(
            json.dumps(cumdays, ensure_ascii=False, separators=(",", ":")))
        print("[done] data.js / cumdays.json 已更新")
    else:
        print("[done] data.js 已更新（dailyData 落盘；cumdays/cumData 本轮暂缓，待东财分钟K恢复）")


if __name__ == "__main__":
    main()
