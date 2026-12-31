#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/sync_origin.py —— 从原站（东财策略金科 WorkBuddy 部署）同步数据层

原站的 tools/fetch_netflow.py 每日跑批生成 data.js/cumdays.json（申赎口径净流入、
放量日、分类堆积、分时基准）。本脚本登录原站拉取最新数据层覆盖本地，口径 100% 对齐。

URL 配置：data/origin_url.txt（一行，如 https://xxx.app.workbuddy.host）。
原站密码与本地一致（jinke@dongcai，可 --password 覆盖）。

流程：POST /api/verify 拿 etf_auth Cookie → GET /data.js /cumdays.json →
JSON/结构校验（dailyData 四序列等长且 dates 递增）→ 原子覆盖 site/ 与根目录备份。

用法:
  python tools/sync_origin.py               # 同步（未配置 URL 时报错退出）
  python tools/sync_origin.py --check       # 只探测原站可连性与数据末日，不写盘
"""
import argparse
import io
import json
import os
import re
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.path.join(ROOT, "site")
URL_FILE = os.path.join(ROOT, "data", "origin_url.txt")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/120.0 Safari/537.36")


def origin_base():
    if not os.path.isfile(URL_FILE):
        raise SystemExit("缺少 %s（一行原站地址）——去 WorkBuddy 重新发布原站后把新链接写入该文件" % URL_FILE)
    base = io.open(URL_FILE, encoding="utf-8").read().strip().rstrip("/")
    if not re.match(r"^https?://", base):
        raise SystemExit("origin_url.txt 内容不是 URL：%r" % base)
    return base


def login(base, password):
    req = urllib.request.Request(
        base + "/api/verify",
        data=json.dumps({"password": password}).encode(),
        headers={"User-Agent": UA, "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        setc = r.headers.get("Set-Cookie") or ""
    m = re.search(r"etf_auth=([^;]+)", setc)
    if not m:
        raise SystemExit("原站登录失败：响应无 etf_auth Cookie（密码错或网关拦截）")
    return "etf_auth=" + m.group(1)


def fetch(base, cookie, name):
    req = urllib.request.Request(base + "/" + name,
                                 headers={"User-Agent": UA, "Cookie": cookie})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def validate_datajs(txt):
    """裸键 JS 对象 → 校验 dailyData 四序列等长、dates 递增。返回 (dates, netflow)。"""
    i = txt.find("dailyData")
    i = txt.index("{", i)
    depth = 0
    for j in range(i, len(txt)):
        c = txt[j]
        if c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                frag = re.sub(r"([\{,]\s*)([A-Za-z_]\w*)(\s*:)", r'\1"\2"\3', txt[i:j + 1])
                d = json.loads(frag)
                ds, am, nf, ix = d["dates"], d["amount"], d["netflow"], d["idx"]
                if not (len(ds) == len(am) == len(nf) == len(ix)):
                    raise SystemExit("dailyData 四序列长度不一致: %s" % [len(x) for x in (ds, am, nf, ix)])
                if any(ds[k] <= ds[k - 1] for k in range(1, len(ds))):
                    raise SystemExit("dailyData dates 非递增")
                return ds, nf
    raise SystemExit("dailyData 片段未闭合")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--password", default="jinke@dongcai")
    ap.add_argument("--check", action="store_true", help="只探测不写盘")
    args = ap.parse_args()

    base = origin_base()
    print("origin:", base)
    cookie = login(base, args.password)
    print("login ok")
    djs = fetch(base, cookie, "data.js").decode("utf-8", "replace")
    cds = fetch(base, cookie, "cumdays.json").decode("utf-8", "replace")
    ds, nf = validate_datajs(djs)
    last = ds[-1]
    last_nf = next((d for d, v in reversed(list(zip(ds, nf))) if v is not None), None)
    cum = json.loads(cds)
    print("data.js: %d 天，末日 %s（netflow 有值至 %s）；cumdays: %d 天，末日 %s"
          % (len(ds), last, last_nf, len(cum), max(cum)))
    if args.check:
        print("[check] 未写盘")
        return
    # 原子覆盖：先写 .tmp 再 rename；根目录同步留备份
    for rel, body in (("data.js", djs.encode("utf-8")), ("cumdays.json", cds.encode("utf-8"))):
        tmp = os.path.join(SITE, rel + ".tmp")
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, os.path.join(SITE, rel))
        with open(os.path.join(ROOT, rel), "wb") as f:
            f.write(body)
        print("updated:", rel, len(body), "bytes")
    print("[done] 数据层已同步")


if __name__ == "__main__":
    main()
