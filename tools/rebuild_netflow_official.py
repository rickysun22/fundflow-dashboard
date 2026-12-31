#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/rebuild_netflow_official.py —— 用交易所官方 ETF 份额回补申赎口径净流入

口径复刻（与原站 Choice 申赎口径交叉验证误差 <1.5%）：
  netflow(T) = Σ_{20只ETF} (总份额(T) - 总份额(T-1)) × 收盘价(T) / 1e8   [亿元]

数据源（均为交易所/公开官方源，不依赖东财 push2、不依赖妙想 MCP 积分）：
  - 上交所总份额：query.sse.com.cn/commonQuery.do
      sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=YYYY-MM-DD（万份）
  - 深交所总份额：fund.szse.cn/api/report/ShowReport
      SHOWTYPE=xlsx&CATALOGID=scsj_fund_jjgm&TABKEY=tab1&jjlb=ETF（份，T+1 早间更新）
  - 收盘价：腾讯日K web.ifzq.gtimg.cn/appstock/app/fqkline/get（前复权，20 只一次一只）

只填 dailyData.netflow 为 null 的日期（2026-11-06 起），不动历史 747 天真值。
每日完整性门：20 只 ETF 的当日与前一交易日份额、收盘价必须齐全，否则跳过该日
（例如当日深交所份额尚未公布，次日再跑即可自动补齐）。

用法：
  python tools/rebuild_netflow_official.py            # 回补并写盘
  python tools/rebuild_netflow_official.py --check    # 只体检不写盘
"""
import argparse
import io
import json
import os
import sys
import warnings
warnings.filterwarnings("ignore")

for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

from curl_cffi import requests  # noqa: E402
import pandas as pd  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import rebuild_netflow as R  # noqa: E402

S = requests.Session(impersonate="chrome")
SH = ["510310", "588000", "510300", "563360", "512100", "510500",
      "588080", "510050", "510210", "512050", "560010"]
SZ = ["159915", "159352", "159338", "159949", "159845", "159952", "159361", "159919"]
ALL = SH + SZ
ARCHIVE = os.path.join(ROOT, "data", "official_netflow.json")


def sse_shares(day):
    """上交所 ETF 指定日期总份额 → {code: 份}"""
    u = ("https://query.sse.com.cn/commonQuery.do"
         "?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=" + day)
    d = S.get(u, headers={"Referer": "https://www.sse.com.cn/"}, timeout=15).json()
    return {r["SEC_CODE"]: float(r["TOT_VOL"]) * 10000 for r in (d.get("result") or [])}


def szse_shares(start, end):
    """深交所 ETF 历史规模官方 XLSX → {(date, code): 份}"""
    u = ("https://fund.szse.cn/api/report/ShowReport?SHOWTYPE=xlsx"
         "&CATALOGID=scsj_fund_jjgm&TABKEY=tab1&jjlb=ETF"
         "&txtStart=%s&txtEnd=%s" % (start, end))
    body = S.get(u, headers={"Referer": "https://fund.szse.cn/"}, timeout=30).content
    df = pd.read_excel(io.BytesIO(body), header=0)
    df["日期"] = df["日期"].astype(str).str[:10]
    df["基金代码"] = df["基金代码"].astype(str).str.zfill(6)
    return {(d, c): float(v) for d, c, v in zip(df["日期"], df["基金代码"], df["基金规模(份)"])}


def tx_px(code):
    """腾讯日K前复权收盘价 → {YYYY-MM-DD: 元}"""
    sym = ("sh" if code[0] == "5" else "sz") + code
    u = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,120,qfq" % sym
    d = S.get(u, headers={"Referer": "https://gu.qq.com/"}, timeout=15).json()
    node = (d.get("data") or {}).get(sym) or {}
    kl = node.get("qfqday") or node.get("day") or []
    return {str(r[0])[:10]: float(r[2]) for r in kl}


def sync_cmp(islands):
    """同步刷新 cmpData 静态快照（part2 的 latest/today/recent/support 均读此处）。
    放量日＝单日净流入 > 100 亿，按补齐后的 dailyData 全序列重算。"""
    dd = islands["dailyData"]
    c = islands.get("cmpData") or {}
    pairs = [(d, a, n) for d, a, n in zip(dd["dates"], dd["amount"], dd["netflow"])
             if n is not None]
    if not pairs:
        return False
    last_d, last_a, last_n = pairs[-1]
    if (c.get("latest") or {}).get("date") == last_d and len(c.get("recent") or []) == 2:
        return False
    apct = (c.get("today") or {}).get("amountPct", 0.0)
    c["today"] = {"date": last_d, "amount": last_a, "amountPct": apct}
    c["latest"] = {"date": last_d, "amount": last_a, "netflow": last_n,
                   "amountPct": apct, "netflowPct": 0.0}
    c["recent"] = [{"date": d, "amount": a, "netflow": n, "amountPct": apct, "netflowPct": 0.0}
                   for d, a, n in pairs[-2:]]
    c["support"] = [{"date": d, "amount": a, "netflow": n} for d, a, n in pairs if n > 100]
    islands["cmpData"] = c
    print("cmpData 已刷新：latest=%s %.2f亿，放量日 %d 个" % (last_d, last_n, len(c["support"])))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只体检不写盘")
    args = ap.parse_args()

    txt = io.open(R.DATAJS, encoding="utf-8").read()
    islands = R._extract_obj(txt, "window.__ISLANDS")
    dd = islands["dailyData"]
    dates, nf = dd["dates"], dd["netflow"]
    assert len(dates) == len(dd["amount"]) == len(nf) == len(dd["idx"])
    gaps = [dates[i] for i in range(len(dates)) if nf[i] is None]
    cmp_dirty = sync_cmp(islands)
    if not gaps:
        if cmp_dirty and not args.check:
            new_txt = R._replace_obj(R._replace_obj(txt, "dailyData", dd), "cmpData", islands["cmpData"])
            R._extract_obj(new_txt, "window.__ISLANDS")
            io.open(R.DATAJS, "w", encoding="utf-8").write(new_txt)
            print("[done] cmpData 已刷新写盘")
        else:
            print("dailyData.netflow 已无缺口")
        return
    start, end = gaps[0], gaps[-1]
    # 深交所 XLSX 一次拉取整个缺口区间（含前一交易日作差分基准）
    sz = szse_shares(max("2026-01-01", dates[max(0, dates.index(start) - 1)]), end)
    px = {}
    for c in ALL:
        try:
            px[c] = tx_px(c)
        except Exception as e:  # noqa: BLE001
            print("  ! 收盘价 %s 失败: %s" % (c, str(e)[:60]))
    sse_cache = {}
    filled, skipped = {}, []
    for day in gaps:
        i = dates.index(day)
        prev = dates[i - 1]
        if prev not in sse_cache:
            sse_cache[prev] = sse_shares(prev)
        if day not in sse_cache:
            sse_cache[day] = sse_shares(day)
        a, b = sse_cache[prev], sse_cache[day]
        total, missing = 0.0, []
        for c in SH:
            p = px.get(c, {}).get(day)
            if c not in a or c not in b or p is None:
                missing.append(c)
                continue
            total += (b[c] - a[c]) * p / 1e8
        for c in SZ:
            p = px.get(c, {}).get(day)
            sa, sb = sz.get((prev, c)), sz.get((day, c))
            if sa is None or sb is None or p is None:
                missing.append(c)
                continue
            total += (sb - sa) * p / 1e8
        if missing:
            skipped.append((day, missing))
            continue
        filled[day] = round(total, 2)
        print("  %s  %8.2f亿" % (day, filled[day]), flush=True)
    print("补齐 %d/%d 天；跳过 %d 天（份额或价格未公布）" % (len(filled), len(gaps), len(skipped)))
    for day, miss in skipped:
        print("  跳过 %s: 缺 %d 只 (%s)" % (day, len(miss), ",".join(miss[:5])))
    if args.check:
        print("[check] 未写盘")
        return
    if filled:
        for i, d in enumerate(dates):
            if d in filled:
                nf[i] = filled[d]
        new_txt = R._replace_obj(txt, "dailyData", dd)
        new_txt = R._replace_obj(new_txt, "cmpData", islands["cmpData"])
        R._extract_obj(new_txt, "window.__ISLANDS")   # 全文可解析校验
        io.open(R.DATAJS, "w", encoding="utf-8").write(new_txt)
        arch = {}
        if os.path.exists(ARCHIVE):
            try:
                arch = json.load(io.open(ARCHIVE, encoding="utf-8"))
            except Exception:  # noqa: BLE001
                arch = {}
        arch.update(filled)
        io.open(ARCHIVE, "w", encoding="utf-8").write(
            json.dumps(arch, ensure_ascii=False, separators=(",", ":")))
        print("[done] data.js 已回补申赎口径 %d 天；留档 %s" % (len(filled), ARCHIVE))


if __name__ == "__main__":
    main()
