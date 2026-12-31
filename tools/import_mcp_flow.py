#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/import_mcp_flow.py —— 导入东方财富妙想 MCP 的 ETF「区间净流入资金」作为独立替代口径

背景：
  原站 Choice 申赎口径（dailyData.netflow）在 2026-11-05 后断更，原站地址
  data/origin_url.txt 缺失，公开源无申赎口径逐日数据。本脚本不污染历史
  dailyData.netflow，而是把妙想 MCP 可稳定获取的「区间净流入资金」（资金流口径）
  汇总为独立序列 site/alt_netflow.json，供前端 part2 单独展示。

用法：
  python tools/import_mcp_flow.py [源JSON路径]
    默认源：data/mcp_flow_items.json（本仓库保存的 MCP 快照）
    也支持直接传入妙想 MCP 的完整返回 JSON（自动识别 data[0].columns / items）
"""
import datetime
import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SRC = os.path.join(ROOT, "data", "mcp_flow_items.json")
OUT = os.path.join(ROOT, "site", "alt_netflow.json")

_NUM = re.compile(r"^\s*(-?[\d.]+)")


def to_yi(v):
    """'1.234亿元' / '-567.8万元' / '-1.2e8' → 亿元浮点。"""
    if v is None or v == "-" or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    m = _NUM.match(s)
    if not m:
        return 0.0
    x = float(m.group(1))
    if "万亿" in s:
        return x * 10000.0
    if "亿元" in s or "亿" in s:
        return x
    if "万元" in s or "万" in s:
        return x / 10000.0
    return x / 1e8


def parse_src(path):
    raw = json.load(io.open(path, encoding="utf-8"))
    # 形态 A：本仓库紧凑快照 {dates:[...], items:[[code, v...], ...]}
    if "dates" in raw and "items" in raw:
        return raw["dates"], raw["items"]
    # 形态 B：妙想 MCP 完整返回 {"data":[{"columns":[...],"items":[...]}]}
    sheets = raw.get("data") or []
    if not sheets:
        raise SystemExit("未识别的 MCP 数据格式")
    sheet = next((s for s in sheets if "区间净流入资金" in (s.get("sheetName") or "")
                  or (s.get("columns") or [""])[0] == "区间净流入资金"), sheets[0])
    cols = sheet.get("columns") or []
    # 日期列从索引 1 开始（索引 0 是指标名）
    dates = [c for c in cols[1:] if re.match(r"^\d{4}-\d{2}-\d{2}", c)]
    if not dates:
        raise SystemExit("MCP 结果未找到日期列")
    items = []
    for row in sheet.get("items") or []:
        name = str(row[0])
        m = re.search(r"(\d{6})\.(SH|SZ|BJ)", name)
        code = (m.group(1) + "." + m.group(2)) if m else name
        items.append([code] + list(row[1:1 + len(dates)]))
    return dates, items


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SRC
    dates, items = parse_src(src)
    n = len(dates)
    for row in items:
        if len(row) - 1 != n:
            raise SystemExit("列数不匹配：%s 有 %d 值，日期 %d 个" % (row[0], len(row) - 1, n))
    sums = [0.0] * n
    for row in items:
        for i, v in enumerate(row[1:]):
            sums[i] += to_yi(v)
    order = sorted(range(n), key=lambda i: dates[i])
    out = {
        "source": "东方财富妙想 MCP · 基金数据浏览器「区间净流入资金」",
        "caliber": "资金流口径（20只ETF合计，亿元），非申赎口径；不可与 2026-11-05 之前的申赎口径直接比较",
        "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "dates": [dates[i] for i in order],
        "values": [round(sums[i], 2) for i in order],
        "etfs": [r[0] for r in items],
    }
    with io.open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("wrote", OUT, "days=", n, "etfs=", len(items))
    for d, v in list(zip(out["dates"], out["values"]))[-5:]:
        print(" ", d, v, "亿")


if __name__ == "__main__":
    main()
