#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
【东财策略 金科】重点ETF资金看板 —— 本地复刻服务（含「个股暗盘资金查询」模块数据接口）

用法:
    python server.py                     # http://127.0.0.1:8021  密码 jinke@dongcai
    python server.py --port 9000 --host 0.0.0.0 --password xxx

职责:
  1. 访问密码门（POST /api/verify → etf_auth Cookie），未登录一律只见登录页;
  2. 静态站点（site/ 目录）;
  3. 原站同款数据代理（上游与原站同源同格式）:
       /api/kline    → 新浪 1 分钟 K（原站上游, day/close/amount 原样透传）
       /api/ktrends  → 新浪批量分时（投影为 {day, close, amount}, 并发拉取）
       /api/hq       → 东财 ulist 实时快照（fltt=2, f2/f3/f6/f12/f14/f18）
  4. 新增「个股暗盘资金」模块接口:
       /api/stock/search    → 东财搜索建议（代码/简称 → secid）
       /api/stock/snapshot  → 个股实时快照（价格/涨跌幅/成交额/换手/量比/市值/主力净流入）
       /api/stock/ffmin     → 个股分钟资金流（主力/超大单/大单/中单/小单 净流入）
       /api/stock/ffday     → 个股日度资金流历史（默认 120 日）
       /api/stock/block     → 个股大宗交易明细（RPT_DATA_BLOCKTRADE）
       /api/stock/lhb       → 个股龙虎榜记录（RPT_DAILYBILLBOARD_DETAILSNEW）
       /api/stock/auction   → 个股竞价额（9:20–9:25 自采终值+历史+过程拍，本地文件直读）
       /api/auction/watch   → 把个股纳入每日竞价采集自选（查询时自动追加）

所有上游请求: 带 UA/Referer、3 次重试（上游偶发「200+空响应体」）、按接口分级缓存。
仅用 Python 标准库，无第三方依赖。
"""
import argparse
import hashlib
import hmac
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SITE_DIR = os.path.join(BASE_DIR, "site")
# 子进程不弹控制台窗口（Windows: 0x08000000；非 Windows 退回 0，无影响）
_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# 统一可写目录：云端部署设 ZCODE_DATA_DIR（如 /data，实例级临时盘）；本地默认 BASE_DIR/data。
# 所有运行期落盘（暗盘库/扫描缓存/竞价采集/区域题材缓存/key 注入）一律写这里，/app 视为只读。
WRITABLE_DIR = os.environ.get("ZCODE_DATA_DIR") or os.path.join(BASE_DIR, "data")
IS_CLOUD = bool(os.environ.get("ZCODE_DATA_DIR"))   # 云端部署标记（额度治理/访客只读模式用）
try:
    os.makedirs(WRITABLE_DIR, exist_ok=True)
except OSError:
    WRITABLE_DIR = BASE_DIR


def _wpath(name):
    """可写目录内文件路径。仅「本地默认目录（BASE_DIR/data）」做一次性旧文件迁移；
    云端（显式 ZCODE_DATA_DIR）绝不迁移——源机器的活跃数据不能被拖走。"""
    p = os.path.join(WRITABLE_DIR, name)
    is_local_default = WRITABLE_DIR == os.path.join(BASE_DIR, "data")
    legacy = os.path.join(BASE_DIR, name)
    if is_local_default and not os.path.exists(p) and os.path.exists(legacy):
        try:
            os.replace(legacy, p)
        except OSError:
            pass
    return p


ARGS = None  # populated in main()

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
EM_UT = "b2884a393a59ad64002292a3e90d46a5"     # 东财公开前端通用 ut
SUGGEST_TOKEN = "D43BF722C8E33BDC906FB84D85E326E8"

FF_FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65"

# ---- 市场暗盘（数据口径移植自用户的 anpan-self / data_source.py）----
EM_UT_CLIST = "fa5fd1943c7b386f172d6893dbfba10b"   # 东财 clist 网页端公开 token
FS_ALL_STOCKS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
FS_BOARD_CON = "m:90+t:3"    # 概念板块
FS_BOARD_IND = "m:90+t:2"    # 行业板块
CLIST_FIELDS = "f12,f13,f14,f2,f3,f6,f62,f184,f66,f72,f8"   # f13=市场号（板块成分股拼 secid 用）

# ----------------------------------------------------------------------------
# 上游拉取：urllib 优先，失败自动切换 curl 兜底（东财 WAF 会间歇性掐断
# python-urllib 的 TLS 指纹，Windows 自带 curl.exe 的 schannel 指纹可通过），
# 双通道 + 多次重试，基本消掉「200+空响应体」「RemoteDisconnected」抖动。
# ----------------------------------------------------------------------------

def _curl_get(url, referer, timeout):
    """用 Windows 自带 curl.exe 拉取；失败返回 b''。
    CREATE_NO_WINDOW：子进程不弹控制台窗口（限流期本通道高频调用，弹框扰民）。"""
    try:
        p = subprocess.run(
            ["curl", "-s", "--max-time", str(timeout), "-A", UA,
             "-e", referer, "--compressed", url],
            capture_output=True, timeout=timeout + 5,
            creationflags=_WIN_NO_WINDOW)
        return p.stdout or b""
    except Exception:  # noqa: BLE001
        return b""


# ---- keep-alive 连接池（2026-12-02）：urllib 每请求新建 TCP+TLS，东财 WAF 把"新建连接频率"
#      算进 IP 指纹放大限流压力；按主机复用连接（有界池，空闲 40s 回收，连接级故障丢弃重连一次）。
import http.client
from collections import deque

_UP_CONN_POOL = {}          # netloc -> deque[(conn, last_used_ts)]
_UP_CONN_LOCK = threading.Lock()
_UP_CONN_IDLE_MAX = 40      # 秒：WAF 会先掐空闲 keep-alive，取出时超限即弃
_UP_CONN_MAX_HOST = 8      # 每主机池上限，超出关闭最旧


def _urllib_get(url, referer, timeout):
    """keep-alive 池化 GET（签名不变：成功→bytes ；空响应体→b''（调用方判失败）；网络故障→raise）。"""
    u = urllib.parse.urlsplit(url)
    host, _, port_s = u.netloc.rpartition(":")
    port = int(port_s) if port_s else (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    headers = {"User-Agent": UA, "Referer": referer, "Accept": "*/*",
               "Accept-Encoding": "gzip"}
    conn = None
    for attempt in (1, 2):
        if conn is None:
            with _UP_CONN_LOCK:
                dq = _UP_CONN_POOL.setdefault(u.netloc, deque())
                while dq:
                    c, ts = dq.popleft()
                    if time.time() - ts < _UP_CONN_IDLE_MAX:
                        conn = c
                        break
                    try:
                        c.close()
                    except Exception:  # noqa: BLE001
                        pass
        if conn is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(host, port, timeout=timeout)
        try:
            conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            if r.status != 200:
                raise RuntimeError("HTTP %d" % r.status)
            body = r.read()
            if (r.getheader("Content-Encoding") or "").lower() == "gzip":
                import gzip
                body = gzip.decompress(body)
            if (r.getheader("Connection") or "").lower() != "close":
                with _UP_CONN_LOCK:
                    dq = _UP_CONN_POOL.setdefault(u.netloc, deque())
                    dq.append((conn, time.time()))
                    while len(dq) > _UP_CONN_MAX_HOST:
                        oc, _ = dq.popleft()
                        try:
                            oc.close()
                        except Exception:  # noqa: BLE001
                            pass
                conn = None      # 已归还池
            return body
        except Exception:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            conn = None          # 连接级故障（WAF 掐断/空闲被回收）→ 丢弃重连再试一次
            # 连接级故障（东财 keep-alive 被 WAF 重置 WinError 10054）：同主机池里的其它
            # keep-alive 连接大概率也已被重置 → 全部丢弃，避免后续请求继续取到死连接、
            # 级联 10054 触发熔断把该主机拖到「不可用」只能重启恢复（2026-12-28 顶栏/量能/竞价
            # 集体卡 stale 的根因）。下次请求用全新连接，成功后再回填池。
            with _UP_CONN_LOCK:
                dq = _UP_CONN_POOL.get(u.netloc)
                if dq:
                    for pc, _ in dq:
                        try:
                            pc.close()
                        except Exception:  # noqa: BLE001
                            pass
                    dq.clear()
            if attempt == 2:
                raise
    raise RuntimeError("unreachable")


# ---- 上游熔断（按主机）+ 指数退避：东财对高频 IP 重置连接（RemoteDisconnected）做软封禁；
#      封禁期继续 5min 一轮探测会不断打断 WAF 的 IP 信誉恢复（"闪烁状"反复横跳的机制）。
#      同主机 60s 内连败 3 次 → 熔断；冷却时长按连续触发次数 5→15→30min 递增（封顶 30min），
#      任一次成功即整体复位。熔断期间 fetch_upstream 快速失败、不打网络。 ----
UP_HEALTH = {}            # netloc -> {"fails": [ts...], "open_until": float, "level": int}
UP_HEALTH_LOCK = threading.Lock()
UP_FAIL_WINDOW = 60       # 秒
UP_FAIL_THRESHOLD = 3     # 次
UP_COOLDOWN_STEPS = (300, 900, 1800)   # 5→15→30min 封顶（2026-12-02：首跳保持 5min 与原固定探测一致不回退；
                                       #   反复触发才递增，封顶 30min——原 120min 对看板太久，限流期会卡「不可用」过久）
UP_STUCK_SECS = 15 * 60    # 全源「零成功」超过此时长即判上游层卡死 → 进程内整体重置（_upstream_selfheal_loop）
_UP_LAST_SUCCESS = {"ts": time.time()}   # 最近一次任一上游源成功时刻（正常轮询应持续刷新；卡死时停滞 → 触发自愈）


def _up_circuit_open(netloc):
    with UP_HEALTH_LOCK:
        h = UP_HEALTH.get(netloc)
        if not h:
            return False
        now = time.time()
        if now < h["open_until"]:
            return True
        if h["fails"]:
            recent = [t for t in h["fails"] if now - t <= UP_FAIL_WINDOW]
            h["fails"] = recent
            if len(recent) >= UP_FAIL_THRESHOLD:
                h["level"] = min(h.get("level", 0) + 1, len(UP_COOLDOWN_STEPS))
                h["open_until"] = now + UP_COOLDOWN_STEPS[h["level"] - 1]
                return True
        return False


def _up_circuit_note(netloc, ok):
    with UP_HEALTH_LOCK:
        h = UP_HEALTH.setdefault(netloc, {"fails": [], "open_until": 0.0, "level": 0})
        if ok:
            h["fails"] = []
            h["open_until"] = 0.0
            h["level"] = 0      # 成功＝信誉恢复中，退避复位到基础 15min
        else:
            now = time.time()
            h["fails"].append(now)
            h["fails"] = [t for t in h["fails"] if now - t <= UP_FAIL_WINDOW]
            if len(h["fails"]) >= UP_FAIL_THRESHOLD:
                h["level"] = min(h.get("level", 0) + 1, len(UP_COOLDOWN_STEPS))
                h["open_until"] = now + UP_COOLDOWN_STEPS[h["level"] - 1]


LAST_OK_CHANNEL = {"fn": None}   # 上次成功通道粘滞：夜间 urllib 被上游断连时省掉白付的失败代价


def fetch_upstream(url, referer, tries=4, timeout=10):
    netloc = urllib.parse.urlparse(url).netloc
    if _up_circuit_open(netloc):
        raise RuntimeError("upstream circuit open: " + netloc)
    last = None
    urllib_first = (LAST_OK_CHANNEL["fn"] != _curl_get)
    for i in range(1, tries + 1):
        # 首选上次成功的通道；未记忆时奇数次 urllib、偶数次 curl 交替
        order = ((_urllib_get, _curl_get) if urllib_first else (_curl_get, _urllib_get)) \
            if LAST_OK_CHANNEL["fn"] is None else \
            ((LAST_OK_CHANNEL["fn"],) + ((_curl_get, _urllib_get) if LAST_OK_CHANNEL["fn"] is _urllib_get else (_urllib_get, _curl_get)))
        for fn in order:
            try:
                body = fn(url, referer, timeout)
                if body:
                    LAST_OK_CHANNEL["fn"] = fn
                    _up_circuit_note(netloc, True)
                    _UP_LAST_SUCCESS["ts"] = time.time()
                    return body
                last = RuntimeError("empty body (attempt %d)" % i)
            except Exception as e:  # noqa: BLE001
                last = e
        time.sleep(0.3 * i)
    _up_circuit_note(netloc, False)
    raise last


def _upstream_selfheal_loop():
    """上游层「卡死」进程内自愈（2026-12-28：顶栏/量能/竞价集体卡 stale、只有重启才恢复的根治）。
    判据＝「全部上游源持续 UP_STUCK_SECS 零成功」——正常轮询下各模块高频打上游、总有源成功；
    只有连接池被死 keep-alive 投毒/熔断路卡住/通道粘滞等「层内故障」会让全源零成功。此时整体
    重置（flush 连接池＋复位各主机熔断＋清通道粘滞），等价一次「轻重启」但不动进程、不影响其它模块。
    注意：单一源（如东财）被 WAF 限流、但新浪/腾讯仍成功 → _UP_LAST_SUCCESS 持续刷新 → **不触发**，
    不误伤东财限流期的既有兜底。"""
    while True:
        time.sleep(60)
        now = time.time()
        if now - _UP_LAST_SUCCESS["ts"] < UP_STUCK_SECS:
            continue
        with _UP_CONN_LOCK:
            for dq in _UP_CONN_POOL.values():
                for c, _ in dq:
                    try:
                        c.close()
                    except Exception:  # noqa: BLE001
                        pass
                dq.clear()
        with UP_HEALTH_LOCK:
            for nl in list(UP_HEALTH):
                UP_HEALTH[nl] = {"fails": [], "open_until": 0.0, "level": 0}
        LAST_OK_CHANNEL["fn"] = None
        sys.stderr.write("[up-selfheal] %.0fs 无上游成功 → 重置连接池/熔断/通道粘滞（无需重启进程）\n"
                         % (now - _UP_LAST_SUCCESS["ts"]))


# ----------------------------------------------------------------------------
# 缓存：key → (过期时间, json 文本)
# ----------------------------------------------------------------------------
CACHE = {}
CACHE_LOCK = threading.Lock()
SINGLE_FLIGHT = {}
SINGLE_FLIGHT_LOCK = threading.Lock()


def cached_json(key, ttl, builder):
    now = time.time()
    with CACHE_LOCK:
        hit = CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    # single-flight：同一 key 并发只放一个 builder 去打上游
    with SINGLE_FLIGHT_LOCK:
        ev = SINGLE_FLIGHT.get(key)
        if ev is None:
            ev = threading.Event()
            SINGLE_FLIGHT[key] = ev
            owner = True
        else:
            owner = False
    if not owner:
        ev.wait(timeout=15)
        with CACHE_LOCK:
            hit = CACHE.get(key)
            if hit and hit[0] > now:
                return hit[1]
        disk = _lastgood_load(key)
        if disk:
            try:
                obj = json.loads(disk)
                if isinstance(obj, dict):
                    obj["stale"] = True
                    return json.dumps(obj, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
            return disk
        raise RuntimeError("upstream coalesce failed: " + key)
    try:
        payload = builder()
        with CACHE_LOCK:
            CACHE[key] = (now + ttl, payload)
        _lastgood_save(key, payload)
        return payload
    except Exception:
        # 旧包兜底：上游被限流/熔断期间，返回上一份好数据（标 stale），避免整站 502；
        # 前端按包内时间戳展示，标签追加「（延时数据）」
        with CACHE_LOCK:
            old = CACHE.get(key)
        if old:
            try:
                obj = json.loads(old[1])
                if isinstance(obj, dict):
                    obj["stale"] = True
                    return json.dumps(obj, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
            return old[1]
        disk = _lastgood_load(key)
        if disk:
            try:
                obj = json.loads(disk)
                if isinstance(obj, dict):
                    obj["stale"] = True
                    return json.dumps(obj, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
            return disk
        raise
    finally:
        with SINGLE_FLIGHT_LOCK:
            SINGLE_FLIGHT.pop(key, None)
        ev.set()


# ---- 最近一次成功包落盘（data/lastgood/）：进程重启或上游长期不可用时，
#      有磁盘旧包也能降级为「延时数据」而不是 502 空白 ----
LASTGOOD_DIR = _wpath("lastgood")
LASTGOOD_PREFIXES = ("snap:", "ffmin:", "ffday:", "chips:", "kline:", "hq:",
                     "sector:curves", "ulist:", "thememb:", "mkttheme:", "mktlink:",
                     "marketvolume", "mrank:", "mboard:", "mbstk:", "mbstk2:", "mpicks:",
                     "mxdark:", "mxh:", "sector:list", "sectorff:", "auction",
                     "sector:sinaalt")


def _lastgood_path(key):
    return os.path.join(LASTGOOD_DIR,
                        hashlib.md5(key.encode("utf-8")).hexdigest()[:16] + ".json")


def _lastgood_save(key, payload):
    # sector:curves 全量 22 板块包 ~0.5MB(盘中)~2.4MB(收盘) 需放宽上限（2026-11-24：
    # 旧 300k 上限导致完整包不落盘，限流期 stale 回退的是上午 11 板块残包 → 页面"卡在 11/22"）
    cap = 5000000 if key.startswith("sector:curves") else 300000
    if not isinstance(payload, str) or len(payload) > cap:
        return
    # 降级包（<18 板块，东财限流）不落盘：lastgood 永远保持最近一份完整 22 板块包
    if key.startswith("sector:curves") and '"degraded": true' in payload:
        return
    # 单调保护（2026-11-24：防残包把完整 22 板块 lastgood 覆盖）：新包板块数 < 现有则跳过；
    # >= 放行（允许同数量每日刷新）
    if key.startswith("sector:curves"):
        try:
            new_n = len(json.loads(payload).get("sectors") or [])
            old_n = len(json.loads(_lastgood_load(key)).get("sectors") or [])
            if new_n < old_n:
                return
        except Exception:  # noqa: BLE001
            pass
    if not any(key.startswith(p) for p in LASTGOOD_PREFIXES):
        return
    try:
        os.makedirs(LASTGOOD_DIR, exist_ok=True)
        p = _lastgood_path(key)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(p + ".tmp", p)
    except Exception:  # noqa: BLE001
        pass


def _lastgood_load(key):
    if not any(key.startswith(p) for p in LASTGOOD_PREFIXES):
        return None
    try:
        with open(_lastgood_path(key), "r", encoding="utf-8") as f:
            return f.read()
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------------------
# 上游实现
# ----------------------------------------------------------------------------

def up_sina_kline(symbol, scale, datalen):
    url = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
           "?symbol=%s&scale=%s&ma=no&datalen=%s" % (symbol, scale, datalen))
    body = fetch_upstream(url, "https://finance.sina.com.cn/")
    return body.decode("utf-8", "replace")


def up_sina_kline_rows(symbol, scale, datalen):
    txt = up_sina_kline(symbol, scale, datalen)
    arr = json.loads(txt)
    if not isinstance(arr, list):
        raise ValueError("sina kline payload")
    out = []
    for k in arr:
        if not isinstance(k, dict) or "day" not in k:
            continue
        out.append({"day": k.get("day"), "close": k.get("close"), "amount": k.get("amount"),
                    "open": k.get("open"), "high": k.get("high"), "low": k.get("low"),
                    "volume": k.get("volume")})   # 日K(scale=240) 无 amount；5分钟K有
    return out


EM_UPSTREAMS = (
    "https://push2.eastmoney.com",
    "https://1.push2.eastmoney.com",
    "https://92.push2.eastmoney.com",
)

EM_HIS_UPSTREAMS = (
    "https://push2his.eastmoney.com",
    "https://33.push2his.eastmoney.com",
    "https://92.push2his.eastmoney.com",
)


def up_em_hq(secids, fields):
    q = urllib.parse.urlencode({
        "fltt": "2", "invt": "2", "secids": secids, "fields": fields,
    })
    n_ask = len([s for s in secids.split(",") if s.strip()])
    last = None
    for host in EM_UPSTREAMS:
        try:
            body = fetch_upstream(host + "/api/qt/ulist.np/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            if isinstance(d, dict) and d.get("data") and d["data"].get("diff") is not None:
                diff = d["data"]["diff"]
                n_got = len(diff) if isinstance(diff, list) else len(diff or {})
                # 完整性门：限流期东财常返回残包（只剩 1-2 行），残包抛异常走重试/兜底，
                # 否则前端按空列表渲染把整张表清空（2026-11-17「单只ETF当日表现」空白事故）
                if n_got >= max(1, int(n_ask * 0.8)):
                    return txt
                last = RuntimeError("hq partial diff %d/%d" % (n_got, n_ask))
                continue
            last = RuntimeError("hq payload no diff")
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def _pop_top(n):
    """东财股吧人气榜前 n（getAllCurrentList 为 POST 接口，100/页分页）。
    返回 [(code, rank), ...]，rank 越小越热。缓存 10 分钟，失败降级 []。"""
    def build():
        out, pages = [], (int(n) + 99) // 100
        for pno in range(1, pages + 1):
            req = urllib.request.Request(
                "https://emappdata.eastmoney.com/stockrank/getAllCurrentList",
                data=json.dumps({"appId": "appId01",
                                 "globalId": "786e4b21-7060-4f11-9a8b-b8a51605e5f0",
                                 "marketType": "", "pageNo": pno, "pageSize": 100}).encode(),
                headers={"User-Agent": UA, "Content-Type": "application/json",
                         "Referer": "https://em.eastmoney.com/", "Accept": "*/*"},
                method="POST")
            got = False
            for _ in range(2):
                try:
                    with urllib.request.urlopen(req, timeout=8) as r:
                        d = json.loads(r.read().decode("utf-8", "replace"))
                    data = d.get("data")
                    # 兼容两种结构：page1 直接回 data=[...]；其余页 data={list:[...]}
                    rows = data if isinstance(data, list) else ((data or {}).get("list") or [])
                    for x in rows:
                        sc = str(x.get("sc") or "")            # 形如 SZ000651 / SH600519
                        rk = x.get("rk")
                        if len(sc) >= 8 and isinstance(rk, int):
                            out.append((sc[2:], rk))
                    got = bool(rows)                           # 空页即止（榜单实际单页返回）
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(0.5)
            if not got:
                break
        return json.dumps(out, ensure_ascii=False)
    return json.loads(cached_json("gubapop:%d" % int(n), 600, build))


def _board_code_map():
    """板块名 → BK 代码（行业+概念全量，clist pz 硬顶 100 → 分页拉全）。缓存 1 小时。"""
    def build():
        mp = {}
        for fs in (FS_BOARD_IND, FS_BOARD_CON):
            got = 0
            for pn in range(1, 13):                     # 行业~496 / 概念~531，pz=100 分页
                try:
                    rows = norm_clist_rows(up_em_clist_pn(fs, pn))
                except Exception:  # noqa: BLE001
                    break
                if not rows:
                    break
                got += len(rows)
                for r in rows:
                    if r.get("n") and r.get("c"):
                        mp.setdefault(str(r["n"]), str(r["c"]))
                if len(rows) < 100:
                    break
            print("[lead-tags] b2c %s pages->%d rows=%d map=%d" % (fs, pn, got, len(mp)))
        return json.dumps(mp, ensure_ascii=False)
    return json.loads(cached_json("bname2code", 3600, build))


def up_em_clist_pn(fs, pn):
    """clist 分页版（pz=100 固定）：返回原始 diff 列表。"""
    q = urllib.parse.urlencode({
        "pn": str(pn), "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
        "fid": "f3", "fs": fs, "fields": "f12,f14,f3", "ut": EM_UT_CLIST,
    })
    body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + q,
                          "https://quote.eastmoney.com/", tries=2, timeout=8)
    d = json.loads(body.decode("utf-8", "replace"))
    return (d.get("data") or {}).get("diff") or []


def _board_code_map_cached():
    """请求路径专用：命中 1h 缓存才返回映射；否则后台预热并返回 {}（不阻塞响应）。"""
    with CACHE_LOCK:
        hit = CACHE.get("bname2code")
    if hit and hit[0] > time.time():
        try:
            return json.loads(hit[1])
        except Exception:  # noqa: BLE001
            return {}
    if not _LEAD_TAGS.get("bmapWarm"):
        _LEAD_TAGS["bmapWarm"] = True
        threading.Thread(target=_board_code_map, daemon=True).start()
    return {}


def _conc_gain_build():
    """当日概念板块涨幅 {板块名: %}（m:90+t:3 全量）。缓存 10 分钟。"""
    def build():
        mp = {}
        for pn in range(1, 8):
            try:
                rows = up_em_clist_pn(FS_BOARD_CON, pn)
            except Exception:  # noqa: BLE001
                break
            if not rows:
                break
            for r in rows:
                n, v = r.get("f14"), r.get("f3")
                if n and isinstance(v, (int, float)):
                    mp[str(n)] = round(v, 2)
            if len(rows) < 100:
                break
        return json.dumps(mp, ensure_ascii=False)
    return json.loads(cached_json("concgain", 600, build))


# ---- 板块龙头标签（领涨龙N / 人气龙N）：上游较慢（人气榜单页~2.5s）→ 后台线程补齐，不阻塞响应 ----
_LEAD_TAGS = {"date": "", "map": {}, "busy": False, "tries": 0}
_LEAD_LOCK = threading.Lock()


def _lead_tags_bg(date8, boards, codes_needed):
    """boards=[(板块名, BK码)]；算好后写入 _LEAD_TAGS（按交易日缓存）。
    领涨龙N＝板块成分按涨幅降序前三（clist fid=f3＝东财板块页「领涨」序）；
    人气龙N＝板块成分按股吧人气榜名次前三（东财股吧排名，仅取交集排序）。"""
    def work():
        try:
            m = {}
            pop_rank = {}
            try:
                for code, rk in _pop_top(500):
                    pop_rank.setdefault(code, rk)
            except Exception as e:  # noqa: BLE001
                print("[lead-tags] pop FAIL:", repr(e)[:120])
                pop_rank = {}
            ok_b = 0
            for hy, bc in boards:
                try:
                    cons = norm_clist_rows(up_em_clist("b:" + bc, "f3", 100))
                except Exception as e:  # noqa: BLE001
                    print("[lead-tags] board %s(%s) FAIL: %s" % (hy, bc, repr(e)[:100]))
                    continue
                ok_b += 1
                codes = [str(r["c"]) for r in cons if r.get("c")]
                for i, c in enumerate(codes[:3], 1):
                    m.setdefault(c, {"hy": hy, "lead": i})
                hot = sorted(((pop_rank[c], c) for c in codes if c in pop_rank), key=lambda t: t[0])
                for i, (rk, c) in enumerate(hot[:3], 1):
                    m.setdefault(c, {"hy": hy, "pop": i})
            print("[lead-tags] done: boards=%d/%d pop=%d lead=%d popTag=%d" % (
                ok_b, len(boards), len(pop_rank),
                sum(1 for v in m.values() if "lead" in v), sum(1 for v in m.values() if "pop" in v)))
            with _LEAD_LOCK:
                _LEAD_TAGS["date"] = date8
                _LEAD_TAGS["map"] = m
        except Exception as e:  # noqa: BLE001
            print("[lead-tags] work FAIL:", repr(e)[:160])
        finally:
            with _LEAD_LOCK:
                _LEAD_TAGS["busy"] = False
    threading.Thread(target=work, daemon=True).start()


def up_em_stockget(secid):
    """个股实时快照（qt/stock/get）：现价/涨跌/成交额/换手/量比/总市值 +
    资金分档（f135主力流入 f136主力流出 f137主力净 f140超大净 f143大单净 f146中单净 f149小单净）"""
    q = urllib.parse.urlencode({
        "invt": "2", "fltt": "2", "secid": secid,
        "fields": "f43,f44,f45,f46,f47,f48,f50,f57,f58,f60,f116,f117,"
                  "f135,f136,f137,f140,f143,f146,f149,f168,f169,f170",
    })
    last = None
    for host in EM_UPSTREAMS:
        try:
            body = fetch_upstream(host + "/api/qt/stock/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            if isinstance(d, dict) and d.get("data"):
                return txt
            last = RuntimeError("stock/get payload empty")
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def _sina_snapshot(secid):
    """东财 qt/stock/get 被限流时的快照兜底：新浪实时行情（GBK）对齐东财 fltt=2 字段。
    现价/昨收/涨跌/成交额/换手量(股→手)新浪有；量比/换手率/总市值/流通市值/主力分档新浪无 →
    None/0，前端按缺失处理；src=sina 标记降级口径。"""
    code = secid.split(".")[1]
    sym = ("sh" if secid.startswith("1.") else "sz") + code
    body = fetch_upstream("https://hq.sinajs.cn/list=" + sym,
                          "https://finance.sina.com.cn/", tries=2, timeout=8)
    m = re.search(r'var hq_str_%s="(.*)"' % re.escape(sym), body.decode("gbk", "replace"))
    if not m or not m.group(1):
        raise ValueError("sina snapshot empty")
    p = m.group(1).split(",")
    if len(p) < 10:
        raise ValueError("sina snapshot short")
    cur, prev = float(p[3]), float(p[2])
    if not cur:
        raise ValueError("sina snapshot no price")
    data = {
        "f43": cur, "f44": float(p[4]), "f45": float(p[5]), "f46": float(p[1]),
        "f47": int(float(p[8])) // 100,               # 股 → 手
        "f48": float(p[9]),
        "f50": None, "f57": code, "f58": p[0], "f60": prev,
        "f116": None, "f117": None,
        "f135": 0, "f136": 0, "f137": 0, "f140": 0, "f143": 0, "f146": 0, "f149": 0,
        "f168": None,
        "f169": round(cur - prev, 2),
        "f170": round((cur / prev - 1) * 100, 2) if prev else None,
    }
    return json.dumps({"data": data, "src": "sina"}, ensure_ascii=False)


def up_em_fflow(secid, klt, lmt):
    path = "kline/get" if klt == 1 else "daykline/get"
    hosts = EM_UPSTREAMS if klt == 1 else EM_HIS_UPSTREAMS
    q = urllib.parse.urlencode({
        "lmt": str(lmt), "klt": str(klt), "secid": secid, "ut": EM_UT,
        "fields1": "f1,f2,f3,f7", "fields2": FF_FIELDS2,
    })
    last = None
    for host in hosts:
        try:
            body = fetch_upstream(host + "/api/qt/stock/fflow/" + path + "?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            if not (isinstance(d, dict) and d.get("data") and d["data"].get("klines") is not None):
                raise ValueError("fflow payload")
            return txt
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def up_em_kline_daily(secid, lmt):
    """东财日K线（qt/stock/kline/get，前复权）：
    date,open,close,high,low,vol(手),amount(元),振幅,涨跌幅,涨跌额,换手率"""
    q = urllib.parse.urlencode({
        "secid": secid, "klt": "101", "fqt": "1", "end": "20500101",
        "lmt": str(lmt), "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61", "ut": EM_UT,
    })
    last = None
    for host in EM_HIS_UPSTREAMS:
        try:
            body = fetch_upstream(host + "/api/qt/stock/kline/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            if not (isinstance(d, dict) and d.get("data") and d["data"].get("klines") is not None):
                raise ValueError("kline payload")
            return txt
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def up_em_kline_min(secid, lmt):
    """东财分钟K线（qt/stock/kline/get klt=1）：行 "YYYY-MM-DD HH:MM,open,close,high,low,vol,amount(元),振幅"，
    amount＝该分钟增量成交额。"""
    q = urllib.parse.urlencode({
        "secid": secid, "klt": "1", "fqt": "1", "end": "20500101",
        "lmt": str(lmt), "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58", "ut": EM_UT,
    })
    last = None
    for host in EM_HIS_UPSTREAMS:
        try:
            body = fetch_upstream(host + "/api/qt/stock/kline/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            if not (isinstance(d, dict) and d.get("data") and d["data"].get("klines") is not None):
                raise ValueError("kline payload")
            return json.loads(txt)
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def up_datacenter_report(report, filter_expr, sort_col, page_size, page=1):
    q = urllib.parse.urlencode({
        "sortColumns": sort_col, "sortTypes": "-1",
        "pageSize": str(page_size), "pageNumber": str(page),
        "reportName": report, "columns": "ALL",
        "source": "WEB", "client": "WEB",
        "filter": filter_expr,
    })
    body = fetch_upstream("https://datacenter-web.eastmoney.com/api/data/v1/get?" + q,
                          "https://data.eastmoney.com/")
    return body.decode("utf-8", "replace")


def up_suggest(q):
    qurl = urllib.parse.urlencode({"input": q, "type": "14", "count": "8", "token": SUGGEST_TOKEN})
    body = fetch_upstream("https://searchapi.eastmoney.com/api/suggest/get?" + qurl,
                          "https://www.eastmoney.com/", tries=2, timeout=6)
    return body.decode("utf-8", "replace")


# ----------------------------------------------------------------------------
# 业务端点
# ----------------------------------------------------------------------------

def api_kline(qs):
    symbol = qs.get("symbol", [""])[0].strip()
    scale = qs.get("scale", ["1"])[0].strip() or "1"
    datalen = int(qs.get("datalen", ["260"])[0] or 260)
    if not re.match(r"^(sh|sz|bj)[0-9]{6}$", symbol):
        raise ValueError("bad symbol")
    datalen = max(1, min(datalen, 1000))
    # 云端 live（新浪 kline）出口被掐时，回退本地推来的中继 kline（key 与 bundle 对齐）
    return _stock_live_or_relay(_symbol_to_secid(symbol), "kline_%s_%s" % (scale, datalen),
                                lambda: cached_json("kline:%s:%s:%d" % (symbol, scale, datalen), 30,
                                                   lambda: up_sina_kline(symbol, scale, datalen)))


KLINE_POOL = ThreadPoolExecutor(max_workers=3)   # 板块曲线构建并发：8→3（220 次 fflow 连发易把上游撞进限流，2026-11-14）


def api_ktrends(qs):
    symbols = [s.strip() for s in qs.get("symbols", [""])[0].split(",") if s.strip()]
    scale = qs.get("scale", ["1"])[0].strip() or "1"
    datalen = int(qs.get("datalen", ["260"])[0] or 260)
    symbols = symbols[:32]
    futures = {}
    for sym in symbols:
        futures[sym] = KLINE_POOL.submit(
            cached_json, "kline:%s:%s:%d" % (sym, scale, datalen), 30,
            lambda s=sym: up_sina_kline(s, scale, datalen))
    out = {}
    for sym, fut in futures.items():
        try:
            arr = json.loads(fut.result())
            rows = []
            for k in arr if isinstance(arr, list) else []:
                if isinstance(k, dict) and "day" in k:
                    rows.append({"day": k.get("day"), "close": k.get("close"),
                                 "amount": k.get("amount")})
            out[sym] = rows
        except Exception:  # noqa: BLE001
            out[sym] = []
    # 中继兜底：云端 live 任一标的分时为空（新浪出口被掐，20 ETF 全空）时，服本地推来的中继分时；
    # 只要 21 标的里有空的就用中继（中继含全 21），避免"指数有、ETF 空 → 0/20"
    return _relay_fallback("ktrends", json.dumps(out, ensure_ascii=False),
                          lambda d: (not d) or any((not v) for v in d.values()))


def codes_to_secids(codes):
    secids = []
    for c in codes:
        c = c.strip().lower()
        m = re.match(r"^(sh|sz|bj)([0-9]{6})$", c)
        if not m:
            continue
        mk = {"sh": "1", "sz": "0", "bj": "0"}.get(m.group(1), "1")
        secids.append(mk + "." + m.group(2))
    return secids


def api_hq(qs):
    codes = [c for c in qs.get("codes", [""])[0].split(",") if c.strip()]
    secids = codes_to_secids(codes)
    if not secids:
        raise ValueError("no valid codes")
    fields = "f2,f3,f6,f12,f14,f18"
    return cached_json("hq:%s" % ",".join(secids), 10,
                       lambda: up_em_hq(",".join(secids), fields))


def api_stock_snapshot(qs):
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")

    def build():
        try:
            return up_em_stockget(secid)
        except Exception:  # noqa: BLE001
            return _sina_snapshot(secid)      # 东财快照被限流 → 新浪实时行情兜底

    return _stock_live_or_relay(secid, "snapshot", lambda: cached_json("snap:" + secid, 10, build))


def api_stock_ffmin(qs):
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    return _stock_live_or_relay(secid, "ffmin",
                                lambda: cached_json("ffmin:" + secid, 60, lambda: up_em_fflow(secid, 1, 0)))


def _sina_ffday(secid, lmt):
    """新浪 MoneyFlow 日度资金流兜底（东财 fflow 被限流时启用）：
    主力净流入=r0_net(元)、收盘=trade、涨跌幅=changeratio*100。格式对齐 parseFfDay
    （p[1]=主力元；p[11]=收盘；p[12]=涨跌幅）。新浪不拆小/中/大/超大单，对应位补 0。"""
    code = secid.split(".")[1]
    daima = ("sh" if secid.startswith("1.") else "sz") + code
    n = max(20, min(lmt, 120))
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs"
           "?page=1&num=%d&sort=opendate&asc=0&daima=%s" % (n, daima))
    body = fetch_upstream(url, "https://finance.sina.com.cn/", tries=2, timeout=8)
    arr = json.loads(body.decode("utf-8", "replace"))
    if not isinstance(arr, list) or not arr:
        raise ValueError("sina moneyflow empty")
    klines = []
    for x in reversed(arr):  # 新浪按新→旧返回，反转为旧→新
        try:
            d = str(x.get("opendate") or "")
            main = float(x.get("r0_net") or 0)
            close = float(x.get("trade") or 0)
            pct = round(float(x.get("changeratio") or 0) * 100, 2)
        except Exception:  # noqa: BLE001
            continue
        if not d:
            continue
        klines.append("%s,%.0f,0,0,0,0,0,0,0,0,0,%.4f,%.2f" % (d, main, close, pct))
    if not klines:
        raise ValueError("sina moneyflow empty")
    return json.dumps({"data": {"klines": klines}, "src": "sina"}, ensure_ascii=False)


def _ffday_build(secid, lmt):
    """日度资金流：东财优先（五档完整拆分），被限流时先回退「上一份东财好数据」
    （lastgood，五档完整但延时），仍无才回退新浪（仅主力口径 r0_net、构成位全零）。
    两条路输出格式一致（klines 行 p[1]=主力净额元），调用方可无差别消费；
    前端按 src=sina / stale 标记提示降级口径。"""
    key = "ffday:%s:%d" % (secid, lmt)
    try:
        return up_em_fflow(secid, 101, lmt)
    except Exception:  # noqa: BLE001
        # 直接 raise 让 cached_json 走 lastgood 也可以，但那样 builder 抛错后拿到的
        # 旧包不含 src 标记；这里显式取 lastgood 并要求「非新浪」口径，防止
        # 曾经兜底过的全零构成数据在 lastgood 里反复循环。
        try:
            disk = _lastgood_load(key)
            if disk:
                obj = json.loads(disk)
                if isinstance(obj, dict) and obj.get("src") != "sina" \
                        and (obj.get("data") or {}).get("klines"):
                    obj["stale"] = True
                    return json.dumps(obj, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
        return _sina_ffday(secid, lmt)


def api_stock_ffday(qs):
    secid = qs.get("secid", [""])[0].strip()
    lmt = int(qs.get("lmt", ["120"])[0] or 120)
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    lmt = max(10, min(lmt, 250))
    return _stock_live_or_relay(secid, "ffday",
                                lambda: cached_json("ffday:%s:%d" % (secid, lmt), 120,
                                                   lambda: _ffday_build(secid, lmt)))


def api_stock_klineturnover(qs):
    """日K换手率序列（东财日K f61，%）：给前端日K图 tooltip 按日期对齐用。
    新浪日K无换手字段，单独从这里补。"""
    secid = qs.get("secid", [""])[0].strip()
    lmt = int(qs.get("lmt", ["180"])[0] or 180)
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    lmt = max(10, min(lmt, 250))

    def build():
        d = json.loads(up_em_kline_daily(secid, lmt))
        out = []
        for line in (d.get("data") or {}).get("klines") or []:
            p = line.split(",")
            out.append({"date": p[0], "turnover": p[10] if len(p) > 10 else None})
        return json.dumps({"ok": True, "data": out}, ensure_ascii=False)

    return _stock_live_or_relay(secid, "klineturnover",
                                lambda: cached_json("klturn:%s:%d" % (secid, lmt), 120, build))


def calc_chip_dist(krows, circ_shares, nb=48, decay_coef=1.0):
    """换手衰减筹码分布（与 App 口径接近：250 日窗口 + 三角形分布，
    九阳实测均价 21.80 vs App 21.79）。
    krows: [(date,o,c,h,l,vol手,amt元)] 按日期正序。
    decay_coef: 衰减系数（战法大全 p242：流通市值<500亿 1.66 / 500-1000亿 2.2 / 千亿+ 3.48；
    默认 1.0＝原口径）。系数>1 表示同样换手产生更快衰减（筹码更“新”）。
    返回 ([(桶中价, 筹码股数)...] 价格升序, 均价, lo, hi)。"""
    lo = min(r[4] for r in krows)
    hi = max(r[3] for r in krows)
    if hi <= lo:
        hi = lo + 0.01
    step = max(0.01, math.ceil((hi - lo) / nb / 0.01) * 0.01)
    b0 = math.floor(lo / step + 1e-9) * step
    n = int(round((hi - b0) / step)) + 1
    centers = [b0 + i * step + step / 2 for i in range(n)]
    buckets = [0.0] * n
    decay_day = 0.5 ** (1.0 / 60.0)  # 流通股本缺失时的兜底：60 日半衰期

    def bidx(p):
        i = int((p - b0) / step)
        return max(0, min(n - 1, i))

    for r in krows:
        _d, o, c, h, l, vol, _amt = r
        total = vol * 100.0
        if circ_shares and circ_shares > 0:
            decay = 1.0 - min(1.0, total * decay_coef / circ_shares)
        else:
            decay = decay_day
        for i in range(n):
            buckets[i] *= decay
        apx = (o + c + h + l) / 4.0
        i0, i1 = bidx(l), bidx(h)
        if i1 <= i0:
            buckets[i0] += total
            continue
        w = []
        for i in range(i0, i1 + 1):
            wgt = 1.0 - abs(centers[i] - apx) / max(apx - l, h - apx, centers[i] - apx, 1e-9)
            w.append(max(0.05, wgt))
        s = sum(w)
        for i, wgt in zip(range(i0, i1 + 1), w):
            buckets[i] += total * wgt / s
    tot = sum(buckets)
    avg = (sum(centers[i] * buckets[i] for i in range(n)) / tot) if tot else (lo + hi) / 2
    return list(zip(centers, buckets)), avg, lo, hi


def _chip_conc90(buckets):
    """90% 筹码集中度（战法大全 p244 通达信口径）：取筹码 5%~95% 分位的价格区间，
    集中度 = (hi-lo)/(hi+lo)*100。<15 高度集中、>30 分散警戒、>50 高位危险。
    返回 (集中度%, lo90, hi90)；空数据返回 (None, None, None)。"""
    tot = sum(v for _, v in buckets)
    if tot <= 0:
        return None, None, None
    acc, lo90, hi90 = 0.0, None, None
    for px, v in buckets:
        if lo90 is None and acc + v >= tot * 0.05:
            lo90 = px
        if acc + v >= tot * 0.95:
            hi90 = px
            break
        acc += v
    if lo90 is None or hi90 is None or (hi90 + lo90) <= 0:
        return None, None, None
    return round((hi90 - lo90) / (hi90 + lo90) * 100, 1), round(lo90, 2), round(hi90, 2)


def api_stock_chips(qs):
    """主力透视：筹码分布(250日换手衰减) + 主力成本估算(主力净流入日 VWAP)。
    口径：主力＝超大单+大单（f52）；成本仅在主力净流入日统计，属本地估算。"""
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")

    def build():
        try:
            kd = json.loads(up_em_kline_daily(secid, 250))
            kraw = kd.get("data") or {}
            krows = []
            for line in kraw.get("klines") or []:
                p = line.split(",")
                krows.append((p[0], float(p[1]), float(p[2]), float(p[3]),
                              float(p[4]), int(float(p[5])), float(p[6])))
            name = kraw.get("name", "")
        except Exception:  # noqa: BLE001
            # 东财 push2his 被限流：回退新浪日K（无成交额/换手 → VWAP 代理价用收盘；
            # 流通股本未知 → 筹码分布走 60 日半衰期衰减兜底）
            srows = up_sina_kline_rows(_sina_sym(secid.split(".")[1]), 240, 250)
            krows, name = [], ""
            for r in srows:
                try:
                    o = float(r.get("open") or 0); c = float(r.get("close") or 0)
                    h = float(r.get("high") or 0); l = float(r.get("low") or 0)
                    vol = int(float(r.get("volume") or 0)) // 100   # 新浪日K量为股 → 手
                    amt = float(r.get("amount") or 0)
                except Exception:  # noqa: BLE001
                    continue
                if not c or vol <= 0:
                    continue
                if not amt:
                    amt = vol * 100.0 * c      # 无成交额：用收盘价做 VWAP 代理价
                krows.append((str(r.get("day"))[:10], o, c, h, l, vol, amt))
        if len(krows) < 10:
            raise ValueError("kline too short")
        try:
            snap = json.loads(cached_json("snap:" + secid, 10,
                                           lambda: up_em_stockget(secid)))
            sd = snap.get("data") or {}
            price = float(sd.get("f43") or 0)
            circ = float(sd.get("f117") or 0) / price if (sd.get("f117") and price) else None
        except Exception:  # noqa: BLE001
            # 东财快照被限流：现价回退新浪 hq（名称顺带补上），流通股本缺失走衰减兜底
            price, circ = 0.0, None
            q = _sina_quotes(secid)
            if q:
                price = float(q[0].get("p") or 0)
                name = q[0].get("n") or name
        buckets, avg_cost, lo, hi = calc_chip_dist(krows, circ)
        # 主力成本：近 120 日（上游上限）主力净流入日，按净流入额加权日均价
        ffd = json.loads(cached_json("ffday:%s:120" % secid, 120,
                                     lambda: _ffday_build(secid, 120)))
        ffrows = []
        for line in (ffd.get("data") or {}).get("klines") or []:
            p = line.split(",")
            ffrows.append((p[0], float(p[1])))
        kmap = {r[0]: r for r in krows}

        def vwap(rows):
            num = den = 0.0
            for dt, m in rows:
                if m <= 0:
                    continue
                r = kmap.get(dt)
                if not r or r[5] <= 0:
                    continue
                px = r[6] / (r[5] * 100.0)
                num += m * px
                den += m
            return round(num / den, 2) if den else None

        main_cost = vwap(ffrows)
        main_cost20 = vwap(ffrows[-20:])
        out = {
            "ok": True, "secid": secid, "name": name,
            "price": price, "window": len(krows),
            "avgCost": round(avg_cost, 2), "pmin": round(lo, 2), "pmax": round(hi, 2),
            "buckets": [{"p": round(bp, 2), "v": round(v, 0)} for bp, v in buckets],
            "mainCost": main_cost, "mainCost20": main_cost20,
            "mainPnlPct": round((price - main_cost) / main_cost * 100, 1)
                          if (main_cost and price) else None,
        }
        return json.dumps(out, ensure_ascii=False)

    return _stock_live_or_relay(secid, "chips",
                                lambda: cached_json("chips:" + secid, 300, build))


def api_stock_block(qs):
    code = qs.get("code", [""])[0].strip()
    lmt = int(qs.get("lmt", ["60"])[0] or 60)
    if not re.match(r"^[0-9]{6}$", code):
        raise ValueError("bad code")
    lmt = max(5, min(lmt, 200))
    filt = '(SECURITY_CODE="%s")' % code
    return cached_json("block:%s:%d" % (code, lmt), 600,
                       lambda: up_datacenter_report("RPT_DATA_BLOCKTRADE", filt,
                                                    "TRADE_DATE", lmt))


def api_stock_lhb(qs):
    code = qs.get("code", [""])[0].strip()
    lmt = int(qs.get("lmt", ["30"])[0] or 30)
    if not re.match(r"^[0-9]{6}$", code):
        raise ValueError("bad code")
    lmt = max(5, min(lmt, 100))
    filt = '(SECURITY_CODE="%s")' % code
    return _stock_live_or_relay(_code_to_secid(code), "lhb",
                                lambda: cached_json("lhb:%s:%d" % (code, lmt), 600,
                                                   lambda: up_datacenter_report(
                                                       "RPT_DAILYBILLBOARD_DETAILSNEW", filt,
                                                       "TRADE_DATE", lmt)))


def api_stock_search(qs):
    q = qs.get("q", [""])[0].strip()
    if not q:
        raise ValueError("empty q")
    return cached_json("sug:" + q, 600, lambda: up_suggest(q))


# ----------------------------------------------------------------------------
# 市场暗盘（移植自 anpan-self：全市场资金流排行 / 板块暗盘 / 成分股 / 大涨候选）
# ----------------------------------------------------------------------------

def up_em_clist(fs, sort, size):
    """东财 clist 通用列表（资金流排行），返回原始 diff 列表。"""
    q = urllib.parse.urlencode({
        "pn": "1", "pz": str(size), "po": "1", "np": "1", "fltt": "2", "invt": "2",
        "fid": sort, "fs": fs, "fields": CLIST_FIELDS, "ut": EM_UT_CLIST,
    })
    last = None
    for host in EM_UPSTREAMS:
        try:
            body = fetch_upstream(host + "/api/qt/clist/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            txt = body.decode("utf-8", "replace")
            d = json.loads(txt)
            diff = (d.get("data") or {}).get("diff")
            if diff is None:
                raise ValueError("clist payload")
            return diff
        except Exception as e:  # noqa: BLE001
            last = e
    raise last


def norm_clist_rows(diff):
    """东财原始行 -> 前端友好行（金额统一亿元，元->亿）。"""
    def yi(v):
        try:
            return round(float(v) / 1e8, 3) if isinstance(v, (int, float)) else None
        except (TypeError, ValueError):
            return None
    out = []
    for d in diff:
        out.append({
            "c": d.get("f12"), "n": d.get("f14"),
            "p": d.get("f2"), "r": d.get("f3"),
            "a": yi(d.get("f6")),            # 成交额 亿
            "m": yi(d.get("f62")),           # 主力净流入 亿
            "mp": d.get("f184"),             # 主力净占比 %
            "h": yi(d.get("f66")),           # 超大单 亿
            "b": yi(d.get("f72")),           # 大单 亿
            "t": d.get("f8"),                # 换手率 %
        })
    return out


MARKET_IDX = (("1.000001", "sh000001"), ("0.399001", "sz399001"), ("0.399006", "sz399006"))


def _vol_daily_build():
    """三大指数日度成交额合计（元→亿），近 60 日。"""
    dd = {}
    for em, _sym in MARKET_IDX:
        try:
            d = json.loads(up_em_kline_daily(em, 70))
            for row in (d.get("data") or {}).get("klines") or []:
                f = row.split(",")
                if len(f) < 7:
                    continue
                dd[f[0]] = dd.get(f[0], 0.0) + float(f[6])
        except Exception:  # noqa: BLE001
            continue
    dates = sorted(dd)[-60:]
    if not dates:
        # 全失败（东财三指数日K全挂）→ 抛异常而非返回 "[]"：空结果不该被 cached_json 缓存
        # 3600s，否则上游恢复后 1 小时仍吃脏缓存；异常路径走 lastgood 兜底旧包。
        raise RuntimeError("vol daily: all index klines failed")
    full = [round(dd[x] / 1e8, 1) for x in dates]
    out = []
    for i, x in enumerate(dates):
        e = {"d": x, "amt": full[i]}
        for n, k in ((5, "ma5"), (20, "ma20")):          # 滚动均线（至当根；最后一根为今日实时）
            win = full[max(0, i - n + 1):i + 1]
            e[k] = round(sum(win) / len(win), 1)
        out.append(e)
    return json.dumps(out, ensure_ascii=False)


def _vol_shape_build(today_dash):
    """近 20 个完整日的「5 分钟累计成交额占全天比」：mean/lo(p10)/hi(p90) 各 48 点。
    新浪 5 分钟K 一次 datalen=960≈20 日；另附 昨日/今日 三指数 5 分钟累计曲线（亿元）供叠图。"""
    raw = {}   # day -> {sym: [5min 成交额 ×48]}
    for _em, sym in MARKET_IDX:
        try:
            rows = up_sina_kline_rows(sym, 5, 960)
        except Exception:  # noqa: BLE001
            rows = []
        days = {}
        for r in rows:
            day = str(r.get("day") or "")[:10]
            if not day or r.get("amount") is None:
                continue
            days.setdefault(day, []).append(float(r["amount"]))
        for day, vals in days.items():
            if len(vals) < 24:                     # 残缺日（<半天）不用
                continue
            raw.setdefault(day, {})[sym] = vals[:48]
    def cum3(day, sym_map):
        n = min(len(v) for v in sym_map.values())
        out, acc = [0.0] * n, 0.0
        for i in range(n):
            acc += sum(v[i] for v in sym_map.values())
            out[i] = round(acc / 1e8, 1)
        return out
    complete = [d for d in raw if d != today_dash and len({k: v for k, v in raw[d].items() if len(v) >= 46}) >= 2]
    days_sorted = sorted(complete, reverse=True)[:20]
    if len(days_sorted) < 5:
        # 新浪 5minK 拿不到 ≥5 个完整日 → 抛异常而非 {"ok":False}（避免空包被缓存 3600s）
        raise RuntimeError("vol shape: %d complete days < 5" % len(days_sorted))
    def q(vals, p):
        v = sorted(vals)
        k = (len(v) - 1) * p
        f = int(k)
        return v[f] + (v[min(f + 1, len(v) - 1)] - v[f]) * (k - f)
    mean, lo, hi = [0.0] * 48, [0.0] * 48, [0.0] * 48
    day_cum = {}                                    # day → 48 点三指数累计（亿元）
    for d in days_sorted:
        c = cum3(d, raw[d])
        if c and c[-1] > 0:
            day_cum[d] = c
    if not day_cum:
        raise RuntimeError("vol shape: no complete day with volume")
    for j in range(48):
        col = [c[j] / c[-1] for c in day_cum.values() if len(c) > j]
        if not col:
            continue
        mean[j] = sum(col) / len(col)
        lo[j] = q(col, 0.10)
        hi[j] = q(col, 0.90)
    out = {"ok": True, "days": len(days_sorted), "mean": mean, "lo": lo, "hi": hi}
    out["daily20"] = [{"d": d, "amt": day_cum[d][-1]} for d in sorted(day_cum)]   # 新浪口径日度全天额（亿），东财日K限流兜底
    yday = next((d for d in sorted(raw, reverse=True) if d < today_dash), None)
    if yday and len(raw[yday]) >= 2:
        out["yest"] = {"date": yday, "cum": cum3(yday, {s: v for s, v in raw[yday].items() if len(v) >= 46})}
    if today_dash in raw and len(raw[today_dash]) >= 1:
        out["today5"] = {"date": today_dash,
                         "cum": cum3(today_dash, {s: v for s, v in raw[today_dash].items() if len(v) >= 24}),
                         "n": min(len(v) for v in raw[today_dash].values())}
    return json.dumps(out, ensure_ascii=False)


def _vol_today5_build():
    """新浪 5 分钟K 的「今日盘中」累计曲线（三指数，未走完 n<48 点）。
    东财分钟K 被限流时的盘中兜底：休市日自动空。量额单位元→亿。"""
    import datetime as _dt
    now = _dt.datetime.now()
    today_dash = "%04d-%02d-%02d" % (now.year, now.month, now.day)
    raw = {}
    for _em, sym in MARKET_IDX:
        try:
            rows = up_sina_kline_rows(sym, 5, 48)
        except Exception:  # noqa: BLE001
            continue
        vals = [float(r["amount"]) for r in rows
                if str(r.get("day") or "").startswith(today_dash) and r.get("amount") is not None]
        if vals:
            raw[sym] = vals
    if len(raw) < 2:
        return json.dumps({}, ensure_ascii=False)
    n = min(len(v) for v in raw.values())
    acc, out = 0.0, []
    for i in range(n):
        acc += sum(v[i] for v in raw.values())
        out.append(round(acc / 1e8, 1))
    return json.dumps({"date": today_dash, "cum": out, "n": n}, ensure_ascii=False)


def api_market_volume(qs):
    """全市场量能：三大指数日度成交额序列 + 今日分时累计 + 当日全天预测。
    口径说明：三指数（上证综指+深成指+创业板指）成交额合计 ≈ 两市总额 4~6 成，
    作「量能代理口径」——环比/分位/倍数关系与全市场一致，绝对值勿当两市总额。"""
    date_dash = (qs.get("date", [""])[0] or "").strip() or None   # 预留，缺省今日

    def build():
        import datetime as _dt
        now = _dt.datetime.now()
        today_dash = "%04d-%02d-%02d" % (now.year, now.month, now.day)
        daily = []
        try:
            daily = json.loads(cached_json("voldaily", 3600, _vol_daily_build))
        except Exception:  # noqa: BLE001   东财日K限流时走 shape.daily20 兜底，不炸整包
            pass
        try:
            shape = json.loads(cached_json("voldayshape:%s" % today_dash, 3600,
                                           lambda: _vol_shape_build(today_dash)))
        except Exception:  # noqa: BLE001
            shape = {}
        # ---- 今日/昨日分时累计（增量→累计，三指数同步时刻求和） ----
        by_date = {}
        sina_fallback = False
        for em, _sym in MARKET_IDX:
            try:
                d = up_em_kline_min(em, 400)
                for row in (d.get("data") or {}).get("klines") or []:
                    f = row.split(",")
                    if len(f) < 7:
                        continue
                    day8, hhmm = f[0][:10], f[0][11:16]
                    mm = by_date.setdefault(day8, {})
                    mm[hhmm] = mm.get(hhmm, 0.0) + float(f[6] or 0)
            except Exception:  # noqa: BLE001
                continue
        def cum_of(dm):
            ts, out_t, out_c, acc2 = sorted(dm), [], [], 0.0
            for t in ts:
                acc2 += dm[t]
                out_t.append(t)
                out_c.append(round(acc2 / 1e8, 1))
            return out_t, out_c
        times, cum = cum_of(by_date.get(today_dash, {}))
        cum_sina = False
        if not times:
            # 盘中兜底：东财分钟K 被限流（by_date 今日缺失）→ 新浪 5 分钟K「今日盘中」
            # （90s 独立缓存 voltoday5；休市日自动空；量额与 mean/lo/hi 同为新浪 5 分钟口径）
            try:
                t5 = json.loads(cached_json("voltoday5", 90, _vol_today5_build)) or {}
            except Exception:  # noqa: BLE001
                t5 = {}
            if t5.get("cum") and t5.get("date") == ("%04d-%02d-%02d" % (now.year, now.month, now.day)):
                n5 = len(t5["cum"])
                times = []
                for j in range(n5):
                    mm = 570 + 5 * (j + 1)
                    if mm > 690:
                        mm += 90                      # 跳过午休 11:30/13:00
                    times.append("%02d:%02d" % (mm // 60, mm % 60))
                cum = list(t5["cum"])
                today_dash = t5["date"]
                cum_sina = True
        if not times and by_date:
            # 休市日（周末/节假日）今日无分时 → 回退最近交易日的分时曲线（2026-11-14）：
            # ticker「三指数成交额/预计全天」与 part3 量能 KPI 显示最近交易日口径。
            # forecast 块无需特判：全天已走完时 pred≈cum 尾值、vsYesterday=该日 vs 前一日。
            fb8 = max(by_date)
            times, cum = cum_of(by_date[fb8])
            today_dash = fb8
        yest = shape.get("yest") or {}
        if not times and yest.get("cum"):
            # 二级兜底：东财分钟K也被限流（如深夜限流窗口，by_date 全空）→
            # 新浪 5 分钟口径的最近交易日累计曲线（shape.yest，48 点，尾值≈全天额）
            n = len(yest["cum"])
            times = []
            for j in range(n):
                mm = 570 + 5 * (j + 1)
                if mm > 690:
                    mm += 90                      # 跳过午休 11:30/13:00
                times.append("%02d:%02d" % (mm // 60, mm % 60))
            cum = list(yest["cum"])
            today_dash = yest["date"]
            cum_sina = True
        # 对比序列口径必须与 cum 一致：cum 走新浪（盘中兜底/休市回退）→ 对比序列同用新浪 daily20，
        # 否则「新浪累计」比「东财日K」会差 ~3 倍，导致 vsYesterday/vs5d/q60 全错（2026-11-16 修复）。
        if cum_sina and (shape.get("daily20") or []):
            daily = shape["daily20"]
        elif (not daily or len(daily) < 2) and (shape.get("daily20") or []):
            daily = shape["daily20"]          # 东财日K限流兜底：新浪口径近 20 日全天额（亿元）
        daily_has_today = not cum_sina          # 东财日K末行=今日未完成根（昨日=amts[-2]）；新浪 daily20 末行=昨日（昨日=amts[-1]）
        ycum = list(yest.get("cum") or [])
        # 昨日曲线＝新浪5分钟口径 → 按日K昨日全天值缩放对齐（两源同口径时 k≈1 不扭曲）
        prev_day = daily[-2] if (daily_has_today and len(daily) >= 2) else (daily[-1] if daily else None)
        if ycum and prev_day and ycum[-1] > 0 and yest.get("date") == prev_day["d"]:
            k = prev_day["amt"] / ycum[-1]
            ycum = [round(v * k, 1) for v in ycum]
        out = {"ok": True, "date": today_dash,
               "fallback": today_dash != "%04d-%02d-%02d" % (now.year, now.month, now.day),
               "today": {"times": times, "cum": cum, "asOf": times[-1] if times else ""},
               "yesterday": {"date": yest.get("date", ""), "cum": ycum},
               "daily": daily, "shape": shape, "forecast": {}}
        # ---- 当日全天预测（历史同时刻占比法） ----
        if cum and shape.get("mean") and len(times) >= 10:
            h, mi = int(times[-1][:2]), int(times[-1][3:5])
            mins = h * 60 + mi
            jm = (mins - (9 * 60 + 30)) if mins <= 11 * 60 + 30 else (mins - (13 * 60)) + 120
            jf = min(47.0, max(0.0, jm / 5.0 - 1.0))      # 11:30 = 第24根走完 → 落在 slot23
            j0 = int(jf)
            j1 = min(47, j0 + 1)
            w = jf - j0
            def at(cols):
                return cols[j0] * (1 - w) + cols[j1] * w
            r_mean, r_lo, r_hi = at(shape["mean"]), at(shape["lo"]), at(shape["hi"])
            cum_now = cum[-1]
            preds = {}
            for name, r in (("pred", r_mean), ("predLo", r_hi), ("predHi", r_lo)):
                preds[name] = round(cum_now / r, 1) if r > 0.001 else None
            # 60 日分位 + 对比基准（昨日/5日均的索引随 daily 源语义切换，见 daily_has_today）
            amts = [x["amt"] for x in daily]
            pred = preds["pred"]
            if daily_has_today:
                y_ref = amts[-2] if len(amts) >= 2 else None
                last5 = amts[-6:-1] if len(amts) >= 6 else amts[:-1] or [0]
                complete = amts[:-1] if times else amts     # 东财末行=今日未完成根 → 剔除
            else:
                y_ref = amts[-1] if amts else None           # 新浪 daily20：末行=昨日（完整日）
                last5 = amts[-5:]
                complete = amts                               # 全部为完整日
            out["forecast"] = dict(preds, cumNow=cum_now, asOf=times[-1],
                                   rMean=round(r_mean, 4))
            out["forecast"]["vsYesterdayPct"] = (round((pred / y_ref - 1) * 100, 1)
                                                 if pred is not None and y_ref else None)
            out["forecast"]["vs5dPct"] = (round((pred / (sum(last5) / len(last5)) - 1) * 100, 1)
                                         if pred is not None and last5 and last5[0] else None)
            if pred is not None and complete:
                out["forecast"]["q60"] = round(sum(1 for a in complete if a <= pred) / len(complete), 2)
        return json.dumps(out, ensure_ascii=False)

    # 中继兜底（2026-12-03）：云端 live 全空（东财/新浪出口被掐）时，服本地推来的中继数据
    try:
        result = cached_json("marketvolume", 60, build)
    except Exception:  # noqa: BLE001
        result = json.dumps({"ok": False, "unavailable": True})
    return _relay_fallback("marketvolume", result,
                          lambda d: not (d.get("daily") or (d.get("today") or {}).get("cum")))


def api_market_rank(qs):
    size = min(max(int(qs.get("size", ["20"])[0] or 20), 5), 50)
    sort = qs.get("sort", ["f62"])[0]
    if sort not in ("f62", "f3", "f6"):
        sort = "f62"
    def build():
        return json.dumps(norm_clist_rows(up_em_clist(FS_ALL_STOCKS, sort, size)),
                          ensure_ascii=False)
    return cached_json("mrank:%s:%d" % (sort, size), 30, build)


def api_market_boards(qs):
    btype = qs.get("type", ["concept"])[0]
    size = min(max(int(qs.get("size", ["12"])[0] or 12), 5), 30)
    fs = FS_BOARD_CON if btype != "industry" else FS_BOARD_IND
    def build():
        rows = norm_clist_rows(up_em_clist(fs, "f62", size))
        for r in rows:
            r["type"] = "industry" if btype == "industry" else "concept"
        return json.dumps(rows, ensure_ascii=False)
    return cached_json("mboard:%s:%d" % (btype, size), 60, build)


def api_market_boardstocks(qs):
    code = qs.get("code", [""])[0].strip().upper()
    size = min(max(int(qs.get("size", ["15"])[0] or 15), 5), 50)
    if not re.match(r"^BK[0-9]{4}$", code):
        raise ValueError("need board code like BK0800")
    def build():
        return json.dumps(norm_clist_rows(up_em_clist("b:" + code, "f62", size)),
                          ensure_ascii=False)
    return cached_json("mbstk:%s:%d" % (code, size), 60, build)


def api_market_picks(qs):
    """大涨候选（anpan-self 同款简化打分：涨幅 + max(0,主力净占比)×2）"""
    size = min(max(int(qs.get("size", ["15"])[0] or 15), 5), 30)
    def build():
        diff = up_em_clist(FS_ALL_STOCKS, "f3", 100)
        rows = norm_clist_rows(diff)
        for r in rows:
            chg = float(r["r"]) if isinstance(r["r"], (int, float)) else 0.0
            m = r["m"] if isinstance(r["m"], (int, float)) else 0.0
            a = r["a"] if isinstance(r["a"], (int, float)) else 0.0
            pct = (m / a * 100.0) if a else 0.0
            r["score"] = round(chg + max(0.0, pct) * 2, 2)
        rows.sort(key=lambda x: x.get("score") or 0, reverse=True)
        return json.dumps(rows[:size], ensure_ascii=False)
    return cached_json("mpicks:%d" % size, 60, build)


# ---- 盘口异动池（2026-11-10，push2ex，东财异动页同款） -----------------------
# getAllStockChanges 支持逗号合并多类型一次拉取；原始行 {tm,c,m,n,t,i}。
# 类型表与 info 渲染规则取自 quote.eastmoney.com/changes 页面脚本：
#   sl＝成交量（手×100，<1e6 显示手、否则万手）；change＝涨速（小数×100 显示 %）；
#   price＝价格（元）。t＝类型码，m＝市场（0 深 / 1 沪）。
CHANGES_TYPES = {
    4: "封涨停板", 8: "封跌停板", 16: "打开涨停板", 32: "打开跌停板",
    64: "有大买盘", 128: "有大卖盘", 256: "机构买单", 512: "机构卖单",
    8193: "大笔买入", 8194: "大笔卖出", 8195: "拖拉机买", 8196: "拖拉机卖",
    8201: "火箭发射", 8202: "快速反弹", 8203: "高台跳水", 8204: "加速下跌",
    8205: "买入撤单", 8206: "卖出撤单", 8207: "竞价上涨", 8208: "竞价下跌",
    8209: "高开5日线", 8210: "低开5日线", 8211: "向上缺口", 8212: "向下缺口",
    8213: "60日新高", 8214: "60日新低", 8215: "60日大幅上涨", 8216: "60日大幅下跌",
}
EM_UT_CHANGES = "7eea3edcaed734bea9cbfc24409ed989"   # push2ex 公开前端 ut

# info 渲染类别与方向（与东财异动页 et() 渲染一致）：price=价格元 / change=涨速小数 / sl=手数
CHANGES_KIND = {
    4: "price", 8: "price", 16: "price", 32: "price",
    8213: "price", 8214: "price",
    8201: "change", 8202: "change", 8203: "change", 8204: "change",
    8207: "change", 8208: "change", 8209: "change", 8210: "change",
    8211: "change", 8212: "change", 8215: "change", 8216: "change",
    64: "sl", 128: "sl", 256: "sl", 512: "sl",
    8193: "sl", 8194: "sl", 8195: "sl", 8196: "sl", 8205: "sl", 8206: "sl",
}
CHANGES_DIR = {
    4: 1, 32: 1, 64: 1, 256: 1, 8193: 1, 8195: 1,
    8201: 1, 8202: 1, 8206: 1, 8207: 1, 8209: 1, 8211: 1, 8213: 1, 8215: 1,
    8: -1, 16: -1, 128: -1, 512: -1, 8194: -1, 8196: -1,
    8203: -1, 8204: -1, 8205: -1, 8208: -1, 8210: -1, 8212: -1, 8214: -1, 8216: -1,
}


def _changes_txt(kind, info):
    """东财异动页 et() 同款渲染：sl 手数 / change 涨速% / price 元。"""
    try:
        n = float(info)
    except (TypeError, ValueError):
        return info or ""
    if kind == "sl":
        return ("%.0f手" % (n / 100)) if n < 1e6 else ("%.2f万手" % (n / 1e6))
    if kind == "change":
        return "%.2f%%" % (n * 100)
    return "%.2f元" % n


def _changes_ttl():
    """盘中 20s 短缓存；收盘后/节假日 600s（异动池无新增推送）。"""
    now = time.localtime()
    t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    if now.tm_wday <= 4 and 33300 <= t <= 54600:      # 9:15–15:10
        return 20
    return 600


def up_em_changes(ids, pagesize):
    q = urllib.parse.urlencode({
        "type": ",".join(ids), "ut": EM_UT_CHANGES,
        "pageindex": "0", "pagesize": str(pagesize), "dpt": "wzchanges",
    })
    body = fetch_upstream("https://push2ex.eastmoney.com/getAllStockChanges?" + q,
                          "https://quote.eastmoney.com/changes/", tries=2, timeout=8)
    d = json.loads(body.decode("utf-8", "replace"))
    data = d.get("data") or {}
    rows = data.get("allstock") or []
    out = []
    for r in rows:
        try:
            tm = str(r.get("tm"))
            if len(tm) == 5:
                tm = "0" + tm
            cid = int(r.get("t"))
            if cid not in CHANGES_TYPES or len(tm) != 6:
                continue
            raw_i = str(r.get("i") or "")
            # i 按类型：change＝"涨速小数,当时价,…"（第2段为价格）；price＝"价格,成交额,…"（第1段即价格）；sl＝"量,…"无价格
            segs = raw_i.split(",") if raw_i else []
            info = segs[0] if segs else ""
            kind = CHANGES_KIND.get(cid, "change")
            px = None
            try:
                if kind == "change" and len(segs) > 1:
                    px = float(segs[1])
                elif kind == "price":
                    px = float(info)
            except (TypeError, ValueError):
                px = None
            out.append({"tm": tm[:2] + ":" + tm[2:4] + ":" + tm[4:],
                        "code": str(r.get("c")), "m": int(r.get("m")),
                        "n": r.get("n"), "t": cid,
                        "tn": CHANGES_TYPES[cid], "dir": CHANGES_DIR.get(cid, 0),
                        "txt": _changes_txt(CHANGES_KIND.get(cid, "change"), info),
                        "px": px})
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda x: x["tm"], reverse=True)
    return json.dumps({"ok": True, "tc": data.get("tc"), "changes": out},
                      ensure_ascii=False)


def _changes_type_safe(t):
    """单类型异动 feed（安全版：本周期拉取失败返回 None，不影响其他类型）。
    上游 type 参数只接受单个值（逗号列表只返回第一类，实测确认），故按类型独立拉取、
    独立缓存（盘中 20s / 盘后 600s）。"""
    try:
        return json.loads(cached_json("mchanges:%d:300" % t, _changes_ttl(),
                                      lambda t=t: up_em_changes([str(t)], 300)))
    except Exception:  # noqa: BLE001
        return None


def _changes_merged(limit=400):
    """全类型异动 feed：28 类并行拉取（KLINE_POOL），按时间倒序合并、截断最近 limit 条。"""
    out = []
    for d in KLINE_POOL.map(_changes_type_safe, sorted(CHANGES_TYPES)):
        out.extend((d or {}).get("changes") or [])
    out.sort(key=lambda x: x["tm"], reverse=True)
    return out[:limit]


def api_market_changes(qs):
    """全市场异动 feed（类型筛选在客户端做；按类型独立缓存，盘中 20s 周期重建）。"""
    return json.dumps({"ok": True, "changes": _changes_merged()}, ensure_ascii=False)


def api_stock_changes(qs):
    """单只股票的当日异动记录（从全类型 feed 过滤，不产生额外上游请求）。
    注意：feed 为全市场最近 400 条，更早的记录会被新推送挤出窗口。"""
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    code, mkt = secid.split(".")[1], int(secid[0])
    rows = [r for r in _changes_merged()
            if r.get("code") == code and r.get("m") == mkt]
    return json.dumps({"ok": True, "secid": secid, "changes": rows}, ensure_ascii=False)


# ----------------------------------------------------------------------------
# 东财妙想 MCP（暗盘资金：东财 APP 专有口径，公开接口无此字段）。
# 客户端为流式 HTTP JSON-RPC；query 方法论移植自用户的 darkpool_analyzer.py：
#   - 每日必须「净流入 / 净流出」双问（NLP 会降级为 暗盘资金>0 / <0 的方向筛选）；
#   - query 必须显式带交易日期（"最新/今天"解析不出）；
#   - 串行调用（MCP 有速率限制），返回值形如 "4.45亿" / "-4743.62万"。
# ----------------------------------------------------------------------------

MX_MCP_URL = "https://mxapi.eastmoney.com/mxds/mcp"
MX_KEY_FILE = _wpath("mx_key.txt")
# 公网安全：代码包内不得含明文 key。本地读 mx_key.txt；云端经 /api/admin/mxkey 注入；
# 也可用环境变量 ETF_MX_KEY 传入。
MX_KEY_FALLBACK = os.environ.get("ETF_MX_KEY", "")
MX_SESSIONS = {}      # key -> mcp session id（per-key 会话池）
MX_KEY_LOCK = threading.Lock()   # 保护 MX_SESSIONS / user_keys 写入
MX_CALL_LOCK = threading.Lock()  # 全局调用串行（MCP 限流保守处理）


def _mx_key():
    try:
        with open(MX_KEY_FILE, "r", encoding="utf-8") as f:
            k = f.read().strip()
            if k:
                return k
    except OSError:
        pass
    return MX_KEY_FALLBACK



# ---- 妙想调用记账 + 供应商额度状态机（2026-11-17） ----
# 本地不再设每日限额（用户要求）：每次调用照常记账（仅展示用），
# 「额度用完」改由供应商响应判定——连续失败/空返回达阈值即判定耗尽，
# 暂停补采/重采省调用，冷却期后放行一次探测，成功自动解除。
MX_BUDGET_PATH = _wpath("mx_budget.json")
MX_BUDGET_LOCK = threading.Lock()
MX_BUDGET_MEM = {"date": "", "spent": {}, "scanForce": ""}
MX_PROV_LOCK = threading.Lock()
MX_PROV = {"fails": 0, "exhausted": False, "since": 0.0, "last_ok": 0.0, "last_err": ""}
MX_PROV_TRIP_N = 3          # 连续失败/空返回 N 次 → 判定额度耗尽
MX_PROV_RETRY = 1800        # 判定后冷却 30 分钟，放行 1 次探测（成功自动解除）


def _mx_provider_note(ok, err=""):
    """记录一次调用的结果：成功清零；连续失败/空返回累计到阈值即判定耗尽。"""
    with MX_PROV_LOCK:
        if ok:
            MX_PROV["fails"] = 0
            MX_PROV["exhausted"] = False
            MX_PROV["last_ok"] = time.time()
            MX_PROV["last_err"] = ""
        else:
            MX_PROV["fails"] += 1
            MX_PROV["last_err"] = str(err)[:120]
            if MX_PROV["fails"] >= MX_PROV_TRIP_N and not MX_PROV["exhausted"]:
                MX_PROV["exhausted"] = True
                MX_PROV["since"] = time.time()


def _mx_provider_blocked():
    """额度疑似耗尽 → True（暂停调用省请求）；冷却期到放行 1 次探测。"""
    with MX_PROV_LOCK:
        if not MX_PROV["exhausted"]:
            return False
        if time.time() - MX_PROV["since"] >= MX_PROV_RETRY:
            MX_PROV["since"] = time.time()   # 放行一次探测；再失败则重新计时
            return False
        return True


def _mx_provider_state():
    with MX_PROV_LOCK:
        return {"fails": MX_PROV["fails"], "exhausted": MX_PROV["exhausted"],
                "last_err": MX_PROV["last_err"]}


def _mx_budget_load():
    d = _json_load(MX_BUDGET_PATH, None)
    if isinstance(d, dict) and d.get("date"):
        MX_BUDGET_MEM.update(d)
    return MX_BUDGET_MEM


def _mx_budget_save():
    _json_save(MX_BUDGET_PATH, MX_BUDGET_MEM)


def _mx_budget_take(key, n=1):
    """纯记账（本地不限额），恒返回 True。按日自动重置；仅用于「今日已调用 N 次」展示。"""
    with MX_BUDGET_LOCK:
        b = _mx_budget_load()
        today = time.strftime("%Y-%m-%d")
        if b["date"] != today:
            b["date"], b["spent"], b["scanForce"] = today, {}, ""
        kh = hashlib.md5(str(key).encode("utf-8")).hexdigest()[:10]
        b["spent"][kh] = b["spent"].get(kh, 0) + n
        _mx_budget_save()
        return True


def _mx_budget_state():
    """(今日总消耗, {kh: n}) 供状态接口展示。"""
    with MX_BUDGET_LOCK:
        b = _mx_budget_load()
        if b["date"] != time.strftime("%Y-%m-%d"):
            return 0, {}
        return sum(b["spent"].values()), dict(b["spent"])


def _mx_post(payload, key, timeout=90):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "em_api_key": key,
        "MCP-Protocol-Version": "2025-03-26",
    }
    sid = MX_SESSIONS.get(key)
    if sid:
        headers["mcp-session-id"] = sid
    req = urllib.request.Request(MX_MCP_URL, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
            sid = r.headers.get("Mcp-Session-Id") or r.headers.get("mcp-session-id")
            ct = r.headers.get("Content-Type", "")
            code = r.status
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore"), ""
    if sid:
        MX_SESSIONS[key] = sid
    if code != 200:
        return code, raw[:300], ct
    if "text/event-stream" in ct:
        data = None
        for line in raw.splitlines():
            if line.startswith("data:"):
                p = line[5:].strip()
                if p:
                    data = p
        raw = data or "{}"
    return code, raw, ct


def _mx_init_key(key):
    with MX_KEY_LOCK:
        _mx_post({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                  "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                             "clientInfo": {"name": "etf-board", "version": "1.0"}}}, key)
        try:
            _mx_post({"jsonrpc": "2.0", "method": "notifications/initialized"}, key)
        except Exception:  # noqa: BLE001
            pass


def _mx_call_tool(name, args, key=None):
    """调用妙想工具（per-key 会话 + 每日预算闸门）。全局锁串行（MCP 限流 + 会话不能并发）；
    第一次失败（401/会话失效/任意错误）一律重初始化该 key 的会话后再试一次。
    本地不限额；供应商「额度用完」由响应判定（失败/空返回连续累计，见 MX_PROV）。"""
    if not key:
        key = _mx_key()
    if not key:
        raise ValueError("未配置妙想 MCP key（管理员注入或用户自填）")
    _mx_budget_take(key)                       # 纯记账（展示「今日已调用 N 次」用）
    if _mx_provider_blocked():
        raise ValueError("妙想额度疑似用完（连续无返回），暂停调用中")
    with MX_CALL_LOCK:
        for attempt in (1, 2):
            code, raw, ct = _mx_post({"jsonrpc": "2.0", "id": attempt,
                                      "method": "tools/call",
                                      "params": {"name": name, "arguments": args}}, key)
            if code == 200:
                try:
                    obj = json.loads(raw)
                except Exception:
                    _mx_provider_note(False, "非JSON响应")
                    raise ValueError("妙想MCP 返回非JSON")
                result = obj.get("result") or {}
                if result.get("isError"):
                    texts = " ".join(c.get("text", "") for c in result.get("content", [])
                                     if isinstance(c, dict) and c.get("type") == "text")
                    if "频繁" in texts:
                        _mx_provider_note(False, texts[:120])
                        raise ValueError(texts[:160])
                    # 其余工具级错误（多为会话失效）：重初始化后重试一次
                    MX_SESSIONS.pop(key, None)
                    _mx_init_key(key)
                    continue
                text = ""
                for c in result.get("content", []):
                    if isinstance(c, dict) and c.get("type") == "text":
                        text += c.get("text", "")
                try:
                    obj2 = json.loads(text)
                except Exception:
                    obj2 = {"data": []}
                # 「返回 0/空」也计入供应商状态：妙想侧额度耗尽时通常整批空返回，
                # 连续多次空 ＝ 疑似额度用完（单次业务性查空不会单独触发提示）。
                data_ok = isinstance(obj2, dict) and obj2.get("data") not in (None, [], {})
                _mx_provider_note(bool(data_ok), "" if data_ok else "空返回")
                return obj2
            # HTTP 层失败（401/400/5xx）：重初始化会话后重试一次
            MX_SESSIONS.pop(key, None)
            _mx_init_key(key)
    _mx_provider_note(False, "HTTP %s" % code)
    raise ValueError("妙想MCP 会话失效")


# ---- 用户自填 key（众包额度）：uid(localStorage UUID) -> {key,name,added}，存数据盘不进包 ----
USER_KEYS_PATH = _wpath("user_keys.json")
USER_KEY_RATE = {}      # uid -> ts（写入限频：60s/次）
IP_MXKEY_RATE = {}      # ip -> [ts...]（10 次/分钟，防 uid 枚举）
USER_KEYS_CAP = 5000    # 总条目上限（防数据盘膨胀）


def _user_keys_load():
    d = _json_load(USER_KEYS_PATH, {})
    return d if isinstance(d, dict) else {}


def _user_keys_save(rec):
    _json_save(USER_KEYS_PATH, rec)


def _user_key(uid):
    """发起请求的用户 key；未填/非法返回 None（调用方进入只读模式）。"""
    if not uid or not re.match(r"^[A-Za-z0-9_-]{8,64}$", str(uid)):
        return None
    rec = _user_keys_load().get(str(uid)) or {}
    k = str(rec.get("key") or "").strip()
    return k or None


def _mx_parse_cn_amount(s):
    """'4.45亿' / '-4743.62万' / '1.046亿元' -> 元；非法返回 None"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace(",", "")
    m = re.match(r"^(-?[\d.]+)\s*(亿元|万元|亿|万|元)?$", s)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2)
    if unit in ("亿", "亿元"):
        val *= 1e8
    elif unit in ("万", "万元"):
        val *= 1e4
    return val


def _mx_parse_dark(payload, code):
    """定位『暗盘资金(元)-YYYY.MM.DD』列 + row[1]==code 的行，返回 (raw, 元)"""
    for blk in (payload or {}).get("data") or []:
        if not isinstance(blk, dict):
            continue
        cols = blk.get("columns") or []
        di = next((i for i, c in enumerate(cols) if "暗盘资金" in str(c)), None)
        if di is None:
            continue
        for row in blk.get("items") or []:
            if len(row) > di and str(row[1]) == code:
                return str(row[di]), _mx_parse_cn_amount(row[di])
    return None, None


def api_stock_mxdark(qs):
    code = qs.get("code", [""])[0].strip()
    name = qs.get("name", [""])[0].strip() or code
    date = qs.get("date", [""])[0].strip()
    u = qs.get("u", [""])[0].strip()[:64]
    if not re.match(r"^[0-9]{6}$", code):
        raise ValueError("bad code")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise ValueError("need explicit trade date YYYY-MM-DD")
    key = _user_key(u)
    if not key:
        key = _mx_key() or None     # 2026-12-01「先不用让使用者键入 key」模式：无自带 key → 回退站点 key（云端也用站点 key，访客免填）；
                                     # 额度由 MX_DAILY_BUDGET(25/日) 闸限防蹭。要恢复「云端访客自填」把条件改回 `if not key and not IS_CLOUD:`

    if not key:
        # 只读模式：只回共享库已有值（零额度），不缓存以免污染后续有 key 请求
        rec = (_mx_store_load().get(code) or {}).get(date)
        v = _mx_med_value(rec)
        return json.dumps({"ok": True, "code": code, "date": date,
                           "dark_yi": round(v / 1e8, 3) if v is not None else None,
                           "raw": None, "nokey": v is None}, ensure_ascii=False)

    def build():
        out = {"ok": True, "code": code, "date": date, "dark_yi": None, "raw": None}
        vals = []
        for q in ("%s(%s)%s的暗盘资金净流入是多少" % (name, code, date),
                  "%s(%s)%s的暗盘资金净流出是多少" % (name, code, date)):
            try:
                raw, val = _mx_parse_dark(_mx_call_tool("mx_stocks_screener",
                                                        {"query": q}, key=key), code)
            except ValueError as e:
                if "频繁" in str(e) or "预算上限" in str(e):
                    raise
                raw, val = None, None
            if val is not None:
                vals.append(val)
                out["raw"] = raw
            time.sleep(1.2)          # 妙想限流：串行 + 小间隔
        if vals:
            out["dark_yi"] = round(vals[0] / 1e8, 3)
            with MX_STORE_LOCK:      # 命中即入共享库：900s 缓存过期后同票免重复烧额度
                _mx_store_append(code, date, out["raw"])
        return json.dumps(out, ensure_ascii=False)

    return cached_json("mxdark:%s:%s" % (code, date), 900, build)


# ---- 妙想暗盘历史：本地持久化存储（每股票每日期只消耗一次妙想额度） ----
MX_STORE_FILE = _wpath("mx_dark_store.json")
MX_STORE_LOCK = threading.Lock()


def _mx_store_load():
    try:
        with open(MX_STORE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def _mx_store_set(code, date, raw):
    """原子读-改-写单条暗盘记录（后台线程与请求线程并发安全）"""
    with MX_STORE_LOCK:
        store = _mx_store_load()
        rec = store.get(code) or {}
        rec[date] = raw
        store[code] = rec
        _mx_store_save(store)


def _mx_store_append(code, date, raw):
    """盘中重采样本叠加入库（最多留 12 个，旧样本自动淘汰）；展示值取中位数，
    压制妙想 NLP 单次采样偶发的离群值（如盘中瞬时 +7亿 / -0.2亿 互相打脸）。
    旧格式（字符串）读到时自动升级为单样本列表。"""
    if not raw:
        return                       # 采空不覆盖已有值
    with MX_STORE_LOCK:
        store = _mx_store_load()
        rec = store.get(code) or {}
        cur = rec.get(date)
        if isinstance(cur, list):
            samples = cur
        else:
            samples = [cur] if cur else []
        rec[date] = (samples + [raw])[-12:]
        store[code] = rec
        _mx_store_save(store)


def _mx_med_value(rec_val):
    """暗盘当日展示值 = 样本中位数（元）；兼容旧字符串格式；无有效样本返回 None"""
    samples = rec_val if isinstance(rec_val, list) else ([rec_val] if rec_val else [])
    vals = []
    for s in samples:
        if not s:
            continue
        try:
            v = _mx_parse_cn_amount(s)
        except Exception:  # noqa: BLE001
            v = None
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    n = len(vals)
    return vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2


def _mx_store_save(store):
    tmp = MX_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False)
    os.replace(tmp, MX_STORE_FILE)


def _mx_query_one_day(name, code, date, key=None):
    """双问法取单日暗盘（一次问中即停，省调用）：流入日 1 问、流出日 2 问。
       结果原子落库（_mx_store_set）；限流(频繁)原样抛出。返回原始串或 ""。
       瞬时失败（HTTP/会话/预算）不写「无数据」标记——空标记只对业务性查空生效。"""
    got, fail = None, None
    for q in ("%s(%s)%s的暗盘资金净流入是多少" % (name, code, date),
              "%s(%s)%s的暗盘资金净流出是多少" % (name, code, date)):
        try:
            raw, val = _mx_parse_dark(_mx_call_tool("mx_stocks_screener",
                                                    {"query": q}, key=key), code)
        except ValueError as e:
            if "频繁" in str(e):
                raise
            fail = str(e)[:60]
            break
        if val is not None:
            got = raw
            break
        time.sleep(1.2)
    if fail:
        return ""                       # 瞬时失败：不落「无数据」标记，下次仍可重试
    if got is not None:
        _mx_store_append(code, date, got)          # 采样值叠加，展示取中位数
    else:
        with MX_STORE_LOCK:                        # 采空：只在无记录时留「查过无数据」标记，不覆盖已有样本
            _st = _mx_store_load()
            _rc = _st.get(code) or {}
            if date not in _rc:
                _rc[date] = ""
                _st[code] = _rc
                _mx_store_save(_st)
    return got if got is not None else ""


def _mx_backfill_bg(code, name, dates, key=None):
    """后台补采更早的缺失日，逐日原子落库；限流/异常即停。
    额度治理：每次触发最多补 2 个最近缺失日（更早的等下次触发自然滚动补齐）。"""
    dates = sorted(dates)[-2:]

    def run():
        for d in dates:
            try:
                with MX_STORE_LOCK:
                    if d in _mx_store_load().get(code, {}):
                        continue          # 已被别处采到，跳过
                _mx_query_one_day(name, code, d, key=key)
            except ValueError:
                break
            except Exception:
                break
    threading.Thread(target=run, daemon=True).start()


MX_RESAMPLE_GAP = 1800        # 盘中重采同 code 间隔（秒）：30 分钟
MX_RESAMPLE_T = {}           # code -> 上次重采 ts


# ---- 妙想暗盘·持久补采队列（2026-11-16）：预算耗尽导致的缺失日跨日自动补齐 ----
# 此前缺失日只靠「本次请求触发的后台线程」补（预算一耗尽就静默失败、重启即丢），
# 用户视角＝「点了查询总有数据缺失」。现在把缺失日落盘排队，排空线程在预算可用时
# （每日重置后/空闲时段）逐日自动补齐，用户无需重新查询。
MX_PENDING_PATH = _wpath("mx_pending.json")
MX_PENDING_LOCK = threading.Lock()
MX_DRAIN_INTERVAL = 120      # 排空线程轮询间隔（秒）：2026-12-04 调大回填预算 600→120（尽快补 12 月）
MX_DRAIN_BATCH = 40          # 每轮最多补采天数：2026-12-04 6→40（双问法 ≈ 80 次妙想调用/轮，额度上调后同步放宽）


def _mx_pending_load():
    with MX_PENDING_LOCK:
        return _json_load(MX_PENDING_PATH, {})


def _mx_pending_add(code, name, dates):
    """缺失日入队（幂等、剔除已落库日）；单股最多保留最近 40 天，防队列膨胀。"""
    ds = [d for d in dates if re.match(r"^\d{4}-\d{2}-\d{2}$", d)]
    if not ds:
        return
    with MX_PENDING_LOCK:
        rec = _mx_store_load().get(code) or {}
        obj = _json_load(MX_PENDING_PATH, {})
        ent = obj.get(code) or {"name": name, "dates": []}
        kept = set(ent.get("dates") or [])
        for d in ds:
            if d not in rec:
                kept.add(d)
        if not kept:
            obj.pop(code, None)
        else:
            ent["name"] = name or ent.get("name") or code
            ent["dates"] = sorted(kept)[-40:]
            obj[code] = ent
        _json_save(MX_PENDING_PATH, obj)


def _mx_pending_remove(code, date):
    with MX_PENDING_LOCK:
        obj = _json_load(MX_PENDING_PATH, {})
        ent = obj.get(code)
        if ent and date in (ent.get("dates") or []):
            ent["dates"] = [x for x in ent["dates"] if x != date]
            if ent["dates"]:
                obj[code] = ent
            else:
                obj.pop(code, None)
            _json_save(MX_PENDING_PATH, obj)


def _mx_pending_drain_once():
    """排空一轮：预算可用时按「旧日优先」补采 ≤MX_DRAIN_BATCH 天。
    已落库（有数据或业务性查空标记）才出队；瞬时失败保留待下轮。"""
    key = _mx_key() or None
    if not key:
        return 0, 0
    pend = _mx_pending_load()
    todo = []
    for code, ent in pend.items():
        name = ent.get("name") or code
        for d in ent.get("dates") or []:
            todo.append((code, name, d))
    if not todo:
        return 0, 0
    if _mx_provider_blocked():
        return 0, len(todo)                # 额度疑似耗尽：暂停补采，冷却后探测
    todo.sort(key=lambda x: x[2])          # 旧日优先
    done = 0
    for code, name, d in todo[:MX_DRAIN_BATCH]:
        try:
            _mx_query_one_day(name, code, d, key=key)
        except ValueError:
            break                          # 预算/限流：本轮结束
        except Exception:  # noqa: BLE001
            continue                       # 瞬时失败：留在队列
        with MX_PENDING_LOCK:
            in_store = d in (_mx_store_load().get(code) or {})
        if in_store:
            _mx_pending_remove(code, d)
            done += 1
    pend = _mx_pending_load()
    remain = sum(len(e.get("dates") or []) for e in pend.values())
    return done, remain


def _mx_pending_drain_loop():
    time.sleep(45)                         # 启动后稍等，先让主流程就绪
    while True:
        try:
            done, remain = _mx_pending_drain_once()
            if done or remain:
                sys.stderr.write("[mx-pending] 补采 %d 天，队列剩余 %d 天\n" % (done, remain))
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[mx-pending] %s\n" % e)
        time.sleep(MX_DRAIN_INTERVAL)


def _mx_resample_allowed(code):
    now = time.time()
    if now - MX_RESAMPLE_T.get(code, 0) < MX_RESAMPLE_GAP:
        return False
    MX_RESAMPLE_T[code] = now
    return True


def api_stock_mxdarkhist(qs):
    """近 N 个交易日的暗盘资金序列。本地存储优先；缺失日补采。
    提速设计：
      - cacheonly=1：只读本地缓存、秒回、不碰妙想（前端先渲染已采日）；
      - 普通请求：同步只补「最近」几缺失日（SYNC_MAX），更早缺失日丢后台线程补，
        使首屏暗盘快速可见、整体不长时间阻塞；双问法一次问中即停。"""
    code = qs.get("code", [""])[0].strip()
    name = qs.get("name", [""])[0].strip() or code
    dates = [d.strip() for d in qs.get("dates", [""])[0].split(",") if d.strip()]
    dates = [d for d in dates if re.match(r"^\d{4}-\d{2}-\d{2}$", d)][:20]
    if not re.match(r"^[0-9]{6}$", code) or not dates:
        raise ValueError("bad code/dates")
    cacheonly = (qs.get("cacheonly", [""])[0] or "").strip() in ("1", "true", "yes")
    u = qs.get("u", [""])[0].strip()[:64]
    key = _user_key(u)
    if not key:
        key = _mx_key() or None     # 2026-12-01「先不用让使用者键入 key」模式：无自带 key → 回退站点 key（云端也用站点 key，访客免填）；
                                     # 额度由 MX_DAILY_BUDGET(25/日) 闸限防蹭。要恢复「云端访客自填」把条件改回 `if not key and not IS_CLOUD:`

    def by_date_from(rec):
        out = {}
        for d in dates:
            if d in rec:
                v = _mx_med_value(rec[d])
                out[d] = round(v / 1e8, 3) if v is not None else None
        return out

    if cacheonly:
        rec = _mx_store_load().get(code) or {}
        return json.dumps({"ok": True, "code": code, "byDate": by_date_from(rec),
                           "cacheonly": True}, ensure_ascii=False)

    if not key:
        # 只读模式：共享库命中即返回，缺失日标 nokey 交前端提示（零额度、不缓存）
        rec = _mx_store_load().get(code) or {}
        return json.dumps({"ok": True, "code": code, "byDate": by_date_from(rec),
                           "nokey": True,
                           "missing": [d for d in dates if d not in rec]},
                          ensure_ascii=False)

    SYNC_MAX = 6            # 首屏同步只补最近几缺失日，更早的丢后台

    def build():
        rec = _mx_store_load().get(code) or {}
        missing = [d for d in dates if d not in rec]
        sync = missing[-SYNC_MAX:]                       # dates 尾=最新
        bg = [d for d in missing if d not in set(sync)]
        for d in sync:
            _mx_query_one_day(name, code, d, key=key)    # 限流则 raise（429 由上层缓存/重试兜底）
        _mx_backfill_bg(code, name, bg, key=key)         # 更早缺失日后台补采（每次≤2 日）
        # 当日暗盘是「盘中累计」指标：首次入库值只是当时快照。
        # 交易时段内（9:25–15:10）每次缓存到期都强制重采最新日并覆盖入库；
        # 锚定历史日（最新日 < 今天）或收盘后数值已定 → 保持入库值不重采
        today = time.strftime("%Y-%m-%d")
        hm = time.strftime("%H%M")
        # 节流：盘中重采/补采对同 code 每 30 分钟最多 1 次。
        # 此前每次 60s 缓存到期都强制重采（盘中累计覆盖），前端 20s 轮询 → 单股 1 分钟 1 次，
        # 上午即可把 25/日预算烧穿；节流后单股全天 ≈ 4~6 次（重采）+ 当日缺失补采，预算可支撑多股。
        if dates[-1] == today and "0925" <= hm <= "1510" and _mx_resample_allowed(code):
            _mx_query_one_day(name, code, dates[-1], key=key)
        rec = _mx_store_load().get(code) or {}          # 重新读（含 sync 已落库部分）
        still_missing = [d for d in dates if d not in rec]
        if still_missing:
            # 缺失日入持久补采队列：额度耗尽/后台线程被杀也不会丢，供应商恢复后自动补齐
            _mx_pending_add(code, name, still_missing)
        spent, _ = _mx_budget_state()
        prov = _mx_provider_state()
        return json.dumps({"ok": True, "code": code, "byDate": by_date_from(rec),
                           "pending_bg": len(bg),
                           "missing": still_missing,
                           "budget": {"spent": spent},
                           "provider": prov,
                           "budgetExhausted": bool(prov["exhausted"])},
                          ensure_ascii=False)

    return cached_json("mxh:%s:%s" % (code, ",".join(dates)), 60, build)


# ---- 自选股 · 连板全景：东财涨停池（push2ex）+ 批量行情（ulist） ----------------

EM_UT_ZT = "7eea3edcaed734bea9cbfc24409ed989"   # 涨停池网页端公开 token
ZT_HOST = "https://push2ex.eastmoney.com"


def _zt_fetch(kind, date8):
    """kind: ZT(涨停)/DT(跌停)/ZB(炸板)。返回原始 pool 列表。"""
    q = urllib.parse.urlencode({
        "ut": EM_UT_ZT, "dpt": "wz.ztzt", "Pageindex": "0",
        "pagesize": "10000", "sort": "fbt:asc", "date": date8,
    })
    body = fetch_upstream(ZT_HOST + "/getTopic%sPool?%s" % (kind, q),
                          "https://quote.eastmoney.com/ztb/", tries=2, timeout=8)
    d = json.loads(body.decode("utf-8", "replace"))
    return (d.get("data") or {}).get("pool") or []


def _zt_type(fbt, lbt, zbc):
    """封板形态推导（首封 fbt / 末封 lbt / 炸板次数 zbc）：
    一字板（竞价封且未炸）/ T字板（竞价封但炸过）/ 尾盘板（14:00 后才首封）/
    烂板（炸板≥3次反复开板）/ 厂字板（早盘封死大半天、尾盘才炸开回封，走势像「厂」字，
    炸板不过多）/ 回封板（炸过但回封成功）/ 早盘板（30分钟内首封未炸）/ 换手板"""
    try:
        f = int(fbt or 0)
    except Exception:  # noqa: BLE001
        f = 0
    try:
        l = int(lbt or 0)
    except Exception:  # noqa: BLE001
        l = 0
    z = zbc or 0
    if f and f < 93000:                       # 09:30 前封＝集合竞价即封
        return "一字板" if z == 0 else "T字板"
    if f >= 140000:
        return "尾盘板"
    if z >= 3:
        return "烂板"
    if z >= 1 and f and f <= 110000 and l >= 140000:
        return "厂字板"                        # 早盘封死大半天 + 尾盘炸开回封，炸板不过多
    if z >= 1:
        return "回封板"
    if f and f < 100000:
        return "早盘板"
    return "换手板"


def _zt_norm(pool):
    rows = []
    for x in pool or []:
        try:
            zttj = x.get("zttj") or {}
            rows.append({
                "c": x.get("c"), "n": x.get("n"),
                "p": round((x.get("p") or 0) / 1000.0, 2),      # ×1000 → 元
                "pct": x.get("zdp"),
                "lbc": x.get("lbc") or 1,                        # 连板数
                "days": zttj.get("days"), "ct": zttj.get("ct"),  # 几天几板
                "fund": x.get("fund"),                           # 封单资金（元）
                "fbt": x.get("fbt"),                             # 首次封板 HHMMSS
                "lbt": x.get("lbt"),                             # 最后封板 HHMMSS
                "zbc": x.get("zbc") or 0,                        # 炸板次数
                "hs": x.get("hs"),                               # 换手率(%)
                "ztType": _zt_type(x.get("fbt"), x.get("lbt"), x.get("zbc")),  # 封板形态（推导）
                "hy": x.get("hybk"),                             # 行业板块
            })
        except Exception:  # noqa: BLE001
            continue
    return rows


# ---- 近90天涨停次数：逐日涨停池扫描 + 本地缓存（历史日池子不变，永久命中） ----
ZT_HIST_PATH = _wpath("zt_hist_cache.json")
ZT_HIST_LOCK = threading.Lock()
ZT_HIST_SYNC_MAX = 8          # 单次请求同步补的天数上限，其余丢后台，避免首屏久等


def _zt_hist_load():
    try:
        with open(ZT_HIST_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {"days": {}}


def _zt_hist_save(cache):
    tmp = ZT_HIST_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, ZT_HIST_PATH)


def _zt_hist_put(day, codes):
    """原子合并写入单日涨停代码表（[] 也落库：标记该日无涨停/节假日，不重复拉）"""
    with ZT_HIST_LOCK:
        cache = _zt_hist_load()
        cache.setdefault("days", {})[day] = codes
        _zt_hist_save(cache)


def _zt_hist_bg(days):
    def run():
        for d in days:
            try:
                with ZT_HIST_LOCK:
                    if d in _zt_hist_load().get("days", {}):
                        continue
                codes = [str(x.get("c")) for x in _zt_fetch("ZT", d)]
                _zt_hist_put(d, codes)
            except Exception:  # noqa: BLE001
                break
    threading.Thread(target=run, daemon=True).start()


def _zt_hist_counts(date8):
    """近90自然日（工作日口径）各代码涨停次数。返回 (cnt_map, done, total_days)。
    首次会同步补最近几缺失日，更早缺失日丢后台；done=False 表示统计仍在后台补。"""
    cache = _zt_hist_load().get("days", {})
    ts = time.mktime(time.strptime(date8, "%Y%m%d"))
    days = []
    for i in range(90):
        w = time.localtime(ts - i * 86400)
        if w.tm_wday <= 4:
            days.append(time.strftime("%Y%m%d", w))
    missing = [d for d in days if d not in cache]
    fetched = set()
    for d in missing[:ZT_HIST_SYNC_MAX]:
        try:
            codes = [str(x.get("c")) for x in _zt_fetch("ZT", d)]
            _zt_hist_put(d, codes)
            fetched.add(d)
        except Exception:  # noqa: BLE001
            break
    rest = [d for d in missing if d not in fetched]
    if rest:
        _zt_hist_bg(rest)
    cache = _zt_hist_load().get("days", {})
    cnt = {}
    for d in days:
        for c in cache.get(d) or ():
            cnt[c] = cnt.get(c, 0) + 1
    return cnt, (len(missing) == 0), len(days)


def _zt_dark_bg(code_names, date_dash, key=None):
    """后台为涨停池缺失暗盘的股票补采当日妙想暗盘（逐条原子落库；限流即停）。"""
    def run():
        for code, name in code_names:
            try:
                with MX_STORE_LOCK:
                    if _mx_store_load().get(code, {}).get(date_dash) is not None:
                        continue
                _mx_query_one_day(name, code, date_dash, key=key)
            except ValueError:
                break
            except Exception:
                break
    threading.Thread(target=run, daemon=True).start()


# ---- 所属地区：datacenter RPT_F10_BASIC_ORGINFO 批量 IN 查询 + 本地缓存（地区几乎不变，30 天有效） ----
ZT_REGION_PATH = _wpath("zt_region_cache.json")
ZT_REGION_LOCK = threading.Lock()
ZT_REGION_TTL = 30 * 86400


def _zt_region_load():
    try:
        with open(ZT_REGION_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _zt_region_save(cache):
    tmp = ZT_REGION_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, ZT_REGION_PATH)


def _zt_region_map(codes):
    """地区映射：本地缓存优先；缺失/过期则一次性批量拉取 PROVINCE 并原子落库。"""
    with ZT_REGION_LOCK:
        cache = _zt_region_load()
    now = time.time()
    missing = [c for c in codes if now - (cache.get(c) or {}).get("t", 0) > ZT_REGION_TTL]
    if missing:
        try:
            flt = ",".join('"%s"' % c for c in missing[:500])
            q = urllib.parse.urlencode({
                "reportName": "RPT_F10_BASIC_ORGINFO", "columns": "SECURITY_CODE,PROVINCE",
                "filter": "(SECURITY_CODE in (%s))" % flt,
                "pageNumber": "1", "pageSize": "500", "source": "HSF10", "client": "PC"})
            body = fetch_upstream(
                "https://datacenter.eastmoney.com/securities/api/data/v1/get?" + q,
                "https://data.eastmoney.com/", tries=2, timeout=10)
            d = json.loads(body.decode("utf-8", "replace"))
            fresh = {str(x.get("SECURITY_CODE")): x.get("PROVINCE")
                     for x in (((d.get("result") or {}).get("data")) or []) if x.get("PROVINCE")}
            if fresh:
                for c, p in fresh.items():
                    cache[c] = {"p": p, "t": now}
                with ZT_REGION_LOCK:
                    _zt_region_save(cache)
        except Exception:  # noqa: BLE001
            pass
    return {c: (cache.get(c) or {}).get("p") for c in codes}


# ---- 题材概念：emweb F10 核心概念（IS_PRECISE=1）逐票 + 本地缓存（7 天有效，缺失后台补采） ----
ZT_CONC_PATH = _wpath("zt_conc_cache.json")
ZT_CONC_LOCK = threading.Lock()
ZT_CONC_TTL = 7 * 86400


def _zt_conc_load():
    try:
        with open(ZT_CONC_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _zt_conc_save(cache):
    tmp = ZT_CONC_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, ZT_CONC_PATH)


def _zt_conc_map(codes):
    """概念映射：缓存内返回 {code: [names]}（code 不在缓存 → 键缺失，交给后台补）。"""
    with ZT_CONC_LOCK:
        cache = _zt_conc_load()
    now = time.time()
    out = {}
    for c in codes:
        rec = cache.get(c)
        if rec and now - rec.get("t", 0) <= ZT_CONC_TTL:
            out[c] = rec.get("v") or []
    return out


def _zt_conc_bg(codes):
    """后台逐票补采核心概念（单线程串行防限流，逐条原子落库；[] 也缓存避免重拉）"""
    def run():
        now = time.time()
        for c in codes:
            try:
                with ZT_CONC_LOCK:
                    cache = _zt_conc_load()
                    rec = cache.get(c) or {}
                    if now - rec.get("t", 0) <= ZT_CONC_TTL:
                        continue
                    mkt = "SH" if str(c).startswith(("6", "9")) else "SZ"
                    body = fetch_upstream(
                        "https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax?code=%s%s" % (mkt, c),
                        "https://emweb.securities.eastmoney.com/", tries=2, timeout=8)
                    d = json.loads(body.decode("utf-8", "replace"))
                    names = [x.get("BOARD_NAME") for x in (d.get("ssbk") or [])
                             if str(x.get("IS_PRECISE")) == "1" and x.get("BOARD_NAME")]
                    cache[c] = {"v": names[:8], "t": now}
                    _zt_conc_save(cache)
                    time.sleep(0.3)
            except Exception:  # noqa: BLE001
                break
    threading.Thread(target=run, daemon=True).start()


_ZT_MAIN_CACHE = {"key": None, "t": 0.0, "map": {}}
_ZT_MAIN_LOCK = threading.Lock()


def _sina_get(url, timeout=8):
    """新浪直连（绕开 fetch_upstream）：zjlrqs 兜底专用。不走熔断器——
    否则新浪限流触发熔断会把 _sina_kline/_sina_quotes 等共用主机的调用连带熔断。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    req.headers["Referer"] = "https://finance.sina.com.cn/"
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _sina_main_map(codes, date_dash):
    """东财 ulist f62 被限流时的主力净额兜底：新浪 zjlrqs 逐只取「最近一条日资金流」，
    仅当其 opendate == date_dash 时采纳（防错日数据）。返回 {code: 亿元}。
    结果按 (date, codes) 进程缓存：非空 10 分钟、空 60s（熔断/限流解除后快速自愈）。
    并发 3——新浪对突发连发限流，8 并发实测拿不到数据。"""
    key = (date_dash, tuple(sorted(set(codes))))
    with _ZT_MAIN_LOCK:
        if _ZT_MAIN_CACHE["key"] == key and time.time() - _ZT_MAIN_CACHE["t"] < _ZT_MAIN_CACHE["ttl"]:
            return _ZT_MAIN_CACHE["map"]

    def one(c):
        daima = ("sh" if c[0] in "69" else
                 "bj" if c[0] in "48" or c.startswith("92") else "sz") + c
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "MoneyFlow.ssl_qsfx_zjlrqs?page=1&num=1&sort=opendate&asc=0&daima=" + daima)
        try:
            arr = json.loads(_sina_get(url))
            if isinstance(arr, list) and arr:
                x = arr[0]
                if str(x.get("opendate") or "") == date_dash:
                    v = x.get("netamount")
                    if isinstance(v, (int, float)):
                        return c, round(v / 1e8, 2)
        except Exception:  # noqa: BLE001
            pass
        return None

    out = {}
    with ThreadPoolExecutor(max_workers=3) as ex:
        for r in ex.map(one, sorted(set(codes))):
            if r:
                out[r[0]] = r[1]
    with _ZT_MAIN_LOCK:
        _ZT_MAIN_CACHE.update({"key": key, "t": time.time(),
                               "ttl": 600.0 if out else 60.0, "map": out})
    return out


def _zt_fetch_offline(kind, d8):
    """涨停池抓取·离线缓存优先：云端出口连不上 push2ex 时，读本机中继推来的 ztrelay/{d8}.json；
    无缓存才回退在线抓取；在线失败返回 []（不抛异常，避免 ztpool build 中断）。"""
    zrc = _json_load(os.path.join(WRITABLE_DIR, "ztrelay", d8 + ".json"), None)
    if isinstance(zrc, dict) and kind in zrc:
        return zrc.get(kind) or []
    try:
        return _zt_fetch(kind, d8) or []
    except Exception:  # noqa: BLE001
        return []


def api_stock_ztpool(qs):
    """涨停信息池：当日 ZT/DT/ZB 三池 + 连板梯队（今昨对比）+ 掉队票（昨日涨停今日未封）
    + 行级富化（主力净额/暗盘/近90天涨停次数/地区/题材/龙头人气标签）。
    非交易日自动回退最近交易日（fallback=true）。
    【2026-11-14 重建】原函数在删除 part9 时被误删，按前端契约与保留 helper 重写。"""
    ukey = _user_key((qs.get("u", [""])[0] or "").strip()[:64])
    if not ukey and not IS_CLOUD:
        ukey = _mx_key() or None
    wset = set(x.strip() for x in (qs.get("w", [""])[0] or "").split(",") if x.strip())

    def build():
        import datetime as _dt
        # ---- 1. 交易日回退：从今天往回找最近一个有涨停池的日子 ----
        zt, dt_pool, zb_pool = [], [], []
        date8, fb_i = "", None
        base = _dt.date.today()
        for i in range(0, 12):
            w = base - _dt.timedelta(days=i)
            if w.weekday() >= 5:
                continue                          # 周末跳过：东财对非交易日 date 返回最近交易日池，会使 date 标注错误
            d8 = time.strftime("%Y%m%d", w.timetuple())
            # 离线缓存优先（本机中继推来的涨停池）：云端出口连不上 push2ex 时读 ztrelay/{d8}.json，
            # 无缓存才在线抓取，在线失败返回 []（不抛异常，build 不中断）
            pool = _zt_fetch_offline("ZT", d8)
            if pool:
                zt = _zt_norm(pool)
                date8, fb_i = d8, i
                dt_pool = _zt_fetch_offline("DT", d8)
                zb_pool = _zt_fetch_offline("ZB", d8)
                break
        if not date8:
            return json.dumps({"ok": True, "date": "", "fallback": False,
                               "zt": [], "failed": [], "ladder": []}, ensure_ascii=False)
        today_codes = set(str(r["c"]) for r in zt)
        zb_codes = set(str(x.get("c")) for x in zb_pool or [])
        date_dash = "%s-%s-%s" % (date8[:4], date8[4:6], date8[6:])
        out = {"ok": True, "date": date8, "fallback": bool(fb_i)}

        # ---- 2. 主池去重 + 涨停类型 ----
        rows, seen = [], set()
        for r in zt:
            c = str(r["c"])
            if c in seen:
                continue
            seen.add(c)
            rows.append(r)
        dt_n = len(dt_pool or [])

        # ---- 3. 行级富化：主力净额（批量 ulist，失败降级） ----
        main_map = {}
        try:
            codes = [str(r["c"]) for r in rows]
            pre = lambda c: ("sh" if c[0] in "69" else
                             "bj" if c[0] in "48" or c.startswith("92") else "sz") + c
            hq = json.loads(up_em_hq(",".join(codes_to_secids([pre(c) for c in codes])),
                                     "f12,f62"))
            diff = (hq.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for x in diff:
                f62 = x.get("f62")
                if isinstance(f62, (int, float)):
                    main_map[str(x.get("f12"))] = round(f62 / 1e8, 2)
        except Exception:  # noqa: BLE001
            # 东财 ulist 被限流 → 新浪 zjlrqs 逐只兜底（主力净流入 netamount，仅当日采纳）
            main_map = _sina_main_map([str(r["c"]) for r in rows], date_dash)

        # ---- 4. 暗盘净流入：妙想本地缓存优先（零额度）；自选 ∩ 缺失 ≤10 只丢后台补采 ----
        store = _mx_store_load()
        dark_missing = []
        for r in rows:
            r["main"] = main_map.get(str(r["c"]))
            rec = (store.get(str(r["c"])) or {}).get(date_dash)
            if rec:                                  # "" = 已确认该日无数据
                v = _mx_med_value(rec)
                r["dark"] = round(v / 1e8, 3) if v is not None else None
            else:
                r["dark"] = None
                dark_missing.append((str(r["c"]), r.get("n") or str(r["c"])))
        if dark_missing:
            todo = ([x for x in dark_missing if x[0] in wset] if wset else [])[:10]
            if todo and ukey:
                _zt_dark_bg(todo, date_dash, key=ukey)

        # ---- 5. 近90天涨停次数（后台渐进补齐，60s 轮询自然刷新） ----
        cnt_map, hist_done, hist_total = _zt_hist_counts(date8)
        for r in rows:
            r["cnt90"] = cnt_map.get(str(r["c"]))
        out["histDone"] = hist_done
        out["histTotal"] = hist_total

        # ---- 6. 所属地区（批量+缓存）与 题材概念（缓存+后台补采） ----
        codes = [str(r["c"]) for r in rows]
        region_map = _zt_region_map(codes) if codes else {}
        conc_map = _zt_conc_map(codes) if codes else {}
        conc_pending = []
        for r in rows:
            r["region"] = region_map.get(str(r["c"]))
            cc = conc_map.get(str(r["c"]))
            if cc is None:
                cc = []
                conc_pending.append(str(r["c"]))
            r["conc"] = cc
        if conc_pending:
            out["concPending"] = True
            _zt_conc_bg(conc_pending[:40])

        # ---- 7. 板块龙头/人气标签（_LEAD_TAGS 按交易日缓存；未就绪 → 后台补齐） ----
        with _LEAD_LOCK:
            lead_ok = _LEAD_TAGS.get("date") == date8
            lead_map = dict(_LEAD_TAGS["map"]) if lead_ok else {}
        for r in rows:
            m2 = lead_map.get(str(r["c"])) or {}
            if m2.get("lead"):
                r["lead"] = m2["lead"]
            if m2.get("pop"):
                r["pop"] = m2["pop"]
        out["leadPending"] = not lead_ok
        if not lead_ok and rows:
            try:
                hy_names = sorted(set(str(r.get("hy") or "") for r in rows) - {""})
                b2c = _board_code_map_cached()
                boards = [(h, b2c[h]) for h in hy_names if h in b2c]
                _lead_tags_bg(date8, boards, codes)
            except Exception:  # noqa: BLE001
                pass

        # ---- 8. 昨日池 → prevIn / 连板梯队（今昨对比）/ 掉队票 ----
        out["prevDate"], out["ladder"] = None, []
        cand, conc_map2 = [], conc_map
        if date8:
            d0 = _dt.datetime.strptime(date8, "%Y%m%d").date()
            for w in range(1, 15):
                prev_w = d0 - _dt.timedelta(days=w)
                if prev_w.weekday() >= 5:
                    continue                      # 周末跳过（与交易日回退同理）
                pd8 = time.strftime("%Y%m%d", prev_w.timetuple())
                cand = _zt_norm(_zt_fetch_offline("ZT", pd8))
                if cand:
                    seen_c, uniq_c = set(), []
                    for x in cand:
                        c = str(x["c"])
                        if c not in seen_c:
                            seen_c.add(c)
                            uniq_c.append(x)
                    cand = uniq_c
                    out["prevDate"] = pd8
                    break
        if cand:
            extra = [str(x["c"]) for x in cand if str(x["c"]) not in conc_map2]
            if extra:
                got2 = _zt_conc_map(extra)
                conc_map2 = dict(conc_map2)
                conc_map2.update(got2)
                missing2 = [c for c in extra if c not in got2]
                if missing2:
                    out["concPending"] = True
                    _zt_conc_bg(missing2[:40])
            p_codes = set(str(x["c"]) for x in cand)
            for r in rows:
                r["prevIn"] = str(r["c"]) in p_codes      # 今日池子中昨日上榜＝晋级成功
            # 掉队票（昨日涨停 · 今日未封）
            failed = [x for x in cand if str(x["c"]) not in today_codes]
            failed.sort(key=lambda x: (-(x.get("lbc") or 1), -((x.get("fund") or 0))))
            fc_map = _zt_conc_map([str(x["c"]) for x in failed[:120]])
            now_map = {}
            try:
                f_codes = [str(x["c"]) for x in failed[:120]]
                pre = lambda c: ("sh" if c[0] in "69" else
                                 "bj" if c[0] in "48" or c.startswith("92") else "sz") + c
                hq = json.loads(up_em_hq(",".join(codes_to_secids([pre(c) for c in f_codes])),
                                         "f12,f2,f3"))
                diff = (hq.get("data") or {}).get("diff") or []
                if isinstance(diff, dict):
                    diff = list(diff.values())
                for x in diff:
                    now_map[str(x.get("f12") or "")] = x
            except Exception:  # noqa: BLE001
                now_map = {}
            out["failed"] = [{
                "c": x["c"], "n": x["n"], "lbc": x.get("lbc") or 1,
                "ct": x.get("ct"), "fund": x.get("fund"),
                "pct": x.get("pct"), "hy": x.get("hy"),
                "conc": fc_map.get(str(x["c"])) or [],
                "tag": "炸板" if str(x["c"]) in zb_codes else "未上榜",
                "pctNow": (now_map.get(str(x["c"])) or {}).get("f3"),
                "pNow": (now_map.get(str(x["c"])) or {}).get("f2"),
            } for x in failed[:120]]
            if out["failed"]:
                _zt_conc_bg([str(x["c"]) for x in out["failed"]])   # 掉队票题材缓存
            # 连板梯队：昨日池按昨日连板数分组 → 今日 N+1 板梯队
            groups = {}
            for x in cand:
                lv = x.get("lbc") or 1
                groups.setdefault(lv, []).append(x)
            for lv in sorted(groups, reverse=True):
                mem = groups[lv]
                members = []
                for x in mem:
                    c = str(x["c"])
                    adv = c in today_codes          # 晋级＝昨日池成员在 date8 涨停池中（继续涨停）
                    m2 = lead_map.get(c) or {}
                    members.append({
                        "c": x["c"], "n": x["n"], "pct": x.get("pct"),
                        "lbc": lv, "adv": adv,
                        "hy": x.get("hy"), "conc": conc_map2.get(c) or [],
                        "lead": m2.get("lead"), "pop": m2.get("pop"),
                        "tag": "炸板" if c in zb_codes else ("未上榜" if not adv else ""),
                    })
                members.sort(key=lambda m: (not m["adv"],
                                            -((m.get("pct") or 0))))
                prom = sum(1 for m in members if m["adv"])
                out["ladder"].append({"n": lv, "prevCount": len(mem),
                                      "promCount": prom, "members": members})

        # ---- 9. 组装输出 ----
        out["zt"] = rows
        out["dt"] = dt_n
        out["zb"] = len(zb_pool or [])
        return json.dumps(out, ensure_ascii=False)

    return cached_json("ztpool", 60, build)


# ---- Part11 · 选股器：战法扫描（《战法大全》可量化三战法，2026-11-14） ----------------
# 三层漏斗：①粗筛＝本地涨停历史近10日（零请求）+ clist 涨幅榜前200 → 合并候选（≤240 只）
#          ②细筛＝逐只日K 250 根（KLINE_POOL 并发3，东财源）   ③判定＝三战法同算一份日K
# 战法：N字首板吸筹(nz) / 涨停回调低吸(pullback) / 筹码集中度(conc)。全公开数据、零 MCP 额度。
# 建议盘后/凌晨跑批（避开东财盘中限流）；结果当日缓存落盘。
SCREENER = {"result": None, "date": "", "busy": False, "progress": "", "err": ""}
SCREENER_LOCK = threading.Lock()
SCREENER_STORE = _wpath("screener_store.json")
SCREENER_MAX_CANDS = 240
SCREENER_MV_MAX = 600       # 流通市值上限（亿）——书口径 300 亿，放宽留候选


def _sc_decay_coef(mv_yi):
    """筹码衰减系数（战法大全 p242）：流通市值<500亿 1.66 / 500-1000亿 2.2 / 千亿+ 3.48"""
    if mv_yi is None:
        return 1.66
    if mv_yi < 500:
        return 1.66
    if mv_yi < 1000:
        return 2.2
    return 3.48


def _sc_bbi(krows, i):
    """BBI 多空线（斐波那契参数 5,8,13,21，战法大全 p503）在 i 处的值。"""
    tot = 0.0
    for n in (5, 8, 13, 21):
        if i + 1 < n:
            return None
        tot += sum(krows[j][2] for j in range(i - n + 1, i + 1)) / n
    return tot / 4.0


def _nz_model(krows):
    """战法①N字首板吸筹（p498-501）：左侧倍量大阳/涨停（段内涨幅<55%）→ 洗盘3-25日、
    缩量至起涨量62%以下、不破启动位（容忍4%）→ 今日放量大阳突破洗盘平台高点＝第二买点。"""
    n = len(krows) - 1
    if n < 25:
        return None
    today = krows[n]
    c_prev = krows[n - 1][2]
    pct_today = (today[2] / c_prev - 1) * 100 if c_prev else 0
    if pct_today < 4.5:
        return None                                   # 触发日须大阳级
    for j in range(max(6, n - 30), n - 4):
        r = krows[j]
        c_p = krows[j - 1][2]
        pct_j = (r[2] / c_p - 1) * 100 if c_p else 0
        avg5 = sum(krows[k][5] for k in range(max(0, j - 5), j)) / max(1, min(5, j))
        if pct_j < 6.5 or r[5] < avg5 * 1.8:
            continue                                  # 起涨日：大阳/涨停 + 倍量
        seg_hi = max(krows[k][3] for k in range(j, n + 1))
        if c_p > 0 and (seg_hi / c_p - 1) * 100 > 55:
            continue                                  # 左侧涨幅过大＝可能出货
        wash = krows[j + 1:n]
        if len(wash) < 3 or len(wash) > 25:
            continue                                  # 洗盘时长 3-25 日（书 5-20 宽容）
        if min(wk[4] for wk in wash) < r[1] * 0.96:
            continue                                  # 洗盘有效跌破启动位 → 作废
        wash_v = sum(wk[5] for wk in wash) / len(wash)
        if wash_v > r[5] * 0.62:
            continue                                  # 洗盘未缩量至起涨量 62% 以下
        plat_hi = max(wk[3] for wk in wash)
        if (today[2] > plat_hi or pct_today >= 9) and today[5] > wash_v * 1.25:
            return ("N字首板吸筹：起涨 %s 涨%.1f%% → 洗盘%d日缩量至%.0f%% → 今日放量破平台高点 %.2f"
                    % (_mmdd(r[0]), pct_j, len(wash), wash_v / r[5] * 100, plat_hi),
                    {"start": _mmdd(r[0]), "washDays": len(wash),
                     "platHi": round(plat_hi, 2), "startPx": round(r[1], 2)})
    return None


def _pullback_model(krows):
    """战法②涨停回调低吸（p110 完整量化条件）：首板涨停放量站上BBI → 情绪释放点=(涨停高价+低价)/2、
    支撑=涨停日最低 → 回调≥3日阴线跌破释放点且未有效破支撑 ＝ 尾盘买点区；3阴不创新高＝出场。"""
    n = len(krows) - 1
    if n < 12:
        return None
    for j in range(max(6, n - 22), n - 2):
        r = krows[j]
        c_p = krows[j - 1][2]
        pct_j = (r[2] / c_p - 1) * 100 if c_p else 0
        if pct_j < 9.0:
            continue                                  # 涨停日（近似口径）
        if j >= 2 and (krows[j - 1][2] / krows[j - 2][2] - 1) * 100 > 9.0:
            continue                                  # 前一日也涨停＝非首板
        avg5 = sum(krows[k][5] for k in range(max(0, j - 5), j)) / max(1, min(5, j))
        if r[5] < avg5 * 1.3:
            continue                                  # 涨停须放量
        bbi = _sc_bbi(krows, j)
        if bbi is None or r[2] < bbi:
            continue                                  # 收盘须站上多空线
        rel = (r[3] + r[4]) / 2.0                     # 情绪释放点
        sup = r[4]                                    # 支撑＝涨停日最低
        post = krows[j + 1:n + 1]
        days_since = len(post)
        if days_since < 3:
            continue                                  # 回调须 ≥3 日
        if not any(k[2] < rel and k[2] < k[1] for k in post):
            continue                                  # 需出现阴线跌破释放点
        if min(k[4] for k in post) < sup * 0.97:
            continue                                  # 有效跌破支撑 → 作废
        today = krows[n]
        buy_day = today[2] < rel and today[2] < today[1]
        st = "今日＝买点日（尾盘关注）" if buy_day else "已入买点区（回调中）"
        return ("涨停回调低吸：首板 %s → 回调%d日破释放点 %.2f（支撑 %.2f）· %s"
                % (_mmdd(r[0]), days_since, rel, sup, st),
                {"limitUp": _mmdd(r[0]), "rel": round(rel, 2), "sup": round(sup, 2),
                 "days": days_since, "buyDay": buy_day})
    return None


def _conc_metric(krows, circ_shares, decay_coef):
    """战法③筹码集中度（p244）：90%筹码区间集中度 <15 高度集中（配合今日涨幅）。"""
    try:
        buckets, _avg, _lo, _hi = calc_chip_dist(krows, circ_shares, 48, decay_coef)
    except Exception:  # noqa: BLE001
        return None, None, None
    conc, lo90, hi90 = _chip_conc90(buckets)
    return conc, lo90, hi90


def _sc_ok_code(c):
    return len(c) == 6 and (c[:2] in ("60", "00", "30", "68"))


def _sc_krows(c, secid):
    """细筛日K：东财 250 根优先；限流失败 → 新浪日K兜底（不受东财限流影响；
    volume 单位股→手 ÷100 与东财口径一致；日K 无 amount → amt=0，模型只用 OHLCV）。"""
    try:
        kd = json.loads(up_em_kline_daily(secid, 260))
        kl = (kd.get("data") or {}).get("klines") or []
        krows = []
        for line in kl:
            pp = line.split(",")
            if len(pp) >= 7:
                krows.append((pp[0], float(pp[1]), float(pp[2]), float(pp[3]),
                              float(pp[4]), int(float(pp[5])), float(pp[6])))
        if len(krows) >= 30:
            return krows
    except Exception:  # noqa: BLE001
        pass
    sym = ("sh" if c[0] in ("6", "9") else "sz") + c
    rows = up_sina_kline_rows(sym, 240, 260)
    krows = []
    for r in rows:
        try:
            krows.append((str(r.get("day") or "")[:10].replace("-", ""),
                          float(r.get("open") or 0), float(r.get("close") or 0),
                          float(r.get("high") or 0), float(r.get("low") or 0),
                          int(round(float(r.get("volume") or 0) / 100.0)), 0.0))
        except Exception:  # noqa: BLE001
            continue
    return krows


def _sc_ok_name(n):
    n = str(n or "").upper()
    return "ST" not in n and "退" not in n


def _sina_sym(c):
    """6位代码 → 新浪行情符号（sh/sz + 代码）。"""
    return ("sh" if c[0] in ("6", "9") else "sz") + c


def _sina_quotes(secids_str):
    """东财 ulist 被限流时的兜底：新浪实时行情（指数/个股均可，GBK，需 Referer）。
    字段对齐 api_stock_quotes 的 rows；主力净额/净占比（东财专有）缺失置 None。"""
    sym2code = {}
    for s in secids_str.split(","):
        m = re.match(r"^([01])\.(\d{6})$", s)
        if not m:
            continue
        sym2code[("sh" if m.group(1) == "1" else "sz") + m.group(2)] = m.group(2)
    out = []
    syms = list(sym2code)
    for i in range(0, len(syms), 80):
        try:
            body = fetch_upstream("https://hq.sinajs.cn/list=" + ",".join(syms[i:i + 80]),
                                  "https://finance.sina.com.cn/", tries=2, timeout=8)
        except Exception:  # noqa: BLE001
            continue
        for line in body.decode("gbk", "replace").split(";"):
            m2 = re.match(r'var hq_str_(\w+)="(.*)"', line.strip())
            if not m2:
                continue
            parts = m2.group(2).split(",")
            if len(parts) < 4 or not parts[0]:
                continue
            try:
                cur, prev = float(parts[3]), float(parts[2])
            except Exception:  # noqa: BLE001
                continue
            out.append({"c": sym2code.get(m2.group(1), m2.group(1)[2:]), "n": parts[0],
                        "p": cur, "pct": round((cur / prev - 1) * 100, 2) if prev else None,
                        "mainYi": None, "mainPct": None, "src": "sina"})
    return out


def _tencent_quotes(secids_str):
    """腾讯实时行情兜底（qt.gtimg.cn，GBK）——云端海外 egress 下新浪 hq/东财 ulist 都不可达时的第三源
    （2026-12-01 顶栏云端全「--」修复）。字段对齐 api_stock_quotes 的 rows；主力净额置 None。"""
    sym2code = {}
    for s in secids_str.split(","):
        m = re.match(r"^([01])\.(\d{6})$", s)
        if not m:
            continue
        sym2code[("sh" if m.group(1) == "1" else "sz") + m.group(2)] = m.group(2)
    out = []
    syms = list(sym2code)
    for i in range(0, len(syms), 60):
        try:
            body = fetch_upstream("https://qt.gtimg.cn/q=" + ",".join(syms[i:i + 60]),
                                  "https://gu.qq.com/", tries=2, timeout=8)
        except Exception:  # noqa: BLE001
            continue
        for line in body.decode("gbk", "replace").split(";"):
            m2 = re.match(r'v_(\w+)="(.*)"', line.strip())
            if not m2:
                continue
            parts = m2.group(2).split("~")
            if len(parts) < 5:
                continue
            try:
                cur, prev = float(parts[3]), float(parts[4])
            except Exception:  # noqa: BLE001
                continue
            if cur <= 0:
                continue
            out.append({"c": sym2code.get(m2.group(1), m2.group(1)[2:]), "n": parts[1],
                        "p": cur, "pct": round((cur / prev - 1) * 100, 2) if prev else None,
                        "mainYi": None, "mainPct": None, "src": "tencent"})
    return out


def _tencent_mv_hs(codes):
    """腾讯实时行情补 流通市值(亿)/换手率(%)：东财 clist f21/f8 被限流（连接级 down/字段 null）时的兜底源。
    字段口径：腾讯 [44]=流通市值(亿元)、[38]=换手率(%)，与东财 f21(流通市值,元→/1e8)/f8(换手率%) 一致。
    返回 {code: {"mvYi": 流通市值亿, "hs": 换手率%}}；取不到的字段为 None。"""
    out = {}
    codes = [c for c in dict.fromkeys(codes) if _sc_ok_code(c)]
    for i in range(0, len(codes), 60):
        syms = ",".join(("sh" if c[0] in "69" else "sz") + c for c in codes[i:i + 60])
        try:
            body = fetch_upstream("https://qt.gtimg.cn/q=" + syms, "https://gu.qq.com/", tries=2, timeout=8)
        except Exception:  # noqa: BLE001
            continue
        for line in body.decode("gbk", "replace").split(";"):
            m2 = re.match(r'v_(\w+)="(.*)"', line.strip())
            if not m2:
                continue
            parts = m2.group(2).split("~")
            if len(parts) < 45:
                continue

            def _gv(idx, _parts=parts):
                try:
                    return float(_parts[idx])
                except Exception:  # noqa: BLE001
                    return None
            mv, h = _gv(44), _gv(38)
            out[m2.group(1)[2:]] = {"mvYi": round(mv, 1) if mv is not None else None,
                                    "hs": round(h, 2) if h is not None else None}
    return out


def _sina_names(codes):
    """批量取名称+现价+涨跌幅（新浪实时行情 hq.sinajs.cn，GBK）。东财 ulist/clist 被限流时的兜底源，
    不受东财 IP 封禁影响。返回 {code: {"n": 名称, "p": 现价, "open": 今开, "pct": 涨跌幅}}；失败返回 {}。"""
    out = {}
    codes = [c for c in dict.fromkeys(codes) if _sc_ok_code(c)]
    for i in range(0, len(codes), 80):
        lst = ",".join(_sina_sym(c) for c in codes[i:i + 80])
        try:
            body = fetch_upstream("https://hq.sinajs.cn/list=" + lst,
                                  "https://finance.sina.com.cn/", tries=2, timeout=8)
        except Exception:  # noqa: BLE001
            continue
        for line in body.decode("gbk", "replace").split(";"):
            m = re.match(r'var hq_str_(\w+)="(.*)"', line.strip())
            if not m:
                continue
            parts = m.group(2).split(",")
            if len(parts) < 4 or not parts[0]:
                continue
            c = m.group(1)[2:]
            def _f(idx):
                try:
                    v = float(parts[idx])
                    return v if v > 0 else None
                except Exception:  # noqa: BLE001
                    return None
            px, prev = _f(3), _f(2)   # 现价 / 昨收
            pctv = round((px / prev - 1) * 100, 2) if (px and prev) else None
            out[c] = {"n": parts[0], "p": px, "open": _f(1), "pct": pctv}
    return out


def _mmdd(d):
    """K线日期 '20261105' / '2026-11-05' → '11-05'（战法明细里的 MM-DD 展示）。"""
    s = re.sub(r"[^\d]", "", str(d or ""))
    return ("%s-%s" % (s[4:6], s[6:8])) if len(s) == 8 else str(d or "")


def _screener_build(strategies, today_dash):
    """三层漏斗主流程。strategies ⊆ {nz, pullback, conc}。"""
    import datetime as _dt
    t0 = time.time()
    SCREENER["progress"] = "粗筛候选…"
    # ---- 粗筛①：近 10 个交易日涨停过的票（本地 hist 缓存，零上游请求） ----
    hist_days = _zt_hist_load().get("days", {})
    base = _dt.date.today()
    zt_recent = set()
    for w in range(0, 14):
        d = base - _dt.timedelta(days=w)
        if d.weekday() >= 5:
            continue
        for c in hist_days.get(time.strftime("%Y%m%d", d.timetuple())) or []:
            zt_recent.add(str(c))
    # ---- 粗筛②：今日涨幅榜前 200（clist 2 页） ----
    cl = {}
    for pn in (1, 2):
        try:
            q = urllib.parse.urlencode({
                "pn": str(pn), "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
                "fid": "f3", "ut": EM_UT_CLIST,
                "fs": "m:0+t:6,m:0+t:80,m:1+t:2",
                "fields": "f2,f3,f8,f12,f13,f14,f20,f21,f62,f184,f100",
            })
            body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for x in diff:
                c = str(x.get("f12") or "")
                if _sc_ok_code(c) and _sc_ok_name(x.get("f14")):
                    cl[c] = x
        except Exception:  # noqa: BLE001
            break
    # ---- 合并候选：A 类（有行情快照，可市值过滤）优先，B 类（仅涨停历史）补足 ----
    cand_meta = []
    seen = set()
    for c, x in cl.items():
        p = x.get("f2")
        mv = x.get("f21")
        mv_yi = round(mv / 1e8, 1) if isinstance(mv, (int, float)) else None
        if mv_yi is not None and not (8 <= mv_yi <= SCREENER_MV_MAX):
            continue
        cand_meta.append({
            "secid": ("1." if c[0] in ("69",) else "0.") + c, "c": c,
            "n": str(x.get("f14") or c), "p": p, "pct": x.get("f3"),
            "hs": x.get("f8"), "mvYi": mv_yi,
            "shares": (mv / p if (p and isinstance(p, (int, float)) and p > 0) else None),
            "coef": _sc_decay_coef(mv_yi), "mainYi":
            (round(x["f62"] / 1e8, 2) if isinstance(x.get("f62"), (int, float)) else None),
            "hy": str(x.get("f100") or ""),
        })
        seen.add(c)
    for c in zt_recent:
        if c in seen or len(cand_meta) >= SCREENER_MAX_CANDS:
            continue
        if not _sc_ok_code(c) or not (c in cl):
            continue
        cand_meta.append({"secid": ("1." if c[0] in ("69",) else "0.") + c, "c": c,
                          "n": "", "p": None, "pct": None, "hs": None, "mvYi": None,
                          "shares": None, "coef": 1.66, "mainYi": None, "hy": ""})
        seen.add(c)
    # B 类（仅涨停历史、无快照）入候选：hist 票优先于涨幅榜尾部
    for c in zt_recent:
        if len(cand_meta) >= SCREENER_MAX_CANDS:
            break
        if not _sc_ok_code(c):
            continue
        if any(m["c"] == c for m in cand_meta):
            continue
        cand_meta.append({"secid": ("1." if c[0] in ("69",) else "0.") + c, "c": c,
                          "n": "", "p": None, "pct": None, "hs": None, "mvYi": None,
                          "shares": None, "coef": 1.66, "mainYi": None, "hy": ""})
    if len(cand_meta) > SCREENER_MAX_CANDS:
        cand_meta = cand_meta[:SCREENER_MAX_CANDS]

    # ---- 候选快照补齐：缺名称/现价的（hist 票）批量 ulist 回填（240 只 ≈ 3 次请求） ----
    missing_meta = [m for m in cand_meta if not m["n"] or m["p"] is None]
    for i in range(0, len(missing_meta), 60):
        chunk = missing_meta[i:i + 60]
        try:
            hq = json.loads(up_em_hq(",".join(m["secid"] for m in chunk), "f12,f14,f2,f3"))
            diff = (hq.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            byc = {}
            for x in diff:
                byc[str(x.get("f12") or "")] = x
            for m in chunk:
                x = byc.get(m["c"])
                if not x:
                    continue
                m["n"] = str(x.get("f14") or m["c"])
                m["p"] = x.get("f2")
                m["pct"] = x.get("f3")
        except Exception:  # noqa: BLE001
            break
    # 东财 ulist 被限流（或部分票缺失）→ 新浪实时行情补名称/现价/涨跌幅（不受东财 IP 封禁影响）
    still = [m for m in cand_meta if not m["n"] or m["p"] is None or m.get("pct") is None]
    if still:
        smap = _sina_names([m["c"] for m in still])
        for m in still:
            s = smap.get(m["c"])
            if not s:
                continue
            if not m["n"]:
                m["n"] = s.get("n") or m["c"]
            if m["p"] is None:
                m["p"] = s.get("p")
            if m.get("pct") is None:
                m["pct"] = s.get("pct")

    # ---- 细筛：逐只日K（并发3），三战法同算一份日K ----
    def one(meta):
        hits = []
        try:
            krows = _sc_krows(meta["c"], meta["secid"])
            if len(krows) >= 30:
                if "nz" in strategies:
                    h = _nz_model(krows)
                    if h:
                        hits.append({"strategy": "nz", "detail": h[0], "keys": h[1]})
                if "pullback" in strategies:
                    h = _pullback_model(krows)
                    if h:
                        hits.append({"strategy": "pullback", "detail": h[0], "keys": h[1]})
                if "conc" in strategies:
                    conc, lo90, hi90 = _conc_metric(krows, meta.get("shares"), meta.get("coef", 1.0))
                    if conc is not None:
                        meta["concNum"] = conc
                        if conc < 15 and isinstance(meta.get("pct"), (int, float)) and meta["pct"] >= 5:
                            # ★主信号：60 日回测（次日开盘介入·持有10日·扣成本）净均 +5.59%、
                            # 胜率 52.4%、盈利因子 2.78、样本外 +5.67%；基线 +1.67% → 超额 ≈ +3.9%/笔。
                            # nz/pullback 为观察信号（多口径回测无超额，2026-11-17，详见面板 footer）
                            hits.append({"strategy": "conc", "primary": True,
                                         "detail": "筹码高度集中 %.1f%%（90%%区间 %.2f-%.2f）· 回测口径：次日开盘介入·持有10日" % (conc, lo90, hi90),
                                         "keys": {"lo": lo90, "hi": hi90}})
        except Exception:  # noqa: BLE001
            pass
        return meta, hits

    out_rows, done_n = [], 0
    futs = [KLINE_POOL.submit(one, mm) for mm in cand_meta]
    for fut in as_completed(futs):
        done_n += 1
        SCREENER["progress"] = "细筛 %d/%d" % (done_n, len(cand_meta))
        try:
            meta, hits = fut.result()
        except Exception:  # noqa: BLE001
            continue
        if hits:
            out_rows.append({
                "c": meta["c"], "n": meta["n"] or meta["c"], "p": meta.get("p"),
                "pct": meta.get("pct"), "mvYi": meta.get("mvYi"), "hs": meta.get("hs"),
                "mainYi": meta.get("mainYi"), "concNum": meta.get("concNum"),
                "hy": meta.get("hy") or "", "hits": hits,
            })
    # ---- 结果富化：题材概念（zt 概念缓存+按需补采）+ 行业板块（近3个涨停池 hybk 合并） ----
    hit_codes = [r["c"] for r in out_rows]
    conc_map = _zt_conc_map(hit_codes) if hit_codes else {}
    hy_map = {}
    d3 = _dt.date.today()
    for w in range(0, 14):   # 行业＝近14日涨停池 hybk 合并（push2ex 不限流，扩大窗口提高覆盖）
        dd = d3 - _dt.timedelta(days=w)
        if dd.weekday() >= 5:
            continue
        try:
            for x in _zt_fetch("ZT", time.strftime("%Y%m%d", dd.timetuple())):
                cc = str(x.get("c") or "")
                hyv = str(x.get("hybk") or "")
                if cc and hyv:
                    hy_map[cc] = hyv
        except Exception:  # noqa: BLE001
            break
    conc_pending = False
    for r in out_rows:
        cc = conc_map.get(r["c"])
        if cc is None:
            cc = []
            conc_pending = True
        r["conc"] = cc[:4]
        if not r.get("hy"):
            r["hy"] = hy_map.get(r["c"]) or ""
    if conc_pending:
        _zt_conc_bg(hit_codes[:40])
    # ---- mainYi（主力净额）新浪兜底：东财 clist/ulist 限流缺失时，按新浪当日主力净额
    # （lscjfb r0+r1＝超大单+大单，sina-day 口径，与 Part12 盘后回填同源；12h 缓存）补齐 ----
    miss = [r for r in out_rows if r.get("mainYi") is None]
    if miss:
        for r in miss:
            try:
                v = _ac_sina_main_net(r["c"], today_dash)
            except Exception:  # noqa: BLE001
                v = None
            if v is not None:
                r["mainYi"] = round(v / 1e8, 2)
                r["mainSrc"] = "sina-day"
    # ---- 市值/换手（东财 clist f21/f8 被限流缺失）→ 腾讯实时兜底（[44]流通市值亿、[38]换手率%）补齐；
    # 仅补 None 字段（选股基于日K，不依赖市值/换手，此处纯展示列补齐，不改命中结果）----
    mv_miss = [r for r in out_rows if r.get("mvYi") is None or r.get("hs") is None]
    if mv_miss:
        tm = _tencent_mv_hs([r["c"] for r in mv_miss])
        for r in mv_miss:
            t = tm.get(r["c"])
            if not t:
                continue
            if r.get("mvYi") is None and t.get("mvYi") is not None:
                r["mvYi"], r["mvSrc"] = t["mvYi"], "tencent"
            if r.get("hs") is None and t.get("hs") is not None:
                r["hs"], r["hsSrc"] = t["hs"], "tencent"
    # 排序：conc＝主信号（权重 2），nz/pullback＝观察信号（权重 1）；先按权重和降序，再按命中数、代码
    HIT_WEIGHT = {"conc": 2, "nz": 1, "pullback": 1}
    out_rows.sort(key=lambda r: (-sum(HIT_WEIGHT.get(h["strategy"], 1) for h in r["hits"]),
                                 -len(r["hits"]), r["c"]))
    summary = {k: sum(1 for r in out_rows if any(h["strategy"] == k for h in r["hits"]))
               for k in ("nz", "pullback", "conc")}
    res = {"ok": True, "date": today_dash, "ts": time.strftime("%H:%M:%S"),
           "pool": len(cand_meta), "scanned": done_n, "secs": round(time.time() - t0, 1),
           "summary": summary, "rows": out_rows[:120], "concPending": conc_pending,
           "note": "候选池＝近10日涨停股 ∪ 今日涨幅榜前200；三战法同算一份日K；板块=所属行业、题材概念=核心概念（后台补采中为 concPending）；战法命中仅为筛选信号，不构成投资建议"}
    return res


def _screener_kick(strategies, today, force):
    def run():
        try:
            res = _screener_build(strategies, today)
            with SCREENER_LOCK:
                # 空池保护（本地+云端）：东财日K限流时重扫会得到 0 行，别覆盖掉
                # 同日已扫出的有效结果；仅 force 或 store 本就空时允许覆盖。
                if not (res.get("rows") or []) and not force:
                    _st = _json_load(SCREENER_STORE, None)
                    if isinstance(_st, dict) and (_st.get("data") or {}).get("rows"):
                        SCREENER["busy"] = False
                        sys.stderr.write("[screener] 空池构建，保留 store 已有结果不覆盖\n")
                        return
                SCREENER["result"], SCREENER["date"], SCREENER["busy"] = res, today, False
                try:
                    _json_save(SCREENER_STORE, {"date": today, "data": res})
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            with SCREENER_LOCK:
                SCREENER["busy"], SCREENER["err"] = False, str(e)[:200]
    threading.Thread(target=run, daemon=True).start()


def _screener_topup_conc(res):
    """概念/板块中途补齐：_zt_conc_bg 后台补采完成后，把新概念自动写进当日结果行
    （不重算战法），全部齐则清 concPending。就地修改并返回 res。"""
    rows = res.get("rows") or []
    gap = [r["c"] for r in rows if not r.get("conc")]
    if gap:
        cmap = _zt_conc_map(gap)
        for r in rows:
            if not r.get("conc"):
                cc = cmap.get(r["c"])
                if cc:
                    r["conc"] = cc[:4]
        res["concPending"] = bool([1 for r in rows if not r.get("conc")])
    return res


def api_stock_screener(qs):
    """选股器：三层漏斗战法扫描（N字首板吸筹/涨停回调低吸/筹码集中度）。
    全公开数据、零 MCP 额度。当日结果缓存落盘；force=1 重跑（后台线程 + pending 轮询）。"""
    strategies = set((qs.get("strategies", ["nz,pullback,conc"])[0] or "").split(",")) \
        & {"nz", "pullback", "conc"}
    if not strategies:
        strategies = {"nz", "pullback", "conc"}
    force = (qs.get("force", [""])[0] or "").strip() in ("1", "true", "yes")
    today = time.strftime("%Y-%m-%d")
    with SCREENER_LOCK:
        # 内存缓存命中需「当日 且 有数据」；空池（云端出口算不出当日）不命中，落下面「最近可用 store」
        # → 避免云端空结果遮蔽本机中继推来的前一日结果
        if (not force and SCREENER["result"] and SCREENER["date"] == today
                and (SCREENER["result"].get("rows") or [])):
            _screener_topup_conc(SCREENER["result"])
            return json.dumps(SCREENER["result"], ensure_ascii=False)
        if SCREENER["busy"]:
            return json.dumps({"ok": True, "pending": True, "progress": SCREENER["progress"],
                               "err": SCREENER["err"]}, ensure_ascii=False)
        if not force:
            try:
                with open(SCREENER_STORE, encoding="utf-8") as f:
                    st = json.load(f)
                data = st.get("data")
                # ① 当日命中（date==today）→ 直接服务；
                # ② 否则用「最近有数据的一天」（本机中继推来的前一日结果）：云端出口算不出
                #    当日空数据，用最近可用结果顶上（data 内 date 标真实日期），避免空池覆盖中继缓存
                if data:
                    out = dict(data)
                    out["fallback"] = st.get("date") != today
                    SCREENER["result"], SCREENER["date"] = out, st.get("date") or today
                    _screener_topup_conc(out)
                    return json.dumps(out, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
        SCREENER["busy"], SCREENER["progress"], SCREENER["err"] = True, "粗筛候选…", ""
    _screener_kick(strategies, today, force)
    return json.dumps({"ok": True, "pending": True, "progress": SCREENER["progress"]},
                      ensure_ascii=False)


LAST_GOOD_QUOTES = {}   # secids -> {"rows": [...], "asOf": "HH:MM"}；按请求标的隔离，避免自选股错拿顶栏指数快照


# ---- 本地→云端 数据中继（2026-12-03）：云端出口连不上东财/新浪，本地（家用 IP）定时把
#      已抓好的数据 POST 到云端 /api/relay/push，落 /data/relay.json；对应端点 live 全空时
#      回退服中继数据（带 src=relay 标记）。中继文件只在数据盘，不随代码包分发。----
RELAY_PATH = _wpath("relay.json")
RELAY_MAX_AGE = 30 * 60      # 秒：中继数据 30min 内视为新鲜（盘中每 3min 推一次，留足掉线余量）
RELAY_MODULES = ("marketvolume", "stockquotes", "ktrends", "sectorffcurves", "stockdata", "datatransfer")
# 盘中分钟观测实际拉的 21 个标的（1 上证综指 + 20 ETF，与 site/app.js 的 ETFS + INDEX_SECID 保持一致；
# 改动 ETF 清单时这里也要同步）。sh=沪深(m=1)，sz=深市(m=0)。
RELAY_KTRENDS_SYMBOLS = (
    "sh000001,"
    "sh510310,sh588000,sz159915,sh510300,sh563360,sz159352,sh512100,sz159338,"
    "sh510500,sz159949,sh588080,sh510050,sh510210,sz159845,sz159952,sz159361,"
    "sh512050,sz159633,sh560010,sz159919"
)


def _relay_write(modules):
    """云端侧：把本地推送的 modules（{name: {ts, payload}}）原子写入 /data/relay.json。"""
    payload = {"ts": time.time(), "modules": modules}
    os.makedirs(os.path.dirname(RELAY_PATH) or ".", exist_ok=True)
    with open(RELAY_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(RELAY_PATH + ".tmp", RELAY_PATH)


def _datatransfer_write(files):
    """云端侧：把中继推送的数据文件按白名单写进可写盘（/data）。防任意路径写入。
    files: {rel_path: 文本内容}。返回写入文件数。"""
    import fnmatch
    ALLOW = ("auction_market/*.json", "auction_picks.json", "screener_store.json",
             "mx_dark_store.json", "ztrelay/*.json", "auction_zt_*.json",
             "margin/*.json")
    if not isinstance(files, dict):
        return 0
    n = 0
    for rel, content in files.items():
        rel = str(rel).replace("\\", "/").lstrip("/")
        if not any(fnmatch.fnmatch(rel, pat) for pat in ALLOW):
            continue
        if not isinstance(content, str):
            continue
        fp = os.path.join(WRITABLE_DIR, rel)
        try:
            os.makedirs(os.path.dirname(fp) or ".", exist_ok=True)
            with open(fp + ".tmp", "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(fp + ".tmp", fp)
            n += 1
        except OSError:
            pass
    return n


def _relay_read(module, max_age=RELAY_MAX_AGE):
    """读某模块中继 payload（JSON 字符串）；不存在/超龄/损坏 → None。"""
    try:
        with open(RELAY_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    m = (d.get("modules") or {}).get(module)
    if not isinstance(m, dict):
        return None
    ts = float(m.get("ts") or d.get("ts") or 0)
    if ts <= 0 or time.time() - ts > max_age:
        return None
    return m.get("payload")


def _relay_fallback(module, live, empty_fn):
    """live（JSON 字符串）经 empty_fn 判定「不可用/空」时，回退中继 payload（带 src=relay）。
    返回最终 JSON 字符串。live 正常或无中继时原样返回 live。"""
    try:
        d = json.loads(live)
    except Exception:  # noqa: BLE001
        d = {}
    if not empty_fn(d):
        return live
    rp = _relay_read(module)
    if rp:
        try:
            r = json.loads(rp)
            if isinstance(r, dict):
                r["src"] = "relay"
                return json.dumps(r, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
    return live


def _symbol_to_secid(sym):
    m = re.match(r"^(sh|sz|bj)([0-9]{6})$", sym or "")
    if not m:
        return None
    return {"sh": "1", "sz": "0", "bj": "0"}.get(m.group(1), "1") + "." + m.group(2)


def _code_to_secid(code):
    """6 位代码 → secid（沪 6 开头→1.，深 0/3 开头→0.，其余按 0.）。供只有 code 的端点查中继用。"""
    code = str(code or "").strip()
    if not re.match(r"^[0-9]{6}$", code):
        return None
    mk = "1" if code[0] == "6" else "0"
    return mk + "." + code


def _stock_relay(secid, key, max_age=RELAY_MAX_AGE):
    """读中继 stockdata 里某股某数据集（JSON 字符串）；无/超龄 → None。"""
    p = _relay_read("stockdata", max_age)
    if not p:
        return None
    try:
        d = json.loads(p)
    except Exception:  # noqa: BLE001
        return None
    s = (d.get("stocks") or {}).get(secid)
    if not isinstance(s, dict):
        return None
    return (s.get("ds") or {}).get(key)


def _stock_live_or_relay(secid, key, live_fn):
    """live_fn 返回 JSON 字符串；抛错（云端出口被掐、无 lastgood）时回退中继 stockdata。"""
    try:
        return live_fn()
    except Exception:  # noqa: BLE001
        rp = _stock_relay(secid, key)
        if rp is not None:
            return rp
        raise


# 单只股要中继的数据集（与 app-stock.js 实际请求对齐）：key -> (取数函数, 说明)
# 本地能连东财/新浪，云端不能 → 本地抓好整包推过去，云端 live 失败时回退。
def _relay_stock_bundle(secid):
    """抓一只股的全套数据集（本机调用，东财/新浪都通）：直接调各端点函数，返回前端要的 JSON。
    key 与 app-stock.js 实际请求对齐；抓不到的键跳过。返回 {key: json_str}。"""
    code = secid.split(".")[1]
    sym = ("sh" if secid.startswith("1.") else "sz") + code
    out = {}

    def grab(k, fn):
        try:
            s = fn()
            if s:
                out[k] = s
        except Exception:  # noqa: BLE001
            pass

    grab("snapshot", lambda: api_stock_snapshot({"secid": [secid]}))
    grab("ffmin", lambda: api_stock_ffmin({"secid": [secid]}))
    grab("ffday", lambda: api_stock_ffday({"secid": [secid], "lmt": ["250"]}))
    grab("klineturnover", lambda: api_stock_klineturnover({"secid": [secid], "lmt": ["40"]}))
    grab("kline_1_260", lambda: api_kline({"symbol": [sym], "scale": ["1"], "datalen": ["260"]}))
    grab("kline_240_40", lambda: api_kline({"symbol": [sym], "scale": ["240"], "datalen": ["40"]}))
    grab("lhb", lambda: api_stock_lhb({"code": [code], "lmt": ["60"]}))
    grab("chips", lambda: api_stock_chips({"secid": [secid]}))
    return out


def _ztrelay_ensure(day8):
    """把某日 ZT/DT/ZB 涨停原始池落 ztrelay/{day8}.json（供 ztpool 离线读，云端出口连不上 push2ex）。
    幂等且控频：非今日只抓一次（永久缓存）；今日每 30 分钟刷新一次（盘中池在增长，收盘后自然定局）。"""
    import datetime as _dt
    p = _wpath(os.path.join("ztrelay", day8 + ".json"))
    today8 = time.strftime("%Y%m%d")
    mtime = os.path.getmtime(p) if os.path.isfile(p) else 0
    fresh = (time.time() - mtime) < 1800
    if os.path.isfile(p) and (day8 != today8 or fresh):
        return False                       # 历史日已缓存 / 今日 30min 内已刷新 → 跳过（不重复打 push2ex）
    try:
        data = {"ZT": _zt_fetch("ZT", day8), "DT": _zt_fetch("DT", day8), "ZB": _zt_fetch("ZB", day8)}
    except Exception:  # noqa: BLE001
        return False
    if not data.get("ZT"):
        return False                      # 非交易日 / 抓取失败 → 不落盘
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)
    return True


def _relay_pusher_once(base_url, pwd, hot_stocks=()):
    """单次推送：抓取本机 4 端点 + hot_stocks 个股数据，POST 到云端 /api/relay/push。"""
    now = time.time()
    modules = {}

    def try_mod(name, fn):
        try:
            s = fn()
            if s:
                modules[name] = {"ts": now, "payload": s}
        except Exception:  # noqa: BLE001
            pass

    try_mod("marketvolume", lambda: api_market_volume({}))
    try_mod("stockquotes", lambda: api_stock_quotes({"secids": ["1.000001,0.399001,0.399006,1.000688"]}))
    # ktrends 必须推「盘中分钟观测」实际用的 21 个标的（1 指数 + 20 ETF，与 app.js trendsBatch 一致），
    # 只推 4 指数会导致云端 20 ETF 分时全空（"仅取到 0/20 只ETF"）
    try_mod("ktrends", lambda: api_ktrends({"symbols": [RELAY_KTRENDS_SYMBOLS], "scale": ["1"], "datalen": ["260"]}))
    try_mod("sectorffcurves", lambda: api_sector_curves({}))
    # 个股暗盘资金：预取 hot_stocks 每只股全套数据集，推 stockdata 模块
    if hot_stocks:
        stocks = {}
        for sid in hot_stocks:
            ds = _relay_stock_bundle(sid)
            if ds:
                stocks[sid] = {"ts": now, "ds": ds}
        if stocks:
            modules["stockdata"] = {"ts": now,
                                    "payload": json.dumps({"stocks": stocks}, ensure_ascii=False)}
    # datatransfer：本机→云端 数据文件（竞价 market/picks、涨停池原始缓存、选股器、暗盘 store）。
    # 云端 /data 被回收清空、且出口连不上东财/新浪时，这 4 类数据靠本通道 3min 自愈；
    # 云端按白名单写 /data，各端点读自己文件即恢复（端点无需改动）。
    try:
        files = {}

        def _grab(rel):
            fp = os.path.join(WRITABLE_DIR, rel)
            if os.path.isfile(fp):
                with open(fp, "r", encoding="utf-8") as _f:
                    files[rel] = _f.read()

        mkt_dir = os.path.join(WRITABLE_DIR, "auction_market")
        if os.path.isdir(mkt_dir):
            days = sorted(os.path.splitext(f)[0] for f in os.listdir(mkt_dir)
                          if f.endswith(".json"))[-5:]
            for d in days:
                _grab(os.path.join("auction_market", d + ".json"))
        # 两融日度存档 data/margin：推最近 MARGIN_RELAY_DAYS 日（~4KB/日，云端 /data 清空后 3min 自愈）
        mg_dir = os.path.join(WRITABLE_DIR, "margin")
        if os.path.isdir(mg_dir):
            for f in sorted(g for g in os.listdir(mg_dir) if g.endswith(".json"))[-MARGIN_RELAY_DAYS:]:
                _grab(os.path.join("margin", f))
        for rel in ("auction_picks.json", "screener_store.json", "mx_dark_store.json"):
            _grab(rel)
        # 涨停池原始缓存 ztrelay：确保最近 5 交易日落盘（今日 30min 刷新、历史日只抓一次）再推
        import datetime as _dt
        base = _dt.date.today()
        zdays = []
        for i in range(0, 10):
            w = base - _dt.timedelta(days=i)
            if w.weekday() >= 5:
                continue
            d8 = time.strftime("%Y%m%d", w.timetuple())
            _ztrelay_ensure(d8)
            _grab(os.path.join("ztrelay", d8 + ".json"))
            zdays.append(d8)
            if len(zdays) >= 5:
                break
        if files:
            modules["datatransfer"] = {"ts": now,
                                       "payload": json.dumps({"files": files}, ensure_ascii=False)}
    except Exception:  # noqa: BLE001
        pass
    if not modules:
        return False
    body = json.dumps({"password": pwd, "modules": modules}).encode("utf-8")
    req = urllib.request.Request(base_url + "/api/relay/push", data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    import ssl
    try:
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                sys.stderr.write("[relay] push %s -> HTTP %s\n" % (list(modules.keys()), r.status))
                return r.status == 200
        except ssl.CertificateError:
            # 证书链含自签（公司代理 MITM）：仅推我方站点 → 退化为不校验证书，避免掉线丢数据
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
                sys.stderr.write("[relay] push(ssl-noverify) %s -> HTTP %s\n"
                                 % (list(modules.keys()), r.status))
                return r.status == 200
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[relay] push fail: %s\n" % e)
        return False


def _daily_catchup(day, hot_stocks):
    """每日盘后追跑（仅本机，2026-12-10 加固）：① force 重跑选股器刷新 store
    （12-04→12-10 冻结 7 天＝纯拉模型没人 force 跑）；② hot 股暗盘近 14 交易日缺失日
    seed 进 mx_pending，由 _mx_pending_drain_loop 按供应商额度逐日回填。"""
    import datetime as _dt
    # ① 选股器当日重跑：仅当 store 日期不是今天且不忙时
    try:
        with SCREENER_LOCK:
            stale = SCREENER["date"] != day
            busy = SCREENER["busy"]
        if stale and not busy:
            _screener_kick({"nz", "pullback", "conc"}, day, True)
            sys.stderr.write("[catchup] screener force 重跑 %s\n" % day)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[catchup] screener error: %s\n" % e)
    # ② hot 股暗盘近 14 交易日缺失日 → mx_pending
    base = _dt.date.today()
    miss_days = []
    for i in range(14):
        w = base - _dt.timedelta(days=i)
        if w.weekday() < 5:
            miss_days.append(time.strftime("%Y-%m-%d", w.timetuple()))
    for secid in hot_stocks:
        try:
            code = str(secid).split(".")[-1]
            store = _mx_store_load().get(code) or {}
            missing = [d for d in miss_days if d not in store]
            if missing:
                _mx_pending_add(code, code, missing)
                sys.stderr.write("[catchup] mxdark seed %s + %s\n" % (code, ",".join(missing)))
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[catchup] mxdark seed error %s: %s\n" % (secid, e))


def relay_pusher_loop():
    """本地→云端 数据中继推送器（2026-12-03）：仅当 BASE_DIR 同时存在 relay_config.json +
    cloud_password.txt 时运行（= 本机）；云端无这两个文件 → 直接返回 no-op。
    解云端出口连不上东财/新浪的问题。"""
    cfg_path = os.path.join(BASE_DIR, "relay_config.json")
    pwd_path = os.path.join(BASE_DIR, "cloud_password.txt")
    if not (os.path.exists(cfg_path) and os.path.exists(pwd_path)):
        return
    try:
        cfg = json.load(open(cfg_path, encoding="utf-8"))
        pwd = open(pwd_path, encoding="utf-8").read().strip()
    except Exception:  # noqa: BLE001
        return
    base = str(cfg.get("url", "")).rstrip("/")
    interval = int(cfg.get("interval_sec", 180) or 180)

    def _norm_hot(s):
        s = str(s).strip()
        if re.match(r"^[01]\.[0-9]{6}$", s):      # 已是 secid
            return s
        if re.match(r"^[0-9]{6}$", s):             # 裸 6 位代码 → secid
            return _code_to_secid(s)
        return None

    hot_stocks = [x for x in (_norm_hot(s) for s in (cfg.get("hot_stocks") or [])) if x]
    if not base or not pwd or not base.startswith(("http://", "https://")):
        return
    sys.stderr.write("[relay] pusher started: base=%s every %ds hot_stocks=%s\n" % (base, interval, hot_stocks))
    # 首次立即推一次（不用等首个周期）
    try:
        _relay_pusher_once(base, pwd, hot_stocks)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[relay] initial push error: %s\n" % e)
    _catchup_days = set()   # 已追跑过的日期（当日 15:35 后一次，防重复）
    while True:
        time.sleep(interval)
        # 每日盘后追跑（仅本机跑此循环，云端无 relay_config → 不会误跑空池覆盖中继 store）：
        # 15:35 后当天首次进入 → force 重跑选股器 + hot 股暗盘缺失日 seed（防 store 再冻结）
        _day = time.strftime("%Y-%m-%d")
        if (time.localtime().tm_wday < 5 and time.strftime("%H%M") >= "1535"
                and _day not in _catchup_days):
            _catchup_days.add(_day)
            threading.Thread(target=_daily_catchup, args=(_day, hot_stocks), daemon=True).start()
        try:
            _relay_pusher_once(base, pwd, hot_stocks)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[relay] push error: %s\n" % e)


def api_stock_quotes(qs):
    """自选股批量快照：ulist.np/get 一次拉多只（现价/涨跌幅/主力净流入/净占比）。"""
    raw = (qs.get("secids", [""])[0] or "").strip()
    secids = ",".join(s for s in raw.split(",") if re.match(r"^[01]\.[0-9]{6}$", s))[:4000]
    if not secids:
        raise ValueError("bad secids")

    def build():
        rows = []
        src = "em"
        try:
            q = urllib.parse.urlencode({
                "ut": EM_UT_CLIST, "fltt": "2", "invt": "2", "secids": secids,
                "fields": "f2,f3,f12,f14,f62,f184",
            })
            body = fetch_upstream(EM_UPSTREAMS[0] + "/api/qt/ulist.np/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for x in diff:
                f62 = x.get("f62")
                rows.append({
                    "c": x.get("f12"), "n": x.get("f14"),
                    "p": x.get("f2"), "pct": x.get("f3"),
                    "mainYi": round(f62 / 1e8, 2) if isinstance(f62, (int, float)) else None,
                    "mainPct": x.get("f184"),
                })
        except Exception:  # noqa: BLE001
            rows = []
        if not rows:
            src = "sina"
            rows = _sina_quotes(secids)
        if not rows:
            src = "tencent"
            rows = _tencent_quotes(secids)
        if rows:
            LAST_GOOD_QUOTES[secids] = {"rows": rows, "asOf": time.strftime("%H:%M")}
            return json.dumps({"ok": True, "rows": rows, "src": src}, ensure_ascii=False)
        # 全源失败 → 只回退同一组 secids 的最近成功值（stale 标记 + asOf），杜绝自选股错配顶栏指数
        snap = LAST_GOOD_QUOTES.get(secids)
        if snap and snap.get("rows"):
            return json.dumps({"ok": True, "rows": snap["rows"], "src": "stale",
                               "asOf": snap["asOf"]}, ensure_ascii=False)
        return json.dumps({"ok": True, "rows": [], "src": "empty"}, ensure_ascii=False)

    # 中继兜底：顶栏四指数 live 全源失败（rows 空）时，服本地推来的中继报价
    return _relay_fallback("stockquotes", cached_json("ulist:%s" % secids, 20, build),
                          lambda d: not d.get("rows"))


# ---- 板块资金流向（第四部分 · 分钟级板块主力净流入） -------------------------

def up_em_sectors():
    """东财 clist：行业板块(m:90+t:2)当日主力净流入（2026-11-14 起不再混入概念/风格板块——
    概念类「红利股/茅指数/MSCI中国」常霸榜，行业口径名字固定更直观）。
    正序/倒序各一页，合并去重后取「净流入前 100 + 净流出前 100」两端返回；
    浏览器从中挑 强12（最前）+ 弱10（最后，即最负）。"""
    seen, alls = {}, []
    for fs in ("m:90+t:2",):
        for po in (1, 0):
            q = urllib.parse.urlencode({
                "pn": "1", "pz": "100", "po": str(po), "np": "1",
                "fltt": "2", "invt": "2", "fid": "f62", "fs": fs,
                "fields": "f12,f14,f62",
            })
            body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for row in diff:
                code, name, flow = row.get("f12"), row.get("f14"), row.get("f62")
                if not code or code in seen or not isinstance(flow, (int, float)):
                    continue
                seen[code] = 1
                alls.append({"id": code, "name": name, "flow": flow})
    alls.sort(key=lambda x: x["flow"], reverse=True)
    top, bot = alls[:100], alls[-100:]
    top_ids = set(x["id"] for x in top)
    merged = top + [x for x in bot if x["id"] not in top_ids]   # 流入前100 + 流出前100（去重）
    return json.dumps({"ok": True, "sectors": merged}, ensure_ascii=False)


def api_sector_list(qs):
    return cached_json("sector:list", 30, up_em_sectors)


def api_sector_ffmin(qs):
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^90\.BK[0-9]{4}$", secid):
        raise ValueError("bad sector secid")
    return cached_json("sectorff:" + secid, 60, lambda: up_em_fflow(secid, 1, 0))


# ---- 板块分钟资金流曲线（2026-11-09 起真实数据） -----------------------------
# 东财无板块级分钟资金流公开接口（90.BKxxxx 的 fflow/kline 在 push2his 返回空 klines，
# push2 直接断连），改为真实数据聚合：每板块取成分股成交额 TopN 的分钟资金流
# （fflow/kline klt=1，与个股「分钟资金流」同源同口径）逐分钟求和。
# 入图板块：行业+概念按当日主力净流入排序的 强12+弱10；KPI 五档为这 22 板块聚合汇总。
SECTOR_CURVE_UP = 12        # 强12（主力净流入前12）
SECTOR_CURVE_DOWN = 10      # 弱10（净流出前10）
SECTOR_CURVE_STOCKS = 10    # 每板块成分股：成交额Top10


def _sector_ff_ttl():
    """盘中 300s 中缓存（2026-11-14 45s→90s 防限流；2026-12-02 90s→300s：一次构建 ~220 个
    成分股请求，90s 重建 ≈ 8800 请求/小时 是撞限流主因；300s ≈ 2600/小时，分钟曲线 5 分钟一档）；
    收盘后/节假日分钟数据不再变化，600s 长缓存。"""
    now = time.localtime()
    t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    if now.tm_wday <= 4 and 33300 <= t <= 54600:      # 9:15–15:10
        return 300
    return 600


def _sector_ff_expected():
    """今日截至当前的「应完成分钟 bar 数」（2026-12-02：区分午休正常停更 vs 真截断）。
    9:30 前=0；9:30–11:30 与 13:00–15:00＝已走完的分钟；午休＝120；收盘后/周末＝240。
    前端用它替换写死的 240 判「不完整」——午休时 120/120 不再误报「数据不完整」。"""
    now = time.localtime()
    if now.tm_wday >= 5:
        return 240
    t = now.tm_hour * 3600 + now.tm_min * 60
    if t < 34200:      # 09:30 前
        return 0
    if t < 41400:      # 09:30–11:30
        return (t - 34200) // 60
    if t < 46800:      # 11:30–13:00 午休
        return 120
    if t < 54000:      # 13:00–15:00
        return 120 + (t - 46800) // 60
    return 240


def _ffmin_curves_one(secid):
    """单只个股分钟资金流（与 /api/stock/ffmin 共享 "ffmin:" 缓存）。
    → (date, [(hhmm, 主力, 小单, 中单, 大单, 超大单) 元·当日累计])；失败 None。
    字段序已实测对账：f51时间,f52主力,f53小单,f54中单,f55大单,f56超大单，
    且 恒满足 主力=超大+大、主力+中+小=0。"""
    try:
        d = json.loads(cached_json("ffmin:" + secid, _sector_ff_ttl(),
                                   lambda s=secid: up_em_fflow(s, 1, 0)))
    except Exception:  # noqa: BLE001
        return None
    kl = (d.get("data") or {}).get("klines") or []
    date, rows = "", []
    for line in kl:
        c = line.split(",")
        if len(c) < 6:
            continue
        if not date:
            date = c[0][:10]
        try:
            rows.append((c[0][11:16], float(c[1]), float(c[2]),
                         float(c[3]), float(c[4]), float(c[5])))
        except ValueError:
            continue
    return (date, rows) if rows else None


def _sector_constituents(bk):
    """板块成分股 secid 列表（成交额TopN，120s 缓存）。"""
    try:
        txt = cached_json("mbstk2:" + bk, max(120, _sector_ff_ttl()),
                          lambda b=bk: json.dumps(
                              up_em_clist("b:" + b, "f6", SECTOR_CURVE_STOCKS),
                              ensure_ascii=False))
        rows = json.loads(txt)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for row in rows or []:
        code = row.get("f12")
        try:
            mkt = int(row.get("f13"))
        except (TypeError, ValueError):
            mkt = 1 if str(code or "").startswith(("6", "9")) else 0   # f13 缺失时按代码段推断
        if mkt not in (0, 1) or not (isinstance(code, str) and code.isdigit()):
            continue
        out.append("%d.%s" % (mkt, code))
    return out


def _sector_ff_direct_curves(picks):
    """板块级分钟资金流直连（2026-12-25 实测可用）：push2.eastmoney.com 的
    /api/qt/stock/fflow/kline/get?secid=90.BKxxxx&klt=1 返回 239~240 条板块级
    真实累计五档，1 次请求/板块（22 次/轮），替代原 Top10 成分股聚合（220 次/轮）。
    字段与 _ffmin_curves_one 完全一致：f51时间,f52主力,f53小单,f54中单,f55大单,f56超大单。"""
    out, date, last = [], "", ""
    for s in picks:
        secid = s["id"] if str(s["id"]).startswith("90.") else "90." + str(s["id"])
        r = _ffmin_curves_one(secid)
        if not r:
            continue
        d, rows = r
        n = len(rows)
        if n < 60:
            continue
        cols = [[round(v[j] / 1e8, 3) for v in rows] for j in range(1, 6)]
        out.append({"id": s["id"], "name": s["name"], "stocks": 0,
                    "points": cols[0], "small": cols[1], "mid": cols[2],
                    "big": cols[3], "sup": cols[4], "trunc": n})
        if d > date:
            date = d
        if rows[-1][0] > last:
            last = rows[-1][0]
    return out, date, last


def up_sector_curves():
    tot0 = time.time()
    sectors = json.loads(cached_json("sector:list", 30, up_em_sectors)).get("sectors") or []
    need = SECTOR_CURVE_UP + SECTOR_CURVE_DOWN
    picks = sectors if len(sectors) < need else sectors[:SECTOR_CURVE_UP] + sectors[-SECTOR_CURVE_DOWN:]
    out, date, last = [], "", ""
    caliber = "em_aggregate"
    # 优先直连板块级分钟资金流（真实口径、请求量降 10 倍）；失败或残包再回退成分股聚合
    try:
        dout, ddate, dlast = _sector_ff_direct_curves(picks)
        if len(dout) >= 18 and max(int(x.get("trunc") or 0) for x in dout) >= 200:
            out, date, last, caliber = dout, ddate, dlast, "em_direct"
    except Exception:  # noqa: BLE001
        pass
    for s in ([] if caliber == "em_direct" else picks):
        secids = _sector_constituents(s["id"])
        series = [r for r in KLINE_POOL.map(_ffmin_curves_one, secids) if r]
        # 日期一致性（2026-11-24 修「陡崖/混日」bug）：限流期 ffmin lastgood 回退昨日完整 K 线、
        # 与今日部分 K 线混存。规则：优先最近「完整日」（≥200 点，即收盘完整数据）；没有则用
        # 最新日的部分数据（盘中实时）。宁可用昨天完整曲线（前端按 p.date 显示昨日回放），
        # 也不要用今天 50 点撑 240 轴的残线。
        if series:
            by_date = {}
            for _d, _r in series:
                by_date.setdefault(_d, []).append(_r)
            complete = [dd for dd, rs in by_date.items()
                        if rs and max(len(r) for r in rs) >= 200]
            best = max(complete) if complete else max(by_date)
            series = [(_d, _r) for _d, _r in series if _d == best]
        if not series:
            continue
        n = min(241, max(len(r[1]) for r in series))
        cur = [[0.0] * 5 for _ in range(n)]
        for _d, rows in series:
            for i in range(n):
                # 保持最后已知值（2026-11-24 修「悬崖」bug）：成分股 K 线常是不同时刻拉的
                # （限流期只拉到 11:30、恢复后拉全天），累计净流入是状态量——缺失区间按 0
                # 加会让曲线在该批股票数据尽头垂直跌落；改为 hold-last（与 KPI totals 口径一致）
                r = rows[i] if i < len(rows) else rows[-1]
                cell = cur[i]
                for j in range(5):
                    cell[j] += r[j + 1]
        cols = [[round(cur[i][j] / 1e8, 3) for i in range(n)] for j in range(5)]
        out.append({"id": s["id"], "name": s["name"], "stocks": len(series),
                    "points": cols[0], "small": cols[1], "mid": cols[2],
                    "big": cols[3], "sup": cols[4],
                    "trunc": n})   # 有效点数：241=完整日；<241=该板块只拿到部分分钟数据（尾端不可当真值）
        ds = max(_d for _d, _r in series)
        ls = max(_r[-1][0] for _d, _r in series)
        if ds > date:
            date = ds
        if ls > last:
            last = ls
    m = max((len(x["points"]) for x in out), default=0)

    def tot(ci):
        key = ("points", "small", "mid", "big", "sup")[ci]
        arr = []
        for i in range(m):
            v = 0.0
            for x in out:
                a = x[key]
                v += a[i] if i < len(a) else (a[-1] if a else 0.0)
            arr.append(round(v, 3))
        return arr

    sys.stderr.write("[sector-curves] %s %s 板块=%d 用时%.1fs\n"
                     % (date, last, len(out), time.time() - tot0))
    return json.dumps({
        "ok": bool(out), "date": date, "last": last, "sectors": out,
        "caliber": caliber,
        "totals": {"main": tot(0), "small": tot(1), "mid": tot(2),
                   "big": tot(3), "super": tot(4)},
    }, ensure_ascii=False)


def _sina_sector_ff_alt():
    """板块资金流·新浪实时兜底（2026-11-24，东财 push2his 限流期用）：
    分钟五档曲线只有东财有公开源，新浪顶不了分钟粒度——这里顶「实时净额快照」：
    新浪全市场资金流排行（ssggzj，不受东财 IP 封禁）按板块成分股聚合
    r0_net=超大单净额（主力近似）/ netamount=全档净额（亿），60s 缓存。
    仅作降级期参考展示，口径差异前端必须标注（超大单≈主力，非五档拆分）。"""
    def build():
        sectors = json.loads(cached_json("sector:list", 30, up_em_sectors)).get("sectors") or []
        need_n = SECTOR_CURVE_UP + SECTOR_CURVE_DOWN
        picks = sectors if len(sectors) < need_n else sectors[:SECTOR_CURVE_UP] + sectors[-SECTOR_CURVE_DOWN:]
        # 目标 code 集合（secid → 6 位代码；成分股映射走既有 120s 缓存，限流期命中旧表）
        targets, per = {}, {}
        for s in picks:
            codes = [x.split(".")[1] for x in _sector_constituents(s["id"])]
            per[s["id"]] = codes
            for c in codes:
                targets[c] = True
        need = set(targets)
        r0_map, net_map = {}, {}
        if need:
            url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "MoneyFlow.ssl_bkzj_ssggzj?page=%d&num=100&sort=netamount&asc=0&bankuai=0")
            page, stall = 1, 0
            while page <= 68 and need:
                arr = None
                for _ in range(2):
                    try:
                        req = urllib.request.Request(url % page,
                                                     headers={"Referer": "https://finance.sina.com.cn/",
                                                              "User-Agent": "Mozilla/5.0"})
                        b = urllib.request.urlopen(req, timeout=10).read()
                        arr = json.loads(b.decode("utf-8", "replace"))
                        if isinstance(arr, list):
                            break
                    except Exception:  # noqa: BLE001
                        time.sleep(0.5)
                if not arr:
                    stall += 1
                    if stall >= 2:
                        break
                    page += 1
                    continue
                stall = 0
                for x in arr:
                    sym = str(x.get("symbol") or "")
                    code = sym[2:] if len(sym) == 8 else ""
                    if code in need:
                        try:
                            r0_map[code] = float(x.get("r0_net") or 0)
                        except (TypeError, ValueError):
                            pass
                        try:
                            net_map[code] = float(x.get("netamount") or 0)
                        except (TypeError, ValueError):
                            pass
                        need.discard(code)
                page += 1
                time.sleep(0.1)
        out = []
        for s in picks:
            codes = per.get(s["id"]) or []
            r0 = sum(r0_map.get(c, 0.0) for c in codes)
            net = sum(net_map.get(c, 0.0) for c in codes)
            found = sum(1 for c in codes if c in r0_map)
            out.append({"id": s["id"], "name": s["name"],
                        "r0_yi": round(r0 / 1e8, 2), "net_yi": round(net / 1e8, 2),
                        "covered": found, "total": len(codes)})
        out.sort(key=lambda x: -x["r0_yi"])
        return json.dumps({
            "src": "sina-r0", "ts": time.strftime("%H:%M:%S"), "sectors": out,
            "note": "东财分钟曲线限流，新浪实时兜底：主力≈超大单净额（r0_net，非五档拆分），按板块成分股 Top%d 聚合" % SECTOR_CURVE_STOCKS,
        }, ensure_ascii=False)
    return json.loads(cached_json("sector:sinaalt", 60, build))


# ---- 新浪累积曲线（2026-11-25）：东财限流期也能画「各板块资金流向效果图」 ----
# 新浪 ssggzj 的 r0_net 是「当日累计」主力(超大单)净额，按 5 分钟间隔攒快照即为持续增长的
# 板块主力净流入曲线（盘中 241 分钟轴，与东财分钟曲线同形）。不依赖东财、不受 IP 封。
SECTOR_SINA_TICKS_DIR = _wpath("sector_sina_ticks")
_SINA_TICK_LOCK = threading.Lock()
_SINA_TICK_INTERVAL = 300     # 东财「健康期」预攒间隔（5 分钟/点）；限流期循环固定 60s 分钟级
_SINA_TICK_CAP = 600          # 每板块 tick 上限


def _sina_ticks_path(date_dash):
    return os.path.join(SECTOR_SINA_TICKS_DIR, date_dash + ".json")


def _sina_ticks_load(date_dash):
    try:
        with open(_sina_ticks_path(date_dash), encoding="utf-8") as f:
            obj = json.load(f)
        if isinstance(obj, dict) and isinstance(obj.get("series"), dict):
            return obj
    except Exception:  # noqa: BLE001
        pass
    return {"date": date_dash, "series": {}}


def _sina_tick_append(date_dash, ts, by_sector):
    """by_sector: {id: {"name":..., "r0": 亿}}。给每板块追加一个累计值 tick（同 ts 去重/覆盖，截断上限）。"""
    with _SINA_TICK_LOCK:
        obj = _sina_ticks_load(date_dash)
        series = obj["series"]
        for sid, info in by_sector.items():
            if not isinstance(info, dict) or "r0" not in info:
                continue
            rec = series.setdefault(sid, {"name": info.get("name", sid), "ticks": []})
            rec["name"] = info.get("name", rec.get("name", sid))
            tks = rec["ticks"]
            if tks and tks[-1]["ts"] == ts:
                tks[-1]["v"] = float(info["r0"])        # 同刻重复：刷新值
                continue
            if tks and ts < tks[-1]["ts"]:
                continue                                  # 乱序（不应发生）
            tks.append({"ts": ts, "v": float(info["r0"])})
            if len(tks) > _SINA_TICK_CAP:
                del tks[:len(tks) - _SINA_TICK_CAP]
        os.makedirs(SECTOR_SINA_TICKS_DIR, exist_ok=True)
        p = _sina_ticks_path(date_dash)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(p + ".tmp", p)


def _sina_tick_idx(hhmmss):
    """墙钟 HH:MM:SS → 盘中 241 点分钟轴下标（0=09:30 … 120=11:30 / 121=13:00 … 240=15:00）。"""
    p = str(hhmmss).split(":")
    try:
        total = int(p[0]) * 60 + int(p[1])
    except Exception:  # noqa: BLE001
        return 0
    if total < 570:
        return 0
    if total <= 690:
        return total - 570
    if total < 780:
        return 120
    if total <= 900:
        return min(240, 121 + (total - 780))   # 13:00→121 … 15:00→240（画布轴 0..240）
    return 240


def _sina_curve_payload(date_dash=None):
    """把当日新浪累积 tick 重采样成画布契约 payload：{ok,date,sectors:[{id,name,points}],main,note}。
    points 为「分钟轴实际长度」（0=09:30 …，只画到最新 tick，不画全天）；画布组件会自行
    hold-last 补到 241 点并把 tEndFull 定位到最新分钟 → live 跟随。无 ≥2 点数据时 ok=False。"""
    date_dash = date_dash or time.strftime("%Y-%m-%d")
    obj = _sina_ticks_load(date_dash)
    series = obj.get("series") or {}
    latest = 0
    for rec in series.values():
        for t in (rec.get("ticks") or []):
            if isinstance(t.get("v"), (int, float)):
                latest = max(latest, _sina_tick_idx(t["ts"]))
    out = []
    for sid, rec in series.items():
        tks = [t for t in (rec.get("ticks") or []) if isinstance(t.get("v"), (int, float))]
        if len(tks) < 2:
            continue
        n = latest + 1
        # 隐含起点 (idx0, 0) ＋ 各 tick；段内线性插值（累积量自然上升，避免冷启动 0→陡升），
        # 最后一 tick 之后 hold-last
        idxs = [0] + [_sina_tick_idx(t["ts"]) for t in tks]
        vals = [0.0] + [float(t["v"]) for t in tks]
        m = len(idxs)
        pts = [0.0] * n
        j = 0
        for i in range(n):
            while j + 1 < m and idxs[j + 1] <= i:
                j += 1
            if j + 1 < m:
                a, b, va, vb = idxs[j], idxs[j + 1], vals[j], vals[j + 1]
                pts[i] = round(va + (vb - va) * (i - a) / (b - a) if b > a else vb, 3)
            else:
                pts[i] = round(vals[j], 3)
        out.append({"id": sid, "name": rec.get("name", sid), "points": pts})
    out.sort(key=lambda x: -(x["points"][-1] if x["points"] else 0.0))
    if not out:
        return {"ok": False, "date": date_dash, "sectors": [], "main": []}
    n = len(out[0]["points"])
    main = [round(sum(s["points"][i] for s in out), 3) for i in range(n)]
    return {"ok": True, "date": date_dash, "sectors": out, "main": main,
            "note": "新浪·超大单口径：板块主力净额分钟级累积曲线（兜底，非五档分钟口径）"}


def _em_sector_curves_degraded():
    """东财板块分钟曲线当前是否降级：lastgood 非「今日完整包(≥18 板块)」即视为降级/限流。
    降级包不落盘（skip-degraded+单调保护），所以 lastgood date 非今日或 <18 板块 ⇒ 东财此刻不可用。"""
    try:
        d = json.loads(_lastgood_load("sector:curves") or "{}")
    except Exception:  # noqa: BLE001
        return True
    if d.get("date") != time.strftime("%Y-%m-%d"):
        return True
    return len(d.get("sectors") or []) < 18


def _sina_tick_append_once():
    """取一次新浪 ssggzj 板块聚合快照，追加为一个累计 tick（60s 缓存去重，同刻不重复落）。"""
    snap = _sina_sector_ff_alt()
    secs = snap.get("sectors") or []
    by = {s["id"]: {"name": s.get("name"), "r0": s.get("r0_yi", 0.0)}
          for s in secs if s.get("total", 0) > 0}
    if by:
        _sina_tick_append(time.strftime("%Y-%m-%d"), time.strftime("%H:%M:%S"), by)
        sys.stderr.write("[sina-ticks] %s appended=%d 板块\n"
                         % (time.strftime("%H:%M:%S"), len(by)))


def _sina_sector_ff_loop():
    """盘中新浪累积器（2026-11-25）：东财限流时 api_sector_curves 用它画「分钟级」兜底曲线。
    仅工作日 9:25–15:05；新浪不可达静默跳过。
    双速：东财降级/限流 → 每 60s 攒一点（分钟级，喂画布 live 跟随）；东财健康 → 每 300s 预攒（低负载）。"""
    last_slow = 0.0
    while True:
        try:
            now = time.localtime()
            t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            if now.tm_wday <= 4 and 33900 <= t <= 54300:
                if _em_sector_curves_degraded():
                    _sina_tick_append_once()          # 限流期：分钟级
                elif time.time() - last_slow >= _SINA_TICK_INTERVAL:
                    last_slow = time.time()
                    _sina_tick_append_once()         # 健康期：_SINA_TICK_INTERVAL(300s) 预攒
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[sina-ticks] error: %s\n" % e)
        time.sleep(60)


# 板块资金流按日定局存档（2026-12-02 用户要求"采集过的数据存盘、不重复采集"）：
# 收盘后当日分钟数据不再变化——完整包（≥18 板块且 ≥90% 板块 240 点且 last≥14:58）建成即
# 落盘 data/sector_ff/{date}.json，此后 API 全天直读存档、零上游请求；未完整则继续 600s
# 重试（东财盘后可补截断数据）。云端 /data 同机制（实例重建会清，重建后自动重采当日）。
SECTOR_FF_DIR = _wpath("sector_ff")


def _sector_ff_merge_partial(payload):
    """按日增量合并分钟曲线（2026-12-25）：东财 push2his 限流常使单次采集在
    10:40/13:20 等处截断；把每轮重建中更长的板块曲线累积到 {date}.partial.json，
    下次重建时沿用，逐步收敛到完整 240 点，避免「后一轮比前一轮更短」的倒退。
    定局存档仍用 {date}.json，两者互不干扰。"""
    try:
        d = json.loads(payload)
    except Exception:  # noqa: BLE001
        return payload
    day = str(d.get("date") or "")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day) or day != time.strftime("%Y-%m-%d"):
        return payload
    secs = d.get("sectors") or []
    if not secs:
        return payload
    os.makedirs(SECTOR_FF_DIR, exist_ok=True)
    p = os.path.join(SECTOR_FF_DIR, day + ".partial.json")
    prev = {}
    if os.path.exists(p):
        try:
            with open(p, encoding="utf-8") as f:
                prev = json.load(f)
        except Exception:  # noqa: BLE001
            prev = {}
    # 口径切换（em_aggregate 近似 → em_direct 真实）时旧存档不可混并，整包重建
    if prev.get("caliber") != d.get("caliber"):
        prev = {}
    by_id = {s.get("id"): s for s in (prev.get("sectors") or [])}
    merged = []
    for s in secs:
        old = by_id.get(s.get("id"))
        if old:
            for k in ("points", "small", "mid", "big", "sup"):
                a, b = old.get(k) or [], s.get(k) or []
                if len(b) < len(a):
                    s[k] = a
            s["trunc"] = max(int(old.get("trunc") or 0), int(s.get("trunc") or 0))
        merged.append(s)
        by_id[s.get("id")] = s
    d["sectors"] = merged
    m = max((len(x.get("points") or []) for x in merged), default=0)
    if m:
        def _tot(ci):
            key = ("points", "small", "mid", "big", "sup")[ci]
            return [round(sum((x[key][i] if i < len(x[key]) else (x[key][-1] if x[key] else 0.0))
                              for x in merged), 3) for i in range(m)]
        d["totals"] = {"main": _tot(0), "small": _tot(1), "mid": _tot(2),
                       "big": _tot(3), "super": _tot(4)}
    out = json.dumps(d, ensure_ascii=False)
    try:
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            f.write(out)
        os.replace(p + ".tmp", p)
    except OSError:  # noqa: BLE001
        pass
    return out


def _sector_ff_finalize(payload):
    """完整定局包 → 按日存档（每日一次，条件不满足静默跳过）。
    只存「数据日期 == 本地今天」的包（昨日回放数据不定局）；文件名与读取侧一致＝本地今天。"""
    try:
        d = json.loads(payload)
    except Exception:  # noqa: BLE001
        return False
    today = time.strftime("%Y-%m-%d")
    if str(d.get("date") or "") != today:
        return False
    secs = d.get("sectors") or []
    n = len(secs)
    complete = sum(1 for s in secs if int(s.get("trunc") or 0) >= 240)
    if n < 18 or complete < max(1, int(n * 0.9)) or (d.get("last") or "") < "14:58":
        return False
    p = os.path.join(SECTOR_FF_DIR, today + ".json")
    if os.path.exists(p):
        return True
    os.makedirs(SECTOR_FF_DIR, exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        f.write(payload)
    os.replace(p + ".tmp", p)
    sys.stderr.write("[sector-ff] 定局存档 %s（%d 板块，%d 完整）\n" % (today, n, complete))
    return True


def _sector_ff_final(day):
    """读当日定局存档（不存在返回 None）。"""
    try:
        with open(os.path.join(SECTOR_FF_DIR, day + ".json"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def api_sector_curves(qs):
    def gated():
        payload = up_sector_curves()
        d = json.loads(payload)
        n = len(d.get("sectors") or [])
        # 降级包（东财限流，<18 板块）不再丢弃：标 degraded 放行供展示（曲线+「板块 n/22」标注+新浪快照共存），
        # 但经 _lastgood_save 的 degraded 检查不落盘（防覆盖完整 22 板块 lastgood）；
        # <4 的极端残包仍无展示价值 → 抛异常走 stale 回退
        if n < 4:
            raise RuntimeError("sector curves degraded: %d < 4 sectors（回退 stale）" % n)
        d["degraded"] = n < 18
        payload = _sector_ff_merge_partial(json.dumps(d, ensure_ascii=False))
        _sector_ff_finalize(payload)   # 完整定局 → 按日存档（不完整静默跳过）
        return payload
    # 当日已定局（完整包已存档）→ 直读磁盘，零上游请求（"采集过就不再重复采集"）
    fin = _sector_ff_final(time.strftime("%Y-%m-%d"))
    if fin:
        try:
            d = json.loads(fin)
            if d.get("sectors"):
                d["final"] = True
                d["expected"] = 240    # 定局包：当日已完整，截断判定基准=240
                return json.dumps(d, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            fin = None   # 存档损坏 → 回落到常规构建链路
    try:
        resp = json.loads(cached_json("sector:curves", _sector_ff_ttl(), gated))
        resp["expected"] = _sector_ff_expected()   # 截至当前应完成分钟数（午休不误报"数据不完整"）
    except Exception:  # noqa: BLE001
        # 连 lastgood 都没有（首次构建/lastgood 已清）：错误路径同样挂新浪兜底，前端显示快照表
        resp = {"ok": False, "unavailable": True}
    # 限流/降级期（stale lastgood / 板块不全 / 彻底不可用）：挂「新浪累积曲线」兜底
    # （不依赖东财限流，前端画「资金流向效果图」）。旧「alt 快照表」已废（2026-11-25）。
    # 东财健康时零成本不触发。无 tick 时用一次实时快照做种子，让兜底曲线在降级时快速成形。
    if resp.get("stale") or resp.get("unavailable") or len(resp.get("sectors") or []) < 18:
        # 中继兜底（2026-12-03）：云端 live 降级/被掐时，优先服本地推来的完整包（≥18 板块）
        rp = _relay_read("sectorffcurves")
        if rp:
            try:
                r = json.loads(rp)
                if not r.get("unavailable") and len(r.get("sectors") or []) >= 18:
                    r["src"] = "relay"
                    if "expected" not in r:
                        r["expected"] = resp.get("expected")
                    return json.dumps(r, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                pass
        sp = None
        try:
            sp = _sina_curve_payload()
            if not sp.get("ok"):
                snap = _sina_sector_ff_alt()
                secs = snap.get("sectors") or []
                by = {s["id"]: {"name": s.get("name"), "r0": s.get("r0_yi", 0.0)}
                      for s in secs if s.get("total", 0) > 0}
                if by:
                    _sina_tick_append(time.strftime("%Y-%m-%d"), time.strftime("%H:%M:%S"), by)
                sp = _sina_curve_payload()
        except Exception:  # noqa: BLE001
            sp = None
        resp["sina"] = sp
    return json.dumps(resp, ensure_ascii=False)


# ---- 集合竞价自采（2026-11-09 起）：9:20–9:25 批量快照攒每日竞价额 ----
# 口径：9:15–9:20 可撤单（数据偏虚）不采；9:20–9:25 不可撤单为真实申报段，
#       9:25:00 撮合出最终竞价额。过程拍（每 12 秒）存 data/auction_ticks.json
#       供竞价预览曲线；9:25:40 与 9:26:30 两次终值入库 data/auction_history.json。
# 自选清单 data/auction_watch.json：part4 每次查询个股时由前端自动追加，亦可手编。

DATA_DIR = os.path.join(BASE_DIR, "data")
AUCTION_HIST_PATH = _wpath("auction_history.json")
AUCTION_TICKS_PATH = _wpath("auction_ticks.json")
AUCTION_WATCH_PATH = _wpath("auction_watch.json")
AUCTION_LOCK = threading.Lock()
AUCTION_FIELDS = "f12,f13,f14,f2,f3,f18,f5,f6"   # 代码/市场/名称/匹配价/涨幅/昨收/量(手)/额(元)
# 注意：ulist 语境下量额字段是 f5/f6（与日K口径一致，已用 600519 对账）；
# stock/get 语境的 f47/f48 在 ulist 里另有含义，不能用。


def _json_load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _json_save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def auction_watch_load():
    with AUCTION_LOCK:
        return _json_load(AUCTION_WATCH_PATH, [])


def auction_poll(watch):
    """一次批量 ulist 快照 → {secid: {amt,price,pct,vol,name}}；停牌/无行情（"-"）跳过。"""
    if not watch:
        return {}
    d = json.loads(up_em_hq(",".join(watch), AUCTION_FIELDS))
    diff = (d.get("data") or {}).get("diff") or []
    if isinstance(diff, dict):
        diff = list(diff.values())
    out = {}
    for row in diff:
        try:
            secid = "%d.%s" % (int(row.get("f13")), row.get("f12"))
        except Exception:  # noqa: BLE001
            continue
        amt, price, pct = row.get("f6"), row.get("f2"), row.get("f3")
        if not isinstance(amt, (int, float)) or not isinstance(price, (int, float)):
            continue
        out[secid] = {
            "amt": amt, "price": price,
            "pct": pct if isinstance(pct, (int, float)) else 0.0,
            "vol": row.get("f5") if isinstance(row.get("f5"), (int, float)) else None,
            "name": row.get("f14") or "",
        }
    return out


def _auction_trading_day(watch):
    """交易日甄别：行情更新时间戳 f124 距今 <10 分钟＝盘中/竞价中（真实交易）。
    旧版用「日K最新bar=今天」甄别，周末会被 eastmoney 预建的当日空 bar 误判
    （2026-11-14 周六实测写入过垃圾数据，九阳股份"竞价额"21.9 亿不可能），
    故改为行情新鲜度甄别；f124 甄别失败保持旧口径（按交易日处理）。"""
    try:
        d = json.loads(up_em_hq(watch[0], "f124"))
        diff = (d.get("data") or {}).get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        upd = int((diff[0].get("f124") or 0)) if diff else 0
        return bool(upd) and (time.time() - upd) < 600
    except Exception:  # noqa: BLE001
        pass
    return True


def auction_tick(watch, day):
    """过程拍：追加本轮匹配价/竞价额到 ticks 文件。"""
    rows = auction_poll(watch)
    if not rows:
        return
    ts = time.strftime("%H:%M:%S")
    with AUCTION_LOCK:
        ticks = _json_load(AUCTION_TICKS_PATH, {})
        dayrec = ticks.setdefault(day, {})
        for secid, r in rows.items():
            dayrec.setdefault(secid, []).append([ts, r["amt"], r["price"], r["pct"]])
        _json_save(AUCTION_TICKS_PATH, ticks)


def auction_final(watch, day):
    """终值入库：9:25:40 / 9:26:30 各取一次，后者覆盖前者（连续竞价 9:30 才开始）。
    快照两次都拉不到时退回当日最后一拍：9:25:00 撮合后申报冻结、快照不再变化，
    9:20–9:25 采集段的最后一拍即竞价终值（src=tick 标记口径）。"""
    rows = auction_poll(watch)
    if not rows:
        with AUCTION_LOCK:
            ticks_day = (_json_load(AUCTION_TICKS_PATH, {}).get(day) or {})
        for secid, arr in ticks_day.items():
            if arr:
                rows[secid] = {"amt": arr[-1][1], "price": arr[-1][2], "pct": arr[-1][3],
                               "vol": None, "name": "", "ts": arr[-1][0], "src": "tick"}
        if not rows:
            return
    ts = time.strftime("%H:%M:%S")
    with AUCTION_LOCK:
        hist = _json_load(AUCTION_HIST_PATH, {})
        dayrec = hist.setdefault(day, {})
        for secid, r in rows.items():
            dayrec[secid] = {"amt": r["amt"], "price": r["price"], "pct": r["pct"],
                             "vol": r["vol"], "name": r["name"],
                             "ts": r.get("ts") or ts, "src": r.get("src") or "snap"}
        _json_save(AUCTION_HIST_PATH, hist)


def auction_scheduler():
    """每秒自检的后台采集线程：交易日 9:20:02 起每 12 秒一拍，9:25:40/9:26:30 终值。"""
    st = {"day": None, "trading": None, "next_tick": None, "finals": set()}
    while True:
        try:
            now = time.localtime()
            day = time.strftime("%Y-%m-%d", now)
            if st["day"] != day:
                st = {"day": day, "trading": None, "next_tick": None, "finals": set()}
            t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            if t < 33202 or t > 34000:      # 窗外（9:20:02–9:26:40 之外）
                time.sleep(min(20, (33202 - t) if t < 33202 else 20))
                continue
            watch = auction_watch_load()
            if not watch:
                time.sleep(20)
                continue
            if st["trading"] is None:
                st["trading"] = _auction_trading_day(watch)
                if not st["trading"]:
                    st["finals"] = {33940, 33990}   # 节假日：标记完成，整日休眠
            if not st["trading"]:
                time.sleep(300)
                continue
            if st["next_tick"] is None:
                st["next_tick"] = max(33222, (t // 12) * 12 + 12)   # ≈9:20:02 起拍
            if st["next_tick"] <= 33924 and t >= st["next_tick"]:
                while st["next_tick"] <= t:      # 错过的拍直接跳过，不补采（避免慢上游触发连环拉取）
                    st["next_tick"] += 12
                auction_tick(watch, day)
            for ft in (33940, 33990):
                if t >= ft and ft not in st["finals"]:
                    st["finals"].add(ft)
                    auction_final(watch, day)
            time.sleep(1)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[auction] %s\n" % e)
            time.sleep(5)


def api_auction_watch(qs):
    """part4 每次查询个股时前端 fire-and-forget 调用：把该股纳入每日竞价采集。"""
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    with AUCTION_LOCK:
        w = _json_load(AUCTION_WATCH_PATH, [])
        added = secid not in w
        if added:
            w.append(secid)
            _json_save(AUCTION_WATCH_PATH, w)
    return json.dumps({"ok": True, "added": added, "watch": w}, ensure_ascii=False)


_AC_MKT_CACHE = {}
_AC_MKT_CACHE_LOCK = threading.Lock()


def _ac_market_day(day):
    """读取并缓存单个全市场终值文件（mtime 校验防重复解析；只留最近 8 个交易日）。"""
    p = os.path.join(AC_MARKET_DIR, day + ".json")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    with _AC_MKT_CACHE_LOCK:
        hit = _AC_MKT_CACHE.get(day)
        if hit and hit[0] == mt:
            return hit[1]
    obj = _json_load(p, {})
    with _AC_MKT_CACHE_LOCK:
        _AC_MKT_CACHE[day] = (mt, obj)
        if len(_AC_MKT_CACHE) > 8:
            for k in sorted(_AC_MKT_CACHE.keys())[:-8]:
                _AC_MKT_CACHE.pop(k, None)
    return obj


def api_stock_auction(qs):
    """个股竞价数据（纯本地文件，不触发上游）：今日终值 + 历史（升序，最多 60 日）+ 今日过程拍。
    数据源两级：旧采集器 watchlist 精拍（auction_history/ticks）优先；
    缺失日回退 Part12 全市场终值（auction_market/{日期}.json，2026-11-16 起全市场覆盖，src=mkt）。"""
    secid = qs.get("secid", [""])[0].strip()
    if not re.match(r"^[01]\.[0-9]{6}$", secid):
        raise ValueError("bad secid")
    code = secid.split(".")[1]
    with AUCTION_LOCK:
        hist = _json_load(AUCTION_HIST_PATH, {})
        ticks = _json_load(AUCTION_TICKS_PATH, {})
    today = time.strftime("%Y-%m-%d")
    rec = (hist.get(today) or {}).get(secid)
    history, name = [], ""
    for d in sorted(hist.keys()):
        r = hist[d].get(secid)
        if r:
            r = dict(r)
            r["date"] = d
            history.append(r)
            name = r.get("name") or name
    seen = {h["date"] for h in history}
    if rec is None:
        m = _ac_market_day(today)
        r = (m or {}).get("rows", {}).get(code) if m else None
        if r:
            rec = {"amt": r.get("amt"), "price": r.get("price"), "pct": r.get("pct"),
                   "vol": r.get("vol"), "name": r.get("n") or "", "src": "mkt"}
    # 精拍缺失的历史日 → 全市场终值兜底（只补最近 10 个文件，控制解析开销）
    for d in sorted(_ac_list_market_days(), reverse=True)[:10]:
        if d in seen:
            continue
        m = _ac_market_day(d)
        r = (m or {}).get("rows", {}).get(code) if m else None
        if r:
            history.append({"amt": r.get("amt"), "price": r.get("price"), "pct": r.get("pct"),
                            "vol": r.get("vol"), "name": r.get("n") or name,
                            "date": d, "src": "mkt"})
        seen.add(d)
    history.sort(key=lambda x: x.get("date") or "")
    for h in history:
        name = h.get("name") or name
    today_ticks = (ticks.get(today) or {}).get(secid) or []
    if not today_ticks:
        today_ticks = (_ac_market_ticks_day(today) or {}).get(secid) or []
    return json.dumps({
        "ok": True, "secid": secid, "name": name,
        "today": rec,
        "history": history[-60:],
        "todayTicks": today_ticks,
    }, ensure_ascii=False)


def _ac_list_market_days():
    try:
        return [f[:-5] for f in os.listdir(AC_MARKET_DIR) if f.endswith(".json")]
    except OSError:
        return []


def _ac_market_ticks_day(day):
    with AUCTION_LOCK:
        return (_json_load(AC_MARKET_TICKS_PATH, {}).get(day) or {})


# ---- 盯盘·全市场题材监测：概念板块成分 + 实时行情（供浮层卡「上涨 X/Y 家」口径） ----
_THEME_MAP_LOCK = threading.Lock()
_THEME_MAP = {"t": 0.0, "data": {}}


def _theme_board_map():
    """概念板块 名称→BK代码 映射（clist m:90+t:3；6h 缓存，板块代码极少变动）"""
    with _THEME_MAP_LOCK:
        if _THEME_MAP["data"] and time.time() - _THEME_MAP["t"] < 21600:
            return _THEME_MAP["data"]

    q = urllib.parse.urlencode({
        "pn": "1", "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
        "fid": "f14", "fs": "m:90+t:3", "fields": "f12,f14"})
    mp = {}
    total = 1
    for pno in range(1, 12):
        qq = q.replace("pn=1", "pn=%d" % pno) if pno != 1 else q
        body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + qq,
                              "https://quote.eastmoney.com/", tries=2, timeout=8)
        d = json.loads(body.decode("utf-8", "replace"))
        data = d.get("data") or {}
        total = int(data.get("total") or 0) or len(mp)
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        for x in diff:
            if x.get("f12") and x.get("f14"):
                mp[str(x["f14"])] = str(x["f12"])
        if len(mp) >= total or not diff:
            break
    with _THEME_MAP_LOCK:
        if mp:
            _THEME_MAP["data"] = mp
            _THEME_MAP["t"] = time.time()
        return mp


def _theme_members_up(bk):
    """板块成分实时行情（clst fs=b:BKxxxx，按涨幅倒序；pz 上限 100，需翻页拉全）"""
    rows = []
    seen = set()
    total = 1
    for pno in range(1, 12):
        q = urllib.parse.urlencode({
            "pn": str(pno), "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
            "fid": "f3", "fs": "b:" + bk,
            "fields": "f12,f14,f2,f3,f6,f62"})
        body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + q,
                              "https://quote.eastmoney.com/", tries=2, timeout=8)
        d = json.loads(body.decode("utf-8", "replace"))
        data = d.get("data") or {}
        total = int(data.get("total") or 0) or len(rows)
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        for x in diff:
            c, n = x.get("f12"), x.get("f14")
            pct = x.get("f3")
            if not c or not isinstance(pct, (int, float)) or c in seen:
                continue
            seen.add(c)
            p = x.get("f2")
            amt = x.get("f6")
            rows.append({
                "c": str(c), "n": str(n or c),
                "p": p if isinstance(p, (int, float)) else None,
                "pct": round(pct, 2),
                "amt": amt if isinstance(amt, (int, float)) else 0})
        if len(rows) >= total or not diff:
            break
    rows.sort(key=lambda r: r["pct"], reverse=True)
    return rows


def api_market_theme(qs):
    """盯盘浮层：题材全市场口径。names=逗号分隔（≤3）；
    每题材返回 total/up/avg/leader/amount（成分行情 20s 缓存）。"""
    raw = (qs.get("names", [""])[0] or "").strip()
    names = [n.strip() for n in raw.split(",") if n.strip()][:3]
    if not names:
        raise ValueError("bad names")

    def build():
        mp = _theme_board_map()
        themes = []
        for nm in names:
            bk = mp.get(nm)
            if not bk:
                themes.append({"name": nm, "total": 0, "up": 0, "avg": None,
                               "leader": None, "amount": 0})
                continue
            rows = cached_json("thememb:" + bk, 20, lambda b=bk: _theme_members_up(b))
            ups = [r for r in rows if r["pct"] > 0]
            avg = (sum(r["pct"] for r in rows) / len(rows)) if rows else None
            themes.append({
                "name": nm, "total": len(rows), "up": len(ups),
                "avg": round(avg, 2) if avg is not None else None,
                "leader": rows[0] if rows else None,
                "amount": round(sum(r["amt"] for r in rows) / 1e8, 2),
            })
        return json.dumps({"ok": True, "themes": themes}, ensure_ascii=False)

    return cached_json("mkttheme:" + ",".join(names), 20, build)


def api_market_linkage(qs):
    """联动票速查：关键词 → 全市场同名/匹配票 + 实时涨幅（suggest 检索 + 批量行情）"""
    q = (qs.get("q", [""])[0] or "").strip()
    if not q:
        raise ValueError("bad q")

    def build():
        try:
            qurl = urllib.parse.urlencode(
                {"input": q, "type": "14", "count": "30", "token": SUGGEST_TOKEN})
            body = fetch_upstream(
                "https://searchapi.eastmoney.com/api/suggest/get?" + qurl,
                "https://www.eastmoney.com/", tries=3, timeout=8)
        except Exception:  # noqa: BLE001  上游偶发 502：降级空结果，不拖垮整单
            return json.dumps({"ok": True, "rows": []}, ensure_ascii=False)
        d = json.loads(body.decode("utf-8", "replace"))
        data = ((d.get("QuotationCodeTable") or {}).get("Data")) or []
        seen, codes = set(), []
        for x in data:
            c = str(x.get("Code") or "")
            if not re.match(r"^[0-9]{6}$", c) or c in seen:
                continue
            if x.get("Classify") and x.get("Classify") != "AStock":
                continue                                       # 只留 A 股（suggest 里混有基金/指数）
            seen.add(c)
            qid = str(x.get("QuoteID") or "")
            prefix = qid.split(".")[0] + "." if re.match(r"^[01]\.[0-9]{6}$", qid) \
                else ("1." if c[0] in ("6", "9") else "0.")
            codes.append({"c": c, "n": str(x.get("Name") or c), "p": prefix})
        if not codes:
            return json.dumps({"ok": True, "rows": []}, ensure_ascii=False)
        secids = ",".join(c["p"] + c["c"] for c in codes)
        bycode = {}
        try:
            hq = json.loads(up_em_hq(secids, "f12,f14,f2,f3"))
            diff = (hq.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            bycode = {str(x.get("f12") or ""): x for x in diff}
        except Exception:  # noqa: BLE001  批量行情偶发失败：保留名单，涨幅留空
            pass
        rows = []
        for c in codes:
            x = bycode.get(c["c"])
            pct = x.get("f3") if x else None
            p = x.get("f2") if x else None
            rows.append({"c": c["c"],
                         "n": str((x or {}).get("f14") or c["n"]),
                         "p": p if isinstance(p, (int, float)) else None,
                         "pct": round(pct, 2) if isinstance(pct, (int, float)) else None})
        rows.sort(key=lambda r: (r["pct"] is None, -(r["pct"] or 0)))
        return json.dumps({"ok": True, "rows": rows[:26]}, ensure_ascii=False)

    return cached_json("mktlink:" + q, 15, build)


def api_user_mxstate(qs):
    """key/调用状态（前端设置弹层展示）。本地不限额，只报今日实际调用量。"""
    u = qs.get("u", [""])[0].strip()[:64]
    total, _spent = _mx_budget_state()
    return json.dumps({"ok": True, "hasKey": bool(_user_key(u)),
                       "adminKey": bool(_mx_key()),
                       "todayCalls": total,
                       "users": len(_user_keys_load()),
                       "storeStocks": len(_mx_store_load())}, ensure_ascii=False)


# ---- Part12 · 竞价猎龙（自算版，2026-11-14） ----------------------------------------
# 参照「竞价猎龙」设计逻辑的本地化实现：全市场集合竞价终值采集 + 四策略筛选。
# 与原站（jj.wzslinker.top）的差异，诚实口径：
#   · 原站策略词为问财私有查询（服务端不下发），本模块按公开规律自算，规则常量可调；
#   · 动能＝竞价成交额；能比＝竞价额/流通市值；动比＝量比(f10)；主力净额＝9:26 快照 f62；
#   · 胜率口径与原站一致（买价=9:25 竞价价，1/3/5 日窗口内最高价>竞价价的占比），
#     样本自本模块上线日起积累（卡片同时给出原站 2026-11-13 快照的参考胜率）。
# 数据落盘：data/auction_market/{日期}.json（全市场终值）、data/auction_market_ticks.json
#           （候选池过程拍）、data/auction_picks.json（策略命中历史）。

AC_TICK_MIN_PCT = 3.0        # 过程拍候选：竞价涨幅下限（%）
AC_TICK_MAX_CANDS = 400      # 过程拍候选上限（按竞价涨幅降序截断）
AC_LIMIT_RATIO_20 = ("30", "68")   # 创业板/科创板 20% 涨停幅度（其余沪深主板 10%；北交所不覆盖）
AC_ONE_WORD_TOL = 0.0011     # 一字判定容差：竞价价 ≥ 涨停价×(1-容差)（吸收 round 误差）
AC_ONE_WORD_PCT_MAIN = 9.8   # prev 缺失时的一字兜底：主板涨停幅度随昨收在 9.81–10.06% 间浮动
                              #（0.01 取整），竞价涨幅 ≥9.8 即按封死涨停（准一字，买不进）处理
AC_ONE_WORD_PCT_3068 = 19.8  # 同上，创业板/科创板（20% 板）涨停幅度约 19.8–20.1%
AC_GRAB_MIN_PCT = 2.0        # 竞价抢筹：最低竞价涨幅（%）
AC_GRAB_MIN_AMT = 8e6        # 竞价抢筹：最低竞价额（元）
AC_DAILY_PCT_LO = 3.5        # 每日一票：竞价高开下限（%）
AC_DAILY_PCT_HI = 9.0        # 每日一票：竞价高开上限（%，排除准一字）
AC_TWO_GUN_MIN_PCT = 2.0     # 二炮：最低竞价高开（%）
AC_TWO_GUN_MAX = 2           # 二炮：命中只数
AC_W2S_MIN_PCT = 2.0         # 弱转强首板：最低竞价高开（%）
AC_W2S_MAX = 1               # 弱转强首板：命中只数
AC_ENERGY_X = 1e6            # 能比显示倍率（与原站一致）
AC_WIN_LOOKBACK = 0          # 胜率统计回看的最多命中交易日数（策略命中历史）；0=累计全部（2026-12-18 用户要样本数随天数累积），>0=最近 N 个命中日
AC_RULE_VERSION = 8          # 策略规则版本（改动口径时 +1，触发历史命中重算；v6=2026-11-19 弱转强仅沪深主板；
                            # v7=2026-11-24 一字判定 prev 缺失兜底；v8=同日 准一字(封死但 fbt>92500)排除出全部可买池）
# 原站 2026-11-13 卡片快照（胜率1/3/5日% / 幅1/3/5日%），仅作参考展示
AC_REF_STATS = {
    "one_word":  {"win": [73.4, 75.1, 76.5], "gain": [5.0, 11.9, 15.7]},
    "daily_one": {"win": [72.0, 79.2, 76.7], "gain": [4.7, 8.7, 11.5]},
    "two_guns":  {"win": [72.7, 76.8, 80.2], "gain": [4.3, 8.9, 12.5]},
    "grab":      {"win": [72.3, 73.3, 80.0], "gain": [4.5, 8.7, 11.6]},
}
AC_STRATEGIES = [
    {"id": "one_word",  "name": "一字定方向", "desc": "竞价匹配价封死涨停（一字/秒板），当日最强方向标"},
    {"id": "daily_one", "name": "每日一票",   "desc": "昨日涨停(沪深主板) × 竞价高开3.5~9% × 主力净流入最强 1 只"},
    {"id": "two_guns",  "name": "二炮",       "desc": "昨日涨停 × 竞价高开≥2% × 主力净流入最强 2 只"},
    {"id": "grab",      "name": "竞价抢筹",   "desc": "非一字 × 竞价额≥800万 × 主力净流入最强 1 只"},
    {"id": "weak_to_strong", "name": "弱转强首板", "desc": "昨日涨停系(涨停池∪炸板池弱源) × 竞价高开≥2%，主力净额最强 1 只（缺失时竞价额近似）"},
]
AC_MARKET_DIR = _wpath("auction_market")
AC_MARKET_TICKS_PATH = _wpath("auction_market_ticks.json")
AC_PICKS_PATH = _wpath("auction_picks.json")
AC_LOCK = threading.Lock()
AC_EM_FIELDS = "f12,f13,f14,f2,f3,f18,f5,f6,f10,f21,f62,f100,f124"
AC_FS_A = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"   # 沪深A股全市场（不含北交所）
AC_LAST_LIVE = {"day": "", "rows": {}, "ts": ""}   # 过程拍最后一轮（供 live 预览）


AC_CLIST_HOSTS = ("https://push2.eastmoney.com",
                  "https://1.push2.eastmoney.com",
                  "https://7.push2.eastmoney.com",
                  "https://48.push2.eastmoney.com")

# 新浪 ssggzj 全市场实时主力排行：东财限流期补 main_net 的代理源（抢筹池不再空到盘后）
AC_SINAFF_PATH = _wpath("auction_sinaff.json")
AC_SINAFF_LOCK = threading.Lock()


def _ac_sina_ff_capture(day_dash):
    """新浪 ssggzj 全市场实时主力排行（netamount−r3_net ≈ 超大+大+中单）→ main_net 代理。
    9:25:30–9:30 窗口内抓取＝纯竞价撮合值（最优）；9:30 后＝盘中累计值（兜底，ts 注记）。
    每日一次（同日再调直接读盘）；前 4 页（净流入最大段）拉失败或覆盖 <3000 只 → 判失败（宁缺勿错）。"""
    with AC_SINAFF_LOCK:
        rec = _json_load(AC_SINAFF_PATH, {})
        if rec.get("day") == day_dash and rec.get("data"):
            return rec
        out = {}
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
               "MoneyFlow.ssl_bkzj_ssggzj?page=%d&num=100&sort=netamount&asc=0&bankuai=0")
        for page in range(1, 67):
            arr = None
            for _ in range(2):
                try:
                    req = urllib.request.Request(url % page, headers={
                        "Referer": "https://finance.sina.com.cn/", "User-Agent": UA})
                    b = urllib.request.urlopen(req, timeout=10).read()
                    arr = json.loads(b.decode("utf-8", "replace"))
                    if isinstance(arr, list):
                        break
                except Exception:  # noqa: BLE001
                    time.sleep(0.5)
            if not arr:
                if page <= 4:      # 前段（净流入最大）缺失 → 排序失真，判失败
                    return None
                continue
            for x in arr:
                sym = str(x.get("symbol") or "")
                code = sym[2:] if len(sym) == 8 else ""
                if not code.isdigit():
                    continue
                try:
                    net = float(x.get("netamount") or 0)
                    r3 = float(x.get("r3_net") or 0)
                except (TypeError, ValueError):
                    continue
                out[code] = net - r3   # 主力代理＝总净流入 − 小单(散户)净 ≈ 超大+大+中单
            if len(arr) < 100:
                break
            time.sleep(0.1)
        if len(out) < 3000:
            return None
        rec = {"day": day_dash, "ts": time.strftime("%H:%M:%S"), "src": "sina-ssggzj", "data": out}
        with AC_LOCK:
            _json_save(AC_SINAFF_PATH, rec)
        return rec


def _ac_sina_ff_fill_if_needed(day_dash):
    """东财限流（竞价主力净额缺失）时用新浪主力代理回填 market 行 main_net（抢筹池不再空到盘后）。
    幂等：main_net 覆盖充分（缺失 ≤20%）则跳过；回填后重算 picks（net_src=sina-r0 注记，
    东财恢复升级 rebuild-exact 时整文件重建、自动覆盖为精确口径）。"""
    p = os.path.join(AC_MARKET_DIR, day_dash + ".json")
    with AC_LOCK:
        market = _json_load(p, {})
    rows = (market or {}).get("rows") or {}
    if not rows:
        return None
    missing = [r for r in rows.values() if r.get("main_net") is None]
    if not missing or len(missing) <= max(1, int(len(rows) * 0.2)):
        return None
    snap = _ac_sina_ff_capture(day_dash)
    if not snap:
        return "capture-fail"
    data = snap.get("data") or {}
    filled = 0
    for r in missing:
        v = data.get(r["c"])
        if isinstance(v, (int, float)):
            r["main_net"] = v
            r["net_src"] = "sina-r0"
            filled += 1
    if not filled:
        return "no-match"
    market["main_net_filled"] = "%s sina-r0@%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), snap.get("ts"))
    with AC_LOCK:
        _json_save(p, market)
    _ac_compute_picks(day_dash)
    return "fill-%d/%d" % (filled, len(missing))


def _ac_market_pull():
    """全市场 A 股快照（clist 分页）→ {code: row}。9:20–9:26 语境下
    price/pct/amt 即竞价虚拟撮合值（9:25:00 撮合后为终值）。
    54 页按页号分流到 4 个镜像主机，避免单主机突发触发东财软封禁。"""
    rows = {}
    for pn in range(1, 80):
        host = AC_CLIST_HOSTS[(pn - 1) % len(AC_CLIST_HOSTS)]
        q = urllib.parse.urlencode({
            "pn": str(pn), "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
            "fid": "f12", "ut": EM_UT_CLIST, "fs": AC_FS_A, "fields": AC_EM_FIELDS,
        })
        try:
            body = fetch_upstream(host + "/api/qt/clist/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            continue
        data = d.get("data") or {}
        diff = data.get("diff") or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        for x in diff:
            c = str(x.get("f12") or "")
            if len(c) != 6 or not c.isdigit():
                continue
            n = str(x.get("f14") or "")
            price, pct, prev, amt = x.get("f2"), x.get("f3"), x.get("f18"), x.get("f6")
            if not isinstance(price, (int, float)) or not isinstance(amt, (int, float)):
                continue    # 停牌/无行情
            rows[c] = {
                "c": c, "mkt": int(x.get("f13") or 0), "n": n,
                "price": price, "pct": pct if isinstance(pct, (int, float)) else 0.0,
                "prev": prev if isinstance(prev, (int, float)) else None,
                "amt": amt,
                "vol": x.get("f5") if isinstance(x.get("f5"), (int, float)) else None,
                "qty": x.get("f10") if isinstance(x.get("f10"), (int, float)) else None,
                "float_mv": x.get("f21") if isinstance(x.get("f21"), (int, float)) else None,
                "main_net": x.get("f62") if isinstance(x.get("f62"), (int, float)) else None,
                "theme": str(x.get("f100") or ""),
                "upd": int(x.get("f124") or 0) if isinstance(x.get("f124"), (int, float)) else 0,
            }
        if len(rows) >= int(data.get("total") or 0) or not diff:
            break
        time.sleep(0.1)
    return rows


def _ac_is_trading_day():
    """用上证指数日K甄别今天是否交易日（甄别失败按交易日处理）。"""
    try:
        kd = json.loads(up_em_kline_daily("1.000001", 3))
        kl = (kd.get("data") or {}).get("klines") or []
        return bool(kl) and kl[-1].split(",")[0] == time.strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return True


def _ac_prev_trade_date(day_dash):
    """上证指数日K → day_dash 的前一交易日（YYYY-MM-DD）；甄别失败返回 None。
    东财日K被限流时回退新浪日K（2026-11-16：push2his 软封禁窗口内原实现恒返回 None）。
    2026-11-17 修复：窗口扩到 40 日（覆盖历史回补）；day_dash 不在窗口内时不再回退
    kl[-1]（那是「今天」，会把历史日的昨日涨停池错配成最近一天的池 → 二炮/每日一票清空）。"""
    kl = []
    try:
        kd = json.loads(up_em_kline_daily("1.000001", 40))
        kl = [x.split(",")[0] for x in (kd.get("data") or {}).get("klines") or []]
    except Exception:  # noqa: BLE001
        kl = []
    if day_dash not in kl:
        try:
            skl = [str(r.get("day"))[:10] for r in up_sina_kline_rows("sh000001", 240, 40)]
            if day_dash in skl or len(skl) > len(kl):
                kl = skl
        except Exception:  # noqa: BLE001
            pass
    if day_dash in kl:
        i = kl.index(day_dash)
        return kl[i - 1] if i > 0 else None
    if day_dash > (kl[-1] if kl else ""):
        return kl[-1] if kl else None      # 未来日期 → 用最近已知交易日
    return None                             # 早于窗口 → 宁可 None（池候选降级）也不错配


def _ac_zt_pool_norm(day_dash):
    """昨日涨停池（push2ex）→ {code: {"lbc": 连板数, "hy": 行业, "name": 名称}}；当日落盘缓存。"""
    day8 = day_dash.replace("-", "")
    cache_p = _wpath("auction_zt_%s.json" % day8)
    rec = _json_load(cache_p, None)
    if rec is not None:
        return rec
    try:
        pool = _zt_fetch("ZT", day8)
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for x in pool:
        c = str(x.get("c") or "")
        if len(c) == 6:
            out[c] = {"lbc": int(x.get("lbc") or 1), "hy": str(x.get("hybk") or ""),
                      "name": str(x.get("n") or "")}
    if out:
        _json_save(cache_p, out)
    return out


def _ac_limit_price(prev, c):
    if c[:2] in AC_LIMIT_RATIO_20:
        ratio = 0.20
    else:
        ratio = 0.10
    return round(prev * (1 + ratio) + 1e-9, 2)


def _ac_is_one_word(r):
    """一字/秒板：竞价价封死在涨停价（含 round 误差容差）。
    prev 缺失（实时采集 f18 偶发为 None / 回补中间态）→ 退化为按板块涨停幅度判
    竞价涨幅，避免封死涨停的行漏进可买池（11-24：抢筹命中工业富联 10.0%、
    二炮命中克来机电 10.02%，均买不进——prev 缺失时一字判定失效所致）。"""
    prev, price, c = r.get("prev"), r.get("price"), r["c"]
    if isinstance(prev, (int, float)) and prev > 0:
        return price >= _ac_limit_price(prev, c) * (1 - AC_ONE_WORD_TOL)
    pct = r.get("pct")
    if not isinstance(pct, (int, float)):
        return False
    return pct >= (AC_ONE_WORD_PCT_3068 if c[:2] in AC_LIMIT_RATIO_20 else AC_ONE_WORD_PCT_MAIN)


def _ac_ok_stock(r):
    n = str(r.get("n") or "").upper()
    return "ST" not in n and "退" not in n


def _ac_energy(r):
    """能比 = 竞价额 / 流通市值（×AC_ENERGY_X 显示）；竞价额或流通市值缺失返回 None。"""
    fm = r.get("float_mv")
    amt = r.get("amt")
    if (isinstance(fm, (int, float)) and fm > 0
            and isinstance(amt, (int, float)) and amt > 0):
        return amt / fm * AC_ENERGY_X
    return None


def _ac_theme_lookup(codes, day_dash):
    """行业/题材兜底：按目标日及近 14 交易日 涨停池(ZT)∪炸板池(ZB) 的 hybk 合并（push2ex，
    不受 push2 限流影响），补 _ac_compute_picks 里「来自炸板/全市场高开、market 行 theme 为空」
    的选中票（2026-12-22 双林 300100/兆威 003021 即前日炸板源、theme 空）。找不到保持缺失，不臆造。"""
    codes = [c for c in dict.fromkeys(codes) if _sc_ok_code(c)]
    if not codes:
        return {}
    import datetime as _dt
    need = set(codes)
    out = {}
    day8 = day_dash.replace("-", "")
    base = _dt.date.today()
    days = []
    for off in (0, 1, 2, 3):   # 目标日及前 3 天优先（炸板/涨停命中最快）
        days.append(time.strftime("%Y%m%d",
                  (_dt.datetime.strptime(day8, "%Y%m%d") - _dt.timedelta(days=off)).timetuple()))
    for w in range(0, 20):      # 再补近 14 交易日（跳周末），覆盖「近两周涨停过」的票
        d = base - _dt.timedelta(days=w)
        if d.weekday() >= 5:
            continue
        days.append(time.strftime("%Y%m%d", d.timetuple()))
    seen = set()
    for d8 in days:
        if d8 in seen:
            continue
        seen.add(d8)
        for kind in ("ZB", "ZT"):
            try:
                pool = _zt_fetch(kind, d8)
            except Exception:  # noqa: BLE001
                continue
            for x in pool:
                c = str(x.get("c") or "")
                hyv = str(x.get("hybk") or "")
                if c in need and hyv and c not in out:
                    out[c] = hyv
            if not (need - set(out)):
                return out
    return out


def _ac_compute_picks(day_dash):
    """四策略筛选（规则常量见区头注释）→ 落盘 auction_picks.json。"""
    with AC_LOCK:
        market = _json_load(os.path.join(AC_MARKET_DIR, day_dash + ".json"), {})
    rows = market.get("rows") or {}
    if not rows:
        return
    prev = _ac_prev_trade_date(day_dash)
    zt = _ac_zt_pool_norm(prev) if prev else {}
    zb_prev = _ac_zb_pool_norm(prev) if prev else {}   # 昨日炸板池＝弱转强首板的「弱」源
    zt_all = {**zt, **zb_prev}                          # 昨日涨停系全集（涨停∪炸板）＝弱转强弱源
    # 当日涨停池∪炸板池（首封时间）：一字定方向用它区分「竞价撮合封板(fbt<=92500)」与
    # 「开盘后秒板(fbt>92500)」——原站口径实测只收前者（2026-11-13 好当家 fbt=92502 被排除，
    # 天安新材 ZB 池 fbt=92501 同样被排除；泰嘉 ZB fbt=92500 竞价封板后炸板则保留）。
    fbt_today = {}
    for kind in ("ZT", "ZB"):
        try:
            for x in _zt_fetch(kind, day_dash.replace("-", "")):
                c = str(x.get("c") or "")
                if len(c) == 6:
                    try:
                        fbt_today[c] = int(x.get("fbt") or 0)
                    except Exception:  # noqa: BLE001
                        fbt_today[c] = 0
        except Exception:  # noqa: BLE001
            pass
    one_word, grab, daily, guns, w2s = [], [], [], [], []
    notes = {}
    for r in rows.values():
        amt = r.get("amt")
        if not _ac_ok_stock(r) or (isinstance(amt, (int, float)) and amt <= 0):
            continue
        raw_ow = _ac_is_one_word(r)
        # 一字卡片口径（2026-12-16 放宽，用户拍板）：竞价封死涨停 且（不在当日涨停池 或 首封时间 <= 9:25:01）。
        # 收东财判为「一字板」的准一字（fbt=92501，如首开/千里）；只剔 fbt>9:25:01 的真·开盘后秒板。
        # （原 11-24 严格口径 fbt<=92500 会把东财一字板 fbt=92501 误剔，导致一字卡常空。）
        ow = raw_ow
        if ow and r["c"] in fbt_today and fbt_today[r["c"]] > 92501:
            ow = False
        pct = r["pct"]
        main_net = r.get("main_net")
        if ow:
            one_word.append(r)
            continue    # 一字板不参与其余三池（买不进）
        if raw_ow:
            # 竞价封死涨停但首封时间 >9:25:01（开盘后秒板）→ 买不进，
            # 排除出全部可买池（11-23 中京电子、11-24 工业富联/克来机电 曾因此漏进 抢筹/二炮/弱转强）。
            continue
        # 竞价抢筹：非一字 × 竞价额门槛 × 主力净流入为正，按主力净额降序
        if (isinstance(main_net, (int, float)) and main_net > 0
                and pct >= AC_GRAB_MIN_PCT
                and isinstance(amt, (int, float)) and amt >= AC_GRAB_MIN_AMT):
            grab.append(r)
        # 弱转强首板：昨日涨停系（涨停池∪炸板池＝弱源）× 竞价高开≥2% × 沪深主板（剔除创业板/科创板），
        # 按主力净额降序（缺失时竞价额近似）
        if (r["c"] in zt_all and r["c"][:2] in ("60", "00") and not ow
                and pct >= AC_W2S_MIN_PCT):
            w2s.append(r)
        # 每日一票 / 二炮：昨日涨停（沪深主板）× 竞价高开 × 非一字，按主力净额降序
        if r["c"] in zt and r["c"][:2] in ("60", "00") and not ow:
            r2 = dict(r)
            r2["lbc"] = zt[r["c"]].get("lbc")
            if AC_DAILY_PCT_LO <= pct <= AC_DAILY_PCT_HI:
                daily.append(r2)
            if pct >= AC_TWO_GUN_MIN_PCT:
                guns.append(r2)

    def _mnet(r):
        v = r.get("main_net")
        return v if isinstance(v, (int, float)) else -1e18

    def _sort_pool(rows_):
        """池内排序：主力净额优先；东财限流期间用新浪近似（全日 lscjfb / 实时 ssggzj 代理，标注口径）；
        缺失时竞价额 → 竞价涨幅降序近似，并回传口径注记（写入当日 picks note）。"""
        if not rows_:
            return [], ""
        if any(isinstance(r.get("main_net"), (int, float)) for r in rows_):
            if all(r.get("net_src") in ("em-min", None)
                   for r in rows_ if isinstance(r.get("main_net"), (int, float))):
                return sorted(rows_, key=_mnet, reverse=True), ""
            return sorted(rows_, key=_mnet, reverse=True), \
                "主力净额为新浪近似口径（全日或实时超大单代理，东财竞价口径恢复后自动重排）"
        if any(isinstance(r.get("amt"), (int, float)) and r["amt"] for r in rows_):
            return sorted(rows_, key=lambda x: (x.get("amt") if isinstance(x.get("amt"), (int, float)) else -1e18), reverse=True), \
                "主力净额缺失（东财限流），按竞价额降序近似"
        return sorted(rows_, key=lambda x: x.get("pct") or 0.0, reverse=True), \
            "主力净额与竞价额缺失（东财限流），按竞价涨幅降序近似"

    def rank(rows_):
        out = []
        for i, r in enumerate(rows_):
            if r.get("float_mv") is None:
                r["float_mv"] = _ac_float_mv(r["c"], day_dash, r.get("price"), {})
            en = _ac_energy(r)
            out.append({
                "c": r["c"], "n": r["n"],
                "secid": "%d.%s" % (r.get("mkt") or (1 if r["c"][0] == "6" else 0), r["c"]),
                "theme": r.get("theme") or "", "a_pct": r["pct"], "price": r["price"],
                "amt": r["amt"], "qty": r.get("qty"),
                "energy": round(en, 1) if en is not None else None,
                "main_net": r.get("main_net"), "float_mv": r.get("float_mv"),
                "rank": i + 1, "lbc": r.get("lbc"),
                "c_pct": r.get("c_pct"), "bar": r.get("bar"), "net_src": r.get("net_src"),
            })
        return out

    picks = {
        "one_word": rank(sorted(one_word, key=lambda x: -x["pct"])),
    }
    for sid, pool, cap in (("grab", grab, 1), ("daily_one", daily, 1),
                            ("two_guns", guns, AC_TWO_GUN_MAX),
                            ("weak_to_strong", w2s, AC_W2S_MAX)):
        srt, note = _sort_pool(pool)
        picks[sid] = rank(srt)[:cap]
        if note:
            notes[sid] = note
    # 抢筹池空因主力净额整体缺失（东财限流期 9:26 快照未采到、新浪全日口径盘后才出）
    # → 加注记避免卡片无声留白（11-25 用户首问"抢筹是确定没有吗"）；回填后重算自动消失
    if not picks.get("grab") and not any(
            isinstance(r.get("main_net"), (int, float)) for r in rows.values()):
        notes["grab"] = "主力净额未回填（东财限流），抢筹池暂空；东财恢复或盘后新浪回填后自动出命中"
    # 题材兜底：来自炸板/全市场高开（market 行 theme 空）的选中票，按近 14 交易日 涨停∪炸板池
    # hybk（push2ex 不受 push2 限流）补行业，避免卡片「题材」列对非涨停源选中票留空（幂等：只补空）
    _tmis = [it["c"] for lst in picks.values() for it in lst if not it.get("theme")]
    if _tmis:
        _tl = _ac_theme_lookup(_tmis, day_dash)
        for lst in picks.values():
            for it in lst:
                if not it.get("theme") and _tl.get(it["c"]):
                    it["theme"] = _tl[it["c"]]
    with AC_LOCK:
        allp = _json_load(AC_PICKS_PATH, {})
        rec = allp.get(day_dash) or {}
        rec.update({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "picks": picks,
                    "notes": notes, "rv": AC_RULE_VERSION})
        allp[day_dash] = rec
        _json_save(AC_PICKS_PATH, allp)


# 竞价回补：东财 9:26 全市场竞价采集被限流（ulist/clist 软封禁）时，用
# 「新浪日K（开盘价/昨收/量）+ 涨停池（push2ex，不受限流）」重建当日竞价快照与四策略命中。
# 价格类策略（一字/每日一票/二炮）可精确重建；竞价抢筹需竞价额+主力净额，无法重建 → 该池留空并注记。
AC_BACKFILL = {"done": set()}

NETFLOW_SCHED = {"sync_day": "", "rb_day": "", "rb_try": 0.0}


def _run_tool(name, timeout=1800):
    """跑 tools/ 下的维护脚本（子进程 -I 隔离），输出追加到 data/netflow_sync.log。"""
    py = sys.executable or "python"
    try:
        p = subprocess.run([py, "-I", os.path.join(BASE_DIR, "tools", name)],
                           cwd=BASE_DIR, capture_output=True, timeout=timeout)
        out = (p.stdout or b"").decode("utf-8", "replace")[-2000:]
        err = (p.stderr or b"").decode("utf-8", "replace")[-800:]
        rc = p.returncode
    except Exception as e:  # noqa: BLE001
        out, err, rc = "", str(e)[:300], -1
    try:
        with open(_wpath("netflow_sync.log"), "a", encoding="utf-8") as f:
            f.write("[%s] %s rc=%s\n%s%s\n" % (time.strftime("%m-%d %H:%M:%S"), name, rc, out, err))
    except Exception:  # noqa: BLE001
        pass
    return rc == 0


def netflow_scheduler():
    """放量对比数据层每日自动维护：
    08:55 原站同步（data/origin_url.txt 配置后生效，恢复申赎口径净流入）；
    交易日 9:25–17:00 每 20 分钟自建回补（东财日K amount/idx + 新浪分钟 cumdays 基准），
    当日成功即停（东财限流窗口波动，深夜深封不跑）。"""
    while True:
        try:
            now = time.localtime()
            day = time.strftime("%Y-%m-%d", now)
            t = now.tm_hour * 100 + now.tm_min
            if now.tm_wday <= 4 and 853 <= t <= 900 and NETFLOW_SCHED["sync_day"] != day:
                if os.path.isfile(_wpath("origin_url.txt")):
                    if _run_tool("sync_origin.py"):
                        NETFLOW_SCHED["sync_day"] = day
                else:
                    NETFLOW_SCHED["sync_day"] = day       # 未配置原站则当天不再尝试
            if (now.tm_wday <= 4 and 925 <= t <= 1700 and NETFLOW_SCHED["rb_day"] != day
                    and time.time() - NETFLOW_SCHED["rb_try"] >= 1200):
                # 交易日 9:25–17:00 每 20 分钟自建回补一次直到成功（东财限流窗口波动，
                # 夜间深封不跑；当日成功后 rb_day=day 停止，日志见 data/netflow_sync.log）
                NETFLOW_SCHED["rb_try"] = time.time()
                if _run_tool("rebuild_netflow.py"):
                    NETFLOW_SCHED["rb_day"] = day
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


# ============ Part13 两融资金（日度采集与存档） ============
# 源：东财 datacenter RPTA_WEB_RZRQ_GGMX（两融个股明细，日度全量快照约 4493 只两融标的，
# 与 RPT_DATA_BLOCKTRADE 同走 datacenter-web 通道，不受 push2 限流池影响）。
# 交易所盘后 ~15:30–16:30 公布 T 日数据，东财可能滞后 1–2 日 → 采集逻辑＝「拉最新可用日、
# 未落盘则重试」；scheduler 成功归档当日最新日即幂等停摆（_margin_fetch_day 已存在零请求）。
# 存档：data/margin/{YYYY-MM-DD}.json（全市场聚合+Top20 异动，约 4KB/日）；
# 云端出口连不上东财 → 本机 relay_pusher 经 datatransfer 白名单同步近 MARGIN_RELAY_DAYS 日。
MARGIN_DIR = _wpath("margin")
MARGIN_TABLE = "RPTA_WEB_RZRQ_GGMX"
MARGIN_BACKFILL_DAYS = 60
MARGIN_RELAY_DAYS = 30
MARGIN_FIELDS = ("RZYE", "RQYL", "RQYE", "RZRQYE", "RZMRE", "RQMCL")
# 注：RZRQYECZ 字段实测语义不可靠（2026-12-10：部分个股为稳定负值、与余额/日增减量纲均不符），
# 不用它；净变化一律由相邻两日余额差推（API 层算曲线 delta，Top20 用当日+前日逐股 join）。
MARGIN_LOCK = threading.Lock()
MARGIN_SCHED = {"last_try": 0.0, "gap_try": 0.0, "backfilled": False}


def _mf(v):
    """东财数值字段可能为 int/float/str/None，统一转 float（失败 0.0）。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _margin_mkt_key(m):
    m = str(m or "")
    if "沪" in m:
        return "沪"
    if "深" in m:
        return "深"
    if "北" in m:
        return "北"
    return "其他"


def _margin_pages(filter_expr, sort_col, size, page, tries=5):
    """取一页 GGMX（带 JSON 校验）：东财偶发 200+截断响应体（2026-12-10 实测 257KB 处断，
    软限流窗口可持续数十秒），解析失败按 [2,5,10,20,30]s 退避重试（最多 tries 次）。
    全败返回 (None, [])，调用方判 False 当日放弃（下周期幂等重来，不落脏档）。"""
    backoff = (2.0, 5.0, 10.0, 20.0, 30.0)
    n = min(tries, len(backoff))
    for i in range(n):
        try:
            obj = json.loads(up_datacenter_report(MARGIN_TABLE, filter_expr, sort_col, size, page=page))
            if not obj.get("success"):
                print("[margin] 东财报表错误 p%d: %s" % (page, str(obj.get("message"))[:120]),
                      file=sys.stderr)
                return None, []
            return obj, ((obj.get("result") or {}).get("data") or [])
        except Exception:  # noqa: BLE001
            if i < n - 1:
                time.sleep(backoff[i])
    print("[margin] 第 %d 页重试仍失败（截断响应/软限流窗口）" % page, file=sys.stderr)
    return None, []


def _margin_latest_date():
    """东财 GGMX 最新可用快照日（无 filter、DATE 降序首页 rows[0].DATE）→ 'YYYY-MM-DD'；失败返回 ''。"""
    _, rows = _margin_pages("", "DATE", 500, 1, tries=2)
    return str(rows[0].get("DATE") or "")[:10] if rows else ""


def _margin_fetch_all(date_dash):
    """拉某日 GGMX 全量 → (rows, count)；瞬态失败（页重试耗尽）→ (None, None)；源端无该日 → ([], 0)。"""
    rows, count, page = [], None, 1
    while True:
        obj, pg = _margin_pages("(DATE='%s')" % date_dash, "SCODE", 500, page)
        if obj is None:
            return None, None
        if count is None:
            count = int((obj.get("result") or {}).get("count") or 0)
        if not pg:
            break
        rows.extend(pg)
        if len(rows) >= count or len(pg) < 500:
            break
        page += 1
        time.sleep(0.3)
    return rows, count


def _margin_fetch_day(date_dash, force=False):
    """Part13 归档：当日全量（~10 页）聚合成全市场合计+沪/深/北分列；再拉前一交易日全量
    （~10 页）逐股 join 算 Top20 异动（|当日余额−前日余额|）；前日不可得（源缺口/瞬态失败/
    超 _ac_prev_trade_date 40 日窗口）则 Top20 退化为余额序（topBasis='level'）。
    幂等：文件已存在且非 force → True（零上游请求）。成功/已存在 True，失败 False（不落盘）。"""
    with MARGIN_LOCK:
        if os.path.isfile(os.path.join(MARGIN_DIR, date_dash + ".json")) and not force:
            return True
    rows, count = _margin_fetch_all(date_dash)
    if rows is None:
        return False                      # 瞬态失败 → 下周期重来
    if not rows:
        return False                      # 当日数据未发布/源端无该日，等下周期
    totals = {k: 0.0 for k in MARGIN_FIELDS}
    by_mkt = {}
    items = []
    for r in rows:
        agg = by_mkt.setdefault(_margin_mkt_key(r.get("MARKET")),
                                {k: 0.0 for k in ("RZRQYE", "RZYE", "RQYE")})
        for k in MARGIN_FIELDS:
            fv = _mf(r.get(k))
            totals[k] += fv
            if k in agg:
                agg[k] += fv
        items.append({"secid": str(r.get("SECUCODE") or ""), "code": str(r.get("SCODE") or ""),
                     "name": str(r.get("SECNAME") or ""), "rzrq": _mf(r.get("RZRQYE"))})
    prev_map, top_basis, prev_d, rec_warn = None, "level", "", False
    try:
        prev_d = _ac_prev_trade_date(date_dash) or ""
    except Exception:  # noqa: BLE001
        prev_d = ""
    if prev_d:
        pr = _margin_fetch_all(prev_d)
        if pr[0]:
            prev_map = {}
            for r in pr[0]:
                c = str(r.get("SCODE") or "")
                if c:
                    prev_map[c] = _mf(r.get("RZRQYE"))
            top_basis = "chg"
        time.sleep(0.5)
    top = []
    if prev_map:
        psum = sum(prev_map.values())
        for x in items:
            p0 = prev_map.get(x["code"])
            x["dlt"] = None if p0 is None else x["rzrq"] - p0   # 无前日＝当日新纳入标的，无日增
        ranked = [x for x in items if x.get("dlt") is not None]
        ranked.sort(key=lambda x: abs(x["dlt"]), reverse=True)
        top = ranked[:20]
        if psum > 0:
            # 自检：两日全市场总余额一天内不该偏 50%（拒脏）；15–50% 落盘打 warn（新增标的漂移）
            ratio = abs(totals["RZRQYE"] - psum) / psum
            if ratio > 0.5:
                print("[margin] %s 自检不过：两日总余额偏 %.1f%%，拒写" %
                      (date_dash, ratio * 100), file=sys.stderr)
                return False
            rec_warn = ratio > 0.15
    else:
        for x in items:
            x["dlt"] = None
        top = sorted(items, key=lambda x: x["rzrq"], reverse=True)[:20]
    rec = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "date": date_dash,
        "src": "em-" + MARGIN_TABLE,
        "count": len(rows),
        "total": {k: round(v) for k, v in totals.items()},
        "markets": by_mkt,
        "topBasis": top_basis,
        "prevDate": prev_d,
        "top": [{"secid": x["secid"], "code": x["code"], "name": x["name"],
                 "rzrq": round(x["rzrq"]),
                 "dlt": None if x.get("dlt") is None else round(x["dlt"])}
                for x in top],
    }
    if rec_warn:
        rec["selfcheck"] = "warn"
    with MARGIN_LOCK:
        os.makedirs(MARGIN_DIR, exist_ok=True)
        fp = os.path.join(MARGIN_DIR, date_dash + ".json")
        if os.path.isfile(fp) and not force:
            return True
        _json_save(fp, rec)
    print("[margin] %s 已归档：%d 只，两融余额 %.1f 亿元（Top20 %s 口径）" %
          (date_dash, len(rows), totals["RZRQYE"] / 1e8,
           "异动" if top_basis == "chg" else "余额"), file=sys.stderr)
    return True


def _margin_backfill():
    """首启回补近 MARGIN_BACKFILL_DAYS 交易日（幂等跳已存档日；~20 页/日（当日+前日 join），
    页间 0.3s，全程约 30 分钟；日级失败等 5s 冷却再下一日。
    交易日清单走 _ac_recent_trade_days（新浪日K）；今日数据未发布则该日失败，由 scheduler 白天补；
    瞬态限流失败的日子下次服务启动自动重试（幂等）。"""
    days = _ac_recent_trade_days(MARGIN_BACKFILL_DAYS)
    if not days:
        return
    ok = 0
    for d in sorted(set(days)):
        if _margin_fetch_day(d):
            ok += 1
            time.sleep(1.0)
        else:
            time.sleep(5.0)               # 瞬态限流/截断窗口冷却后再试下一日
    print("[margin] 回补完成：%d/%d 日" % (ok, len(days)), file=sys.stderr)


def margin_scheduler():
    """Part13 两融日采集：
    ① 首启回补 60 交易日；
    ② 交易日 15:00–23:59 每 10 分钟取「东财最新可用日」归档（幂等：已存档零请求；
       T 日数据 15:30–16:30 才发布，发布前最新日=T-1 已存档、自然空转，发布后自动补 T 日）；
    ③ 交易日 9:00–15:00 每 2 小时检查近 8 交易日的缺档日（东财漏存后源端补上的情形），
       每轮最多补 2 日，控制请求量。"""
    while True:
        try:
            now = time.localtime()
            if not MARGIN_SCHED["backfilled"]:
                _margin_backfill()
                MARGIN_SCHED["backfilled"] = True
            t = now.tm_hour * 100 + now.tm_min
            if (now.tm_wday <= 4 and 1500 <= t <= 2359
                    and time.time() - MARGIN_SCHED["last_try"] >= 600):
                MARGIN_SCHED["last_try"] = time.time()
                latest = _margin_latest_date()
                if latest:
                    _margin_fetch_day(latest)
            if (now.tm_wday <= 4 and 900 <= t <= 1500
                    and time.time() - MARGIN_SCHED["gap_try"] >= 7200):
                MARGIN_SCHED["gap_try"] = time.time()
                filled = 0
                for d in _ac_recent_trade_days(8):
                    if os.path.isfile(os.path.join(MARGIN_DIR, d + ".json")):
                        continue
                    if _margin_fetch_day(d):
                        filled += 1
                    if filled >= 2:
                        break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(60)


def api_margin_daily(qs):
    """Part13 两融日度：只读 data/margin/ 存档（本机 margin_scheduler 盘后归档；云端靠 datatransfer
    同步近 MARGIN_RELAY_DAYS 日到 /data/margin），零上游请求。金额统一亿元。
    days: 默认 60，上限 250。
    delta＝相邻两档余额差（仅当两档间隔为单个交易日/跨周末，即日历差 1 或 3 天，否则置 null，
    避免把缺档多日变化当单日净变化）；mktdelta 同规则。topBasis: 'chg'=Top20 为日异动序、
    'level'=前日不可得退化为余额序（dlt 为 null）。"""
    try:
        days = int((qs.get("days") or ["60"])[0])
    except (TypeError, ValueError):
        days = 60
    days = max(5, min(days, 250))
    if not os.path.isdir(MARGIN_DIR):
        return json.dumps({"ok": False,
                           "reason": "两融存档未建立，调度器采集中（首启回补 60 日约 30 分钟）"},
                          ensure_ascii=False)
    import datetime as _dtm
    # 必须按日期排序：os.listdir 顺序不定（实测云端 30 文件乱序 → 序列/latest 错乱）
    files = sorted(f[:10] for f in os.listdir(MARGIN_DIR) if f.endswith(".json"))[-days:]

    def _dd(a, b):
        return (_dtm.datetime.strptime(a, "%Y-%m-%d")
                - _dtm.datetime.strptime(b, "%Y-%m-%d")).days

    dates, rzrq, rz, rq, delta, buy = [], [], [], [], [], []
    last_rec = prev_rec = None
    for fn in files:
        rec = _json_load(os.path.join(MARGIN_DIR, fn + ".json"), None)
        dates.append(fn)
        if not rec:
            rzrq.append(None)
            rz.append(None)
            rq.append(None)
            delta.append(None)
            buy.append(None)
            continue
        prev_rec, last_rec = last_rec, rec
        t = rec.get("total") or {}
        rzrq.append(round(_mf(t.get("RZRQYE")) / 1e8, 1))
        rz.append(round(_mf(t.get("RZYE")) / 1e8, 1))
        rq.append(round(_mf(t.get("RQYE")) / 1e8, 1))
        buy.append(round(_mf(t.get("RZMRE")) / 1e8, 1))
        pt = (prev_rec.get("total") or {}) if prev_rec else {}
        if pt.get("RZRQYE") is not None and _dd(fn, prev_rec["date"]) in (1, 3):
            delta.append(round((_mf(t.get("RZRQYE")) - _mf(pt.get("RZRQYE"))) / 1e8, 1))
        else:
            delta.append(None)              # 首点/缺档跨多日：不当单日净变化展示
    top, mkt, mkt_delta, basis = [], {}, {}, "level"
    if last_rec:
        basis = last_rec.get("topBasis") or "level"
        for x in last_rec.get("top") or []:
            top.append({"secid": x.get("secid"), "code": x.get("code"), "name": x.get("name"),
                       "rzrq": round(_mf(x.get("rzrq")) / 1e8, 1),
                       "dlt": None if x.get("dlt") is None else round(_mf(x.get("dlt")) / 1e8, 1)})
        for k, v in (last_rec.get("markets") or {}).items():
            mkt[k] = {kk: round(_mf(vv) / 1e8, 1) for kk, vv in v.items()}
    if prev_rec and last_rec and _dd(last_rec["date"], prev_rec["date"]) in (1, 3):
        pm = prev_rec.get("markets") or {}
        for k, v in (last_rec.get("markets") or {}).items():
            pv = (pm.get(k) or {}).get("RZRQYE")
            mkt_delta[k] = (None if pv is None
                            else round((_mf(v.get("RZRQYE")) - _mf(pv)) / 1e8, 1))
    i = len(delta) - 1
    while i >= 0 and delta[i] is None:
        i -= 1
    out = {
        "ok": True,
        "src": "em-" + MARGIN_TABLE,
        "latest": files[-1] if files else "",
        "count": len(files),
        "dates": dates, "rzrq": rzrq, "rz": rz, "rq": rq,
        "delta": delta, "buy": buy,
        "lastDelta": delta[i] if i >= 0 else None,
        "lastDeltaDate": dates[i] if i >= 0 else "",
        "top": top, "topBasis": basis, "markets": mkt, "mktdelta": mkt_delta,
        "selfcheck": (last_rec or {}).get("selfcheck", ""),
    }
    return json.dumps(out, ensure_ascii=False)


def _ac_backfill_market(day_dash):
    """重建当日 market（新浪日K 开盘口径）+ 计算 picks。返回落库行数（0=失败/非交易日）。"""
    prev = _ac_prev_trade_date(day_dash)
    tmap = _ac_zt_pool_norm(day_dash)
    pmap = _ac_zt_pool_norm(prev) if prev else {}
    cands = set(tmap) | set(pmap)
    if not cands:
        return 0
    rows = {}

    def one(c):
        try:
            kl = [k for k in up_sina_kline_rows(_sina_sym(c), 240, 2)
                  if k.get("close") is not None]
        except Exception:  # noqa: BLE001
            return
        if len(kl) < 2 or str(kl[-1].get("day"))[:10] != day_dash:
            return
        try:
            op, pc, cl = float(kl[-1]["open"]), float(kl[-2]["close"]), float(kl[-1]["close"])
        except Exception:  # noqa: BLE001
            return
        if pc <= 0 or op <= 0:
            return
        mkt = 1 if c[0] in "69" else 0
        nm = (tmap.get(c) or pmap.get(c) or {}).get("name") or c
        hy = (tmap.get(c) or pmap.get(c) or {}).get("hy") or ""
        vol = int(kl[-1].get("volume") or 0)
        rows["%d.%s" % (mkt, c)] = {
            "c": c, "mkt": mkt, "n": nm, "theme": hy,
            "price": round(op, 2), "prev": round(pc, 2),
            "pct": round((op / pc - 1) * 100, 2),
            "amt": round(vol * cl, 0), "qty": vol,
            "main_net": None, "float_mv": None, "src": "sina-backfill",
        }

    list(KLINE_POOL.map(one, sorted(cands)))
    if not rows:
        return 0
    os.makedirs(AC_MARKET_DIR, exist_ok=True)
    note = ("新浪日K重建（东财竞价采集被限流）：开盘价/高开幅度/涨停状态为真实数据；"
            "竞价抢筹需竞价额+主力净额，无法重建，该池留空")
    with AC_LOCK:
        _json_save(os.path.join(AC_MARKET_DIR, day_dash + ".json"),
                   {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "final": False,
                    "count": len(rows), "rows": rows, "note": note})
    _ac_compute_picks(day_dash)
    with AC_LOCK:
        allp = _json_load(AC_PICKS_PATH, {})
        if day_dash in allp:
            allp[day_dash]["note"] = note
            _json_save(AC_PICKS_PATH, allp)
    return len(rows)


def _ac_kline_daily(secid):
    def build():
        return up_em_kline_daily(secid, 40)
    return json.loads(cached_json("ackline:%s" % secid, 3600, build))


AC_WIN_CACHE = {}            # (day, strategy) → (过期时间, 结果)；胜率只随交易日变化，300s 缓存足够
AC_WIN_CACHE_LOCK = threading.Lock()


def _ac_win_stats(day_dash, strategy_id):
    """胜率（1/3/5日）：买价=竞价价，窗口内最高价>竞价价的占比；幅=窗口内最高价相对
    竞价价的平均涨幅。AC_WIN_LOOKBACK=0 时累计全部命中日（样本数随天数累积），
    >0 时只回看最近 N 个有命中的交易日。
    东财日K被限流时直接走新浪日K兜底（先查熔断再试东财，避免接口被拖超时）。"""
    key = (day_dash, strategy_id)
    with AC_WIN_CACHE_LOCK:
        hit = AC_WIN_CACHE.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
    with AC_LOCK:
        allp = _json_load(AC_PICKS_PATH, {})
    days = sorted(d for d, v in allp.items() if (v.get("picks") or {}).get(strategy_id))
    days = [d for d in days if d <= day_dash]
    if AC_WIN_LOOKBACK:      # 0=累计全部命中日（样本数随天数累积）；>0=最近 N 个命中日
        days = days[-AC_WIN_LOOKBACK:]
    wins = {1: 0, 3: 0, 5: 0}
    gains = {1: [], 3: [], 5: []}
    n = 0
    em_ok = not _up_circuit_open("push2his.eastmoney.com")
    for d in days:
        for it in (allp[d].get("picks") or {}).get(strategy_id) or []:
            price = it.get("price")
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            kl = []
            if em_ok:
                try:
                    kl = [x.split(",") for x in (_ac_kline_daily(it["secid"]).get("data") or {}).get("klines") or []]
                except Exception:  # noqa: BLE001
                    kl = []
            if not kl:
                # 东财日K限流兜底：新浪日K（不复权；除权股窗口统计或有小误差）
                try:
                    srows = up_sina_kline_rows(_sina_sym(it["c"]), 240, 40)
                    kl = [[str(r.get("day"))[:10], r.get("open"), r.get("close"),
                           r.get("high"), r.get("low"), r.get("volume")] for r in srows]
                except Exception:  # noqa: BLE001
                    continue
            after = [k for k in kl if k[0] > d]
            if not after:
                continue
            n += 1
            for w in (1, 3, 5):
                win_rows = after[:w]
                if not win_rows:
                    continue
                hi = max(float(k[3]) for k in win_rows)
                if hi > price:
                    wins[w] += 1
                    gains[w].append((hi / price - 1) * 100.0)
    out = {"n": n}
    for w in (1, 3, 5):
        out["win%d" % w] = round(wins[w] * 100.0 / n, 1) if n else None
        out["gain%d" % w] = round(sum(gains[w]) / len(gains[w]), 1) if gains[w] else None
    with AC_WIN_CACHE_LOCK:
        AC_WIN_CACHE[key] = (time.time() + 300, out)
    return out


def _ac_prescreen_cands(day):
    """轻量预筛（避免全市场 54 页拉取触发东财软封禁）：
    候选池 ＝ 昨日涨停池 ∪ clist 涨幅榜前 300（竞价语境下涨幅榜即高开榜）。"""
    cands = []
    prev = _ac_prev_trade_date(day)
    zt = _ac_zt_pool_norm(prev) if prev else {}
    cands += [c for c in zt if _sc_ok_code(c)]
    for pn in (1, 2, 3):
        q = urllib.parse.urlencode({
            "pn": str(pn), "pz": "100", "po": "1", "np": "1", "fltt": "2", "invt": "2",
            "fid": "f3", "ut": EM_UT_CLIST, "fs": AC_FS_A, "fields": "f12,f14,f3",
        })
        try:
            body = fetch_upstream("https://push2.eastmoney.com/api/qt/clist/get?" + q,
                                  "https://quote.eastmoney.com/", tries=2, timeout=8)
            d = json.loads(body.decode("utf-8", "replace"))
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for x in diff:
                c = str(x.get("f12") or "")
                if _sc_ok_code(c) and _sc_ok_name(x.get("f14")):
                    cands.append(c)
        except Exception:  # noqa: BLE001
            continue
        time.sleep(0.2)
    seen = set()
    out = []
    for c in cands:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out[:AC_TICK_MAX_CANDS]


def _ac_rows_live(rows):
    """数据新鲜度门：行情时间戳 f124 距今 <15 分钟的样本占比 ≥60% 才认定当日为
    真实交易。周末 eastmoney 会预建当日空 bar 且行情快照残留上一交易日累计值
    （2026-11-14 周六实测），旧口径会把这些垃圾数据当竞价终值入库。"""
    if len(rows) < 4000:
        return False
    sample = list(rows.values())[:300]
    fresh = sum(1 for r in sample if r.get("upd") and (time.time() - r["upd"]) < 900)
    live_amt = sum(1 for r in sample if r.get("amt", 0) > 100000)
    return fresh >= len(sample) * 0.6 and live_amt >= len(sample) * 0.3


def _ac_market_scheduler():
    """后台线程：交易日 9:21 轻量预筛（候选池）→ 每 12 秒一拍过程记录 →
    9:25:40 / 9:26:30 两次全市场终值入库（带数据新鲜度门）→ 9:26:35 计算当日四策略命中。
    交易日甄别每 2 分钟重估一次（首评失败不再整日休眠）。"""
    st = {"day": None, "prescreen": False, "cands": [], "next_tick": None,
          "finals": set(), "trading": None, "trading_ts": 0}
    while True:
        try:
            now = time.localtime()
            day = time.strftime("%Y-%m-%d", now)
            if st["day"] != day:
                st = {"day": day, "prescreen": False, "cands": [], "next_tick": None,
                      "finals": set(), "trading": None, "trading_ts": 0}
            t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            if t < 33300 or t > 34110:      # 9:15:00–9:28:30 窗口外休眠
                time.sleep(min(30, (33300 - t) if t < 33300 else 30))
                continue
            # 交易日甄别：每 2 分钟重估（f124 行情新鲜度），甄别失败按交易日处理
            if st["trading"] is None or (not st["trading"] and t - st["trading_ts"] >= 120):
                st["trading"] = _ac_is_trading_day()
                st["trading_ts"] = t
                if not st["trading"]:
                    st["prescreen"] = False
                    st["cands"] = []
            if not st["trading"]:
                time.sleep(60)
                continue
            # 9:21:00 轻量预筛：候选池（昨日涨停 ∪ 涨幅榜前300），供过程拍与 live 预览
            if not st["prescreen"] and t >= 33660:
                st["prescreen"] = True
                st["cands"] = _ac_prescreen_cands(day)
                sys.stderr.write("[auction-mkt] 预筛完成 候选=%d\n" % len(st["cands"]))
            # 过程拍：候选池每 12 秒一拍（与个股自采同一落盘格式，可直接复用曲线渲染）
            if st["cands"] and st["next_tick"] is None:
                st["next_tick"] = max(33622, (t // 12) * 12 + 12)
            if st["cands"] and st["next_tick"] <= 33924 and t >= st["next_tick"]:
                while st["next_tick"] <= t:
                    st["next_tick"] += 12
                secids = [(1 if c[0] == "6" else 0) + "." + c for c in st["cands"]]
                ts = time.strftime("%H:%M:%S")
                live_rows = {}
                with AC_LOCK:
                    ticks = _json_load(AC_MARKET_TICKS_PATH, {})
                    dayrec = ticks.setdefault(day, {})
                for i in range(0, len(secids), 250):
                    try:
                        d = json.loads(up_em_hq(",".join(secids[i:i + 250]), "f12,f13,f14,f2,f3,f5,f6"))
                    except Exception:  # noqa: BLE001
                        continue
                    diff = (d.get("data") or {}).get("diff") or []
                    if isinstance(diff, dict):
                        diff = list(diff.values())
                    for x in diff:
                        try:
                            secid = "%d.%s" % (int(x.get("f13")), x.get("f12"))
                        except Exception:  # noqa: BLE001
                            continue
                        amt, price, pct = x.get("f6"), x.get("f2"), x.get("f3")
                        if not isinstance(amt, (int, float)) or not isinstance(price, (int, float)):
                            continue
                        pct = pct if isinstance(pct, (int, float)) else 0.0
                        dayrec.setdefault(secid, []).append([ts, amt, price, pct])
                        live_rows[secid] = {"ts": ts, "amt": amt, "price": price, "pct": pct,
                                            "name": str(x.get("f14") or ""), "c": str(x.get("f12") or "")}
                with AC_LOCK:
                    _json_save(AC_MARKET_TICKS_PATH, ticks)
                AC_LAST_LIVE["day"], AC_LAST_LIVE["rows"], AC_LAST_LIVE["ts"] = day, live_rows, ts
            # 终值：9:25:40 / 9:26:30 两次全市场拉取（9:30 前均为竞价口径），后者覆盖前者。
            # 入库前过数据新鲜度门：非交易日/上游残留数据不入库。
            for ft in (33940, 33990):
                if t >= ft and ft not in st["finals"]:
                    st["finals"].add(ft)
                    rows = _ac_market_pull()
                    if rows and _ac_rows_live(rows):
                        os.makedirs(AC_MARKET_DIR, exist_ok=True)
                        with AC_LOCK:
                            _json_save(os.path.join(AC_MARKET_DIR, day + ".json"),
                                       {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                        "final": ft == 33990, "count": len(rows), "rows": rows,
                                        "locked": True})   # 竞价定局即锁当日（2026-12-01）：盘中不再重建/升级/重排名
                        sys.stderr.write("[auction-mkt] 终值入库 %s 只（%s）\n" % (len(rows), time.strftime("%H:%M:%S")))
                    elif rows:
                        sys.stderr.write("[auction-mkt] %s 行情非实时（疑似非交易日/上游残留），不入库\n" % day)
            # 兜底：9:26:30 采集被限流 → 无当日 market 文件。
            # ⚠ 新浪回补已停用（2026-11-16 实测）：新浪 MoneyFlow 没有 9:25 竞价口径，
            #   回补出来的 amt 是全天成交额冒充竞价额（华数传媒“竞价额”8.5 亿），
            #   基于它算出的策略名单会误导交易——宁可当日缺数据也不给错数据。
            #   竞价终值错过 9:25–9:30 窗口即不可重建，次日窗口自动重来。
            if False:
                if t >= 34000 and not st.get("backfilled") and not os.path.isfile(
                        os.path.join(AC_MARKET_DIR, day + ".json")):
                    st["backfilled"] = True
                    try:
                        nb = _ac_backfill_market(day)
                        sys.stderr.write("[auction-mkt] 新浪回补 %d 只\n" % nb)
                    except Exception as e:  # noqa: BLE001
                        sys.stderr.write("[auction-mkt] backfill %s\n" % e)
                if t >= 33995 and "backfill" not in st["finals"]:
                    if not os.path.isfile(os.path.join(AC_MARKET_DIR, day + ".json")):
                        st["finals"].add("backfill")
                        try:
                            _ac_backfill_market(day)
                            sys.stderr.write("[auction-mkt] 新浪回补完成\n")
                        except Exception as e:  # noqa: BLE001
                            sys.stderr.write("[auction-mkt] backfill %s\n" % e)
            # 9:25:30 新浪主力代理抓取（竞价窗口＝纯竞价撮合值；东财限流时抢筹池的兜底源，
            # 后台线程不阻塞 9:26 终值/命中链路；9:30 后漏抓由 nurse today 块盘中兜底补）
            if t >= 33930 and "sinaff" not in st["finals"]:
                st["finals"].add("sinaff")
                threading.Thread(target=_ac_sina_ff_capture, args=(day,), daemon=True).start()
            # 9:26:35 计算当日命中
            if t >= 33995 and 33995 not in st["finals"]:
                st["finals"].add(33995)
                try:
                    _ac_compute_picks(day)
                except Exception as e:  # noqa: BLE001
                    sys.stderr.write("[auction-mkt] picks %s\n" % e)
            time.sleep(1)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[auction-mkt] %s\n" % e)
            time.sleep(5)


def _ac_phase():
    now = time.localtime()
    t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
    wd = now.tm_wday
    if wd >= 5:
        return "done"
    if t < 33300:
        return "pre"          # 9:15 前
    if t < 33900:
        return "live"         # 9:15:00–9:25:00 竞价进行中
    if t < 33995:
        return "settle"       # 9:25–9:26:35 终值落库中
    return "done"


def api_auction_board(qs):
    """卡片层：日期列表 + 四策略命中数 + 胜率（自算样本 + 原站参考）。"""
    day = (qs.get("date", [""])[0] or "").strip() or time.strftime("%Y-%m-%d")
    with AC_LOCK:
        market = _json_load(os.path.join(AC_MARKET_DIR, day + ".json"), {})
        allp = _json_load(AC_PICKS_PATH, {})
    dates = []
    try:
        for f in os.listdir(AC_MARKET_DIR):
            if f.endswith(".json"):
                dates.append(f[:-5])
    except OSError:
        pass
    dates = sorted(set(dates + list(allp.keys())), reverse=True)
    # 空数据回退：非交易日 / 当日尚未采集（且不在竞价时段）→ 自动回退最近有数据的交易日
    phase = _ac_phase()
    has_day = os.path.isfile(os.path.join(AC_MARKET_DIR, day + ".json")) or day in allp
    if not has_day and dates and phase in ("pre", "done") and day == time.strftime("%Y-%m-%d"):
        day = dates[0]
        with AC_LOCK:
            market = _json_load(os.path.join(AC_MARKET_DIR, day + ".json"), {})
    # 按需回补：今日交易日但东财 9:26 竞价采集被限流（无 market/picks）→ 后台新浪重建（幂等，每日一次）
    today0 = time.strftime("%Y-%m-%d")
    backfilling = False
    if (not has_day and today0 not in AC_BACKFILL["done"] and phase == "done"
            and time.localtime().tm_wday < 5):
        AC_BACKFILL["done"].add(today0)
        backfilling = True
        threading.Thread(target=_ac_backfill_market, args=(today0,), daemon=True).start()
    dayp = (allp.get(day) or {}).get("picks") or {}
    cards = []
    for s in AC_STRATEGIES:
        items = dayp.get(s["id"]) or []
        # 胜率＝滚动留档统计（截至该日），当天 0 命中也照常展示；nurse 每轮已预热缓存
        win = _ac_win_stats(day, s["id"])
        ref = AC_REF_STATS.get(s["id"])
        cards.append({
            "id": s["id"], "name": s["name"], "desc": s["desc"],
            "count": len(items), "win": win,
            "ref": {"win": ref["win"], "gain": ref["gain"], "note": "原站2026-11-13参考"} if ref else None,
        })
    return json.dumps({
        "ok": True, "phase": _ac_phase(), "server_time": time.strftime("%H:%M:%S"),
        "today": time.strftime("%Y-%m-%d"), "date": day, "dates": dates,
        "market_ts": market.get("ts"), "market_count": market.get("count"),
        "market_quality": _ac_market_quality(market),
        "market_locked": bool(market.get("locked")),
        "market_note": market.get("note") or ((allp.get(day) or {}).get("note")),
        "pick_notes": (allp.get(day) or {}).get("notes") or {},
        "backfilling": backfilling,
        "fallback": bool(day != time.strftime("%Y-%m-%d")),
        "cards": cards,
    }, ensure_ascii=False)


def api_auction_rows(qs):
    """名单层：指定日期 + 策略 → 14 字段行（现涨幅由 quotes 合并，非交易时段为空）。"""
    day = (qs.get("date", [""])[0] or "").strip() or time.strftime("%Y-%m-%d")
    sid = (qs.get("strategy", [""])[0] or "").strip()
    if sid not in {s["id"] for s in AC_STRATEGIES}:
        raise ValueError("bad strategy")
    with AC_LOCK:
        allp = _json_load(AC_PICKS_PATH, {})
    items = list(((allp.get(day) or {}).get("picks") or {}).get(sid) or [])
    # 现涨幅合并（仅当日盘中/盘后拉实时快照；历史日期用重建时的收盘涨幅，保持竞价口径）
    hm = time.strftime("%H%M")
    if items and day == time.strftime("%Y-%m-%d") and ("0925" <= hm <= "1510"):
        # 现涨幅实时合并：东财 ulist 首选（含成交额 f6）；东财软封时新浪→腾讯兜底（只补 c_pct），
        # 保证「现涨幅」列在东财限流窗口也持续更新（2026-12-15 用户要求：现涨幅实时、其他不动）。
        secids = ",".join(it["secid"] for it in items)
        live = {}   # code -> (c_pct, c_amt_or_None)
        try:
            d = json.loads(up_em_hq(secids, "f12,f2,f3,f6"))
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            for x in diff:
                c = str(x.get("f12"))
                if isinstance(x.get("f3"), (int, float)):
                    live[c] = (x.get("f3"), x.get("f6") if isinstance(x.get("f6"), (int, float)) else None)
        except Exception:  # noqa: BLE001
            pass
        if not all(it["c"] in live for it in items):
            for _src in (_sina_quotes, _tencent_quotes):
                if all(it["c"] in live for it in items):
                    break
                try:
                    for q in _src(secids):
                        c = str(q.get("c"))
                        if c not in live and isinstance(q.get("pct"), (int, float)):
                            live[c] = (q["pct"], None)
                except Exception:  # noqa: BLE001
                    pass
        for it in items:
            v = live.get(it["c"])
            if v:
                it["c_pct"] = v[0]
                if v[1] is not None:
                    it["c_amt"] = v[1]
    return json.dumps({"ok": True, "date": day, "strategy": sid,
                       "ts": time.strftime("%H:%M:%S"), "items": items,
                       "note": ((allp.get(day) or {}).get("notes") or {}).get(sid) or ""}, ensure_ascii=False)


def api_auction_live(qs):
    """竞价进行中：过程拍最后一轮的候选池预览（按竞价涨幅降序 top40）。"""
    with AC_LOCK:
        day, rows, ts = AC_LAST_LIVE["day"], dict(AC_LAST_LIVE["rows"]), AC_LAST_LIVE["ts"]
    today = time.strftime("%Y-%m-%d")
    out = []
    if day == today and rows:
        for secid, r in rows.items():
            out.append({"secid": secid, "c": r.get("c"), "name": r.get("name"), "ts": r["ts"],
                        "amt": r["amt"], "price": r["price"], "pct": r["pct"]})
        out.sort(key=lambda x: -x["pct"])
        out = out[:40]
    return json.dumps({"ok": True, "ts": ts, "count": len(out), "items": out}, ensure_ascii=False)


def api_auction_ticks(qs):
    """批量过程拍（供行展开竞价走势）：date + secids → {secid: [[ts, amt, price, pct], ...]}"""
    day = (qs.get("date", [""])[0] or "").strip() or time.strftime("%Y-%m-%d")
    secids = [s for s in re.split(r"[,\s]+", qs.get("secids", [""])[0] or "") if re.match(r"^[01]\.\d{6}$", s)]
    with AC_LOCK:
        ticks = _json_load(AC_MARKET_TICKS_PATH, {})
    dayrec = ticks.get(day) or {}
    out = {}
    for s in secids[:120]:
        arr = dayrec.get(s)
        if arr:
            out[s] = arr[-40:]     # 最多回传最近 40 拍
    return json.dumps({"ok": True, "date": day, "ticks": out}, ensure_ascii=False)


# ---- Part12b · 竞价猎龙历史回补与盘后自愈（2026-11-17）--------------------------------
# 目标：日期复盘 / 胜率样本不因东财软封禁出现空白，且上游恢复后自动升级为精确口径。
# 三层质量（market quality 字段）：
#   live           9:25:40 实时全市场采集（最优）
#   rebuild-exact  重建：池/候选来自涨停炸板池+全市场开盘（真实），竞价额/主力净额来自
#                  东财 1 分钟K 9:25 bar + 分钟资金流首行（真实，经 11-13 原站样本校准）
#   rebuild-approx 重建：开盘价/池（真实）+ 新浪全日主力净额近似排序 + 腾讯首bar竞价额近似
#   backfill-sina  旧新浪日K重建（2026-11-16 兼容，等效 rebuild-approx，会被自动升级）
# 自愈线程（_ac_nurse_loop）：盘后/夜间跑历史回补与升级，避开 9:15–9:28:30 实时采集窗口；
# 状态落盘 data/auction_nurse.json 供诊断。

AC_HIST_DAYS = 12                                # 历史回补回看的交易日数
AC_DEEP_MF_CAP = 200                             # 每日抢筹深筛的资金流请求上限
AC_OPENS_TIME_BUDGET = 900                       # 单轮开盘缓存 bootstrap 时间预算（秒，到点存档续跑）
AC_CALIB = {  # 原站 2026-11-13 快照竞价额（元）——东财 1 分钟K首bar口径自动校准样本
    "0.002148": 6701e4, "0.002843": 2498e4, "0.002187": 5003e4,
    "0.002685": 3360e4, "0.001358": 979e4, "1.600715": 11022e4,
    "0.002931": 10376e4, "0.000573": 4282e4, "1.603396": 10071e4,
    "1.600853": 4274e4, "1.605169": 1103e4,
}
AC_BAR = {"mode": "unknown", "ratio": None, "ts": ""}   # explicit / first_bar / plus1min
AC_TX_MIN_DAY = [None]   # 腾讯 m1 窗口下限（自愈线程每轮刷新；None＝不设限）
AC_CODES_PATH = _wpath("auction_codes.json")     # 全 A 股代码表缓存（新浪 hs_a，日更）
AC_OPENS_PATH = _wpath("auction_opens.json")     # 全市场日K开盘缓存（历史抢筹深筛，断点续跑）
AC_NURSE_PATH = _wpath("auction_nurse.json")     # 自愈线程状态（诊断）
AC_REBUILD_LOCK = threading.Lock()
AC_NURSE = {"running": False}


def _ac_all_codes():
    """全 A 股 {code: name}（沪深主板+创业板+科创板）：新浪 hs_a 分页；文件缓存当日有效。"""
    rec = _json_load(AC_CODES_PATH, None)
    day = time.strftime("%Y-%m-%d")
    if isinstance(rec, dict) and rec.get("day") == day:
        return rec.get("codes") or {}
    codes = {}
    for pn in range(1, 90):
        q = urllib.parse.urlencode({"page": pn, "num": "100", "sort": "symbol", "asc": "1",
                                    "node": "hs_a", "symbol": "", "_s_r_a": "page"})
        try:
            body = fetch_upstream(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                "Market_Center.getHQNodeData?" + q, "https://finance.sina.com.cn/",
                tries=2, timeout=10)
            arr = json.loads(body.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            break
        if not isinstance(arr, list) or not arr:
            break
        for x in arr:
            c = str(x.get("code") or "")
            if len(c) == 6 and c.isdigit() and c[:2] in ("60", "00", "30", "68"):
                codes[c] = str(x.get("name") or "")
        time.sleep(0.15)
    if len(codes) > 3000:
        _json_save(AC_CODES_PATH, {"day": day, "codes": codes})
        return codes
    return (rec or {}).get("codes") or {}


def _ac_hs_a_snapshot():
    """新浪 hs_a 全市场快照（当日收盘口径）→ {code: {"open","prev","close","pct_close","float_mv","name"}}。
    open/settlement/trade 为真实交易所数据；nmc 为流通市值（万元→元）。失败/不全返回 {}。"""
    out = {}
    for pn in range(1, 90):
        q = urllib.parse.urlencode({"page": pn, "num": "100", "sort": "symbol", "asc": "1",
                                    "node": "hs_a", "symbol": "", "_s_r_a": "page"})
        try:
            body = fetch_upstream(
                "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                "Market_Center.getHQNodeData?" + q, "https://finance.sina.com.cn/",
                tries=2, timeout=10)
            arr = json.loads(body.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            break
        if not isinstance(arr, list) or not arr:
            break
        for x in arr:
            c = str(x.get("code") or "")
            if len(c) != 6 or c[:2] not in ("60", "00", "30", "68"):
                continue
            try:
                op = float(x.get("open") or 0)
                pc = float(x.get("settlement") or 0)
                cl = float(x.get("trade") or 0)
                nmc = float(x.get("nmc") or 0)
            except (TypeError, ValueError):
                continue
            if pc <= 0 or op <= 0:
                continue
            out[c] = {
                "open": op, "prev": pc, "close": cl,
                "pct_close": round((cl / pc - 1) * 100, 2) if cl > 0 else None,
                "float_mv": nmc * 1e4 if nmc > 0 else None,   # 万元 → 元
                "name": str(x.get("name") or ""),
            }
        time.sleep(0.15)
    return out if len(out) > 3000 else {}


def _ac_sina_daily_map(code, datalen=30):
    """新浪日K（不复权）→ {day: {"open","close","high","vol"(股)}}；失败 {}。缓存 6h。"""
    def build(c=code, n=datalen):
        return json.dumps(up_sina_kline_rows(_sina_sym(c), 240, n), ensure_ascii=False)
    try:
        rows = json.loads(cached_json("acsd:" + code, 21600, build))
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for k in rows:
        try:
            out[str(k["day"])[:10]] = {"open": float(k["open"]), "close": float(k["close"]),
                                       "high": float(k["high"]), "vol": float(k["volume"] or 0)}
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _ac_tx_firstbar(code, day_dash):
    """腾讯 1 分钟K首bar → {"price","amt"}（09:30 bar；竞价+首分钟混合口径，仅近似）。
    腾讯窗口仅约 3–4 个交易日，更早返回 None。缓存 1h。"""
    sym = _sina_sym(code)

    def build(s=sym):
        q = urllib.parse.urlencode({"param": "%s,m1,,%d" % (s, 800)})
        body = fetch_upstream("https://ifzq.gtimg.cn/appstock/app/kline/mkline?" + q,
                              "https://gu.qq.com/", tries=2, timeout=8)
        return body.decode("utf-8", "replace")

    try:
        d = json.loads(cached_json("actx:" + code, 3600, build))
    except Exception:  # noqa: BLE001
        return None
    bars = (((d.get("data") or {}).get(sym) or {}).get("m1")) or []
    day8 = day_dash.replace("-", "")
    for b in bars:
        if str(b[0])[:8] == day8:
            try:
                price = float(b[2])
                return {"price": price, "amt": float(b[5]) * 100.0 * price}
            except (TypeError, ValueError):
                return None
    return None


def _ac_fflow_min_any(secid):
    """分钟资金流（当日累计口径，首行＝竞价主力净额）：push2 优先，push2his 兜底（含历史）。
    → klines 行列表；失败 []。缓存 15 分钟。"""
    q = urllib.parse.urlencode({
        "lmt": "0", "klt": "1", "secid": secid, "ut": EM_UT,
        "fields1": "f1,f2,f3,f7", "fields2": FF_FIELDS2,
    })

    def build():
        last = None
        for host in EM_UPSTREAMS + EM_HIS_UPSTREAMS:
            try:
                body = fetch_upstream(host + "/api/qt/stock/fflow/kline/get?" + q,
                                      "https://quote.eastmoney.com/", tries=2, timeout=8)
                d = json.loads(body.decode("utf-8", "replace"))
                kl = (d.get("data") or {}).get("klines") or []
                if kl:
                    return json.dumps({"data": {"klines": kl}}, ensure_ascii=False)
                last = ValueError("empty klines")
            except Exception as e:  # noqa: BLE001
                last = e
        raise last

    try:
        return json.loads(cached_json("acffm:" + secid, 900, build))["data"]["klines"]
    except Exception:  # noqa: BLE001
        return []


def _ac_min_klines(secid):
    """东财 1 分钟K（前复权，约 5 个交易日）→ klines 行列表；失败 []。缓存 1h。"""
    try:
        d = json.loads(cached_json("acmin:" + secid, 3600,
                                   lambda s=secid: json.dumps(up_em_kline_min(s, 1300))))
        return (d.get("data") or {}).get("klines") or []
    except Exception:  # noqa: BLE001
        return []


def _ac_calibrate():
    """东财 1 分钟K 首bar口径校准（11-13 原站已知竞价额样本）：
    explicit＝存在独立 09:25 bar；first_bar＝首bar(09:30)即纯竞价；
    plus1min＝首bar含竞价+首分钟（记录折算比率）。校准结果缓存进程内。"""
    if AC_BAR["mode"] != "unknown":
        return AC_BAR["mode"]
    ratios, explicit = [], 0
    for secid, known in AC_CALIB.items():
        kl = [x for x in _ac_min_klines(secid) if x[:10] == "2026-11-13"]
        if not kl:
            continue
        try:
            amt = float(kl[0].split(",")[6])
        except (ValueError, IndexError):
            continue
        if kl[0][11:16] == "09:25":
            explicit += 1
        if known > 0 and amt > 0:
            ratios.append(amt / known)
    if explicit >= 3:
        AC_BAR["mode"] = "explicit"
        AC_BAR["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write("[ac-nurse] bar口径校准：explicit（独立09:25 bar）\n")
        return AC_BAR["mode"]
    if ratios:
        ratios.sort()
        med = ratios[len(ratios) // 2]
        AC_BAR["ratio"] = round(med, 3)
        if 0.8 <= med <= 1.25:
            AC_BAR["mode"] = "first_bar"
        elif 1.3 <= med <= 3.5:
            AC_BAR["mode"] = "plus1min"
        else:
            AC_BAR["mode"] = "unknown"
        AC_BAR["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write("[ac-nurse] bar口径校准：%s（中位比率 %s）\n" % (AC_BAR["mode"], AC_BAR["ratio"]))
    return AC_BAR["mode"]


def _ac_auction_from_bars(kl, fkl, day_dash):
    """从东财 1 分钟K + 分钟资金流抽取 day_dash 竞价终值 → dict 或 None。
    返回 {"price","amt","vol"(股),"main_net","bar"}；bar ∈ exact/first_bar/plus1min。"""
    rows = [x for x in kl if x[:10] == day_dash]
    if not rows:
        return None
    mode = AC_BAR["mode"]
    if rows[0][11:16] == "09:25":
        bar, mode = rows[0], "exact"
    else:
        bar = rows[0]
    try:
        c = bar.split(",")
        price = float(c[2])            # 首bar close ＝ 开盘价（竞价价）
        vol = float(c[5]) * 100.0      # 手 → 股
        amt = float(c[6])
    except (ValueError, IndexError):
        return None
    if mode == "plus1min" and amt > 0 and AC_BAR["ratio"]:
        amt = amt / AC_BAR["ratio"]
    main_net = None
    frows = [x for x in fkl if x[:10] == day_dash]
    if frows:
        try:
            main_net = float(frows[0].split(",")[1])   # 首行累计主力净额＝竞价主力净额
        except (ValueError, IndexError):
            main_net = None
    if mode in ("exact", "first_bar"):
        bar_flag = mode
    else:
        bar_flag = "plus1min" if mode == "plus1min" else "unverified"
    return {"price": price, "amt": amt, "vol": vol, "main_net": main_net, "bar": bar_flag}


def _ac_sina_main_net(code, day_dash):
    """新浪历史资金流 → day_dash 全日主力净额近似（r0_net+r1_net，超大单+大单口径）。
    注意：全日口径 ≠ 原站 9:26 竞价快照，仅在东财限流期间作排序近似。缓存 12h。"""
    def build(c=code):
        q = urllib.parse.urlencode({"page": "1", "num": "30", "sort": "opendate", "asc": "0",
                                    "daima": _sina_sym(c)})
        body = fetch_upstream(
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            "MoneyFlow.ssl_qsfx_lscjfb?" + q, "https://finance.sina.com.cn/", tries=2, timeout=10)
        return body.decode("utf-8", "replace")

    try:
        arr = json.loads(cached_json("acmf:" + code, 43200, build))
    except Exception:  # noqa: BLE001
        return None
    for x in arr if isinstance(arr, list) else []:
        if str(x.get("opendate") or "")[:10] == day_dash:
            try:
                return float(x.get("r0_net") or 0) + float(x.get("r1_net") or 0)
            except (TypeError, ValueError):
                return None
    return None


def _ac_zb_pool_norm(day_dash):
    """当日炸板池（push2ex 历史）→ {code: {"fbt": 首封, "name": 名称}}；当日落盘缓存。"""
    day8 = day_dash.replace("-", "")
    cache_p = _wpath("auction_zb_%s.json" % day8)
    rec = _json_load(cache_p, None)
    if rec is not None:
        return rec
    try:
        pool = _zt_fetch("ZB", day8)
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for x in pool:
        c = str(x.get("c") or "")
        if len(c) == 6:
            out[c] = {"fbt": int(x.get("fbt") or 0), "name": str(x.get("n") or "")}
    if out:
        _json_save(cache_p, out)
    return out


def _ac_recent_trade_days(n):
    """最近 n 个交易日（含今日若为交易日）← 新浪上证日K；失败 []。"""
    try:
        rows = up_sina_kline_rows("sh000001", 240, 260)
    except Exception:  # noqa: BLE001
        return []
    days = [str(r.get("day"))[:10] for r in rows if r.get("day")]
    days = [d for d in days if d <= time.strftime("%Y-%m-%d")]
    return days[-n:]


def _ac_float_mv(code, day_dash, open_px, hs_a):
    """流通市值（元）：当日优先 hs_a 快照；历史用腾讯 qt 流通股本×当日开盘（近几周股本稳定）。
    失败 None。缓存 12h。"""
    if hs_a and code in hs_a and hs_a[code].get("float_mv"):
        return hs_a[code]["float_mv"]
    if not open_px:
        return None

    def build(c=code):
        body = fetch_upstream("https://qt.gtimg.cn/q=" + _sina_sym(c),
                              "https://gu.qq.com/", tries=2, timeout=8)
        return body.decode("gbk", "replace")

    try:
        txt = cached_json("acfmv:" + code, 43200, build)
        f = txt.split("~")
        shares = float(f[72])
        return shares * open_px if shares > 0 else None
    except Exception:  # noqa: BLE001
        return None


def _ac_ts_outside_auction_window(ts):
    """落库时刻是否**明确**落在竞价窗口（9:25:00–9:30:00）之外。ts='YYYY-MM-DD HH:MM:SS'。
    缺 ts / 解析失败 → 返回 False（保守：不误降级旧文件）。
    盘中 clist 快照（如 11:25）f2/f3/f6 是盘中值，非竞价口径，需据此识别。"""
    if not ts:
        return False
    try:
        hms = str(ts)[11:19]
        hh, mm, ss = (int(x) for x in hms.split(":"))
    except (ValueError, AttributeError):
        return False
    secs = hh * 3600 + mm * 60 + ss
    return not (9 * 3600 + 25 * 60 <= secs <= 9 * 3600 + 30 * 60)


def _ac_market_quality(market):
    """既有 market 文件的质量档：live / rebuild-exact / rebuild-approx / backfill-sina / 空。
    2026-11-17：live 但落库时刻在竞价窗口外（盘中 clist 误存）→ 降级 rebuild-approx 待重建。"""
    if not market:
        return ""
    q = market.get("quality")
    if q:
        if q == "live" and _ac_ts_outside_auction_window(market.get("ts")):
            return "rebuild-approx"
        return q
    if market.get("note") and "新浪日K重建" in str(market.get("note")):
        return "backfill-sina"
    if market.get("final") and _ac_ts_outside_auction_window(market.get("ts")):
        return "rebuild-approx"
    return "live" if market.get("final") else "rebuild-approx"


def _ac_opens_bootstrap(days, codes):
    """全市场新浪日K开盘缓存（历史抢筹深筛）→ AC_OPENS_PATH {code: {day: [open, prev_close, close, vol]}}。
    断点续跑、单线程限速、连败 5 家中止（下轮续跑）。返回 (done全量bool, 覆盖天数)。"""
    rec = _json_load(AC_OPENS_PATH, None)
    data = rec.get("data") if isinstance(rec, dict) and isinstance(rec.get("data"), dict) else {}
    todo = [c for c in sorted(codes) if c not in data]
    if not todo:
        return True, 0
    fails = 0
    days = set(days)
    covered = set()
    t0 = time.time()
    for i, c in enumerate(todo):
        if time.time() - t0 > AC_OPENS_TIME_BUDGET:
            sys.stderr.write("[ac-nurse] opens bootstrap 时间预算用尽（%d/%d），下轮续跑\n"
                             % (len(data), len(codes)))
            break
        dm = _ac_sina_daily_map(c, 30)
        if dm:
            fails = 0
            dl = sorted(dm.keys())
            m = {}
            for j, d in enumerate(dl):
                if d in days and j > 0 and dm[dl[j - 1]]["close"] > 0:
                    m[d] = [dm[d]["open"], dm[dl[j - 1]]["close"], dm[d]["close"], dm[d]["vol"]]
                    covered.add(d)
            if m:
                data[c] = m
        else:
            fails += 1
            if fails >= 5:
                sys.stderr.write("[ac-nurse] opens bootstrap 中止于 %s（连败5）\n" % c)
                break
        if i % 200 == 0:
            _json_save(AC_OPENS_PATH, {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                       "days": sorted(days), "data": data})
        time.sleep(0.08 + 0.04 * ((i * 7919) % 3))
    _json_save(AC_OPENS_PATH, {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "days": sorted(days), "data": data})
    sys.stderr.write("[ac-nurse] opens bootstrap 进度 %d/%d\n" % (len(data), len(codes)))
    return len(data) >= len(codes), len(covered)


def _ac_deep_candidates(day_dash, opens):
    """历史日 deep 候选：全市场开盘缓存中 高开≥AC_GRAB_MIN_PCT 且非一字的 {code: (open, prev)}。"""
    day8 = day_dash.replace("-", "")
    out = {}
    for c, dm in (opens or {}).items():
        row = dm.get(day_dash)
        if not row:
            continue
        op, pc = row[0], row[1]
        if pc <= 0 or op <= 0:
            continue
        pct = (op / pc - 1) * 100
        if pct >= AC_GRAB_MIN_PCT:
            out[c] = (op, pc, pct)
    return out


def _ac_build_rows(day_dash, cands, hs_a, use_minute):
    """构造 market rows：cands = {code: {"open","prev","close","vol","name","theme","lbc","src"}}。
    use_minute=True 时用东财分钟K/资金流（精确）；否则竞价额用腾讯首bar近似、主力净额用新浪全日近似。"""
    rows = {}
    for c, info in cands.items():
        op, pc = float(info["open"]), float(info["prev"])
        if pc <= 0 or op <= 0:
            continue
        secid = "%d.%s" % (1 if c[0] in "69" else 0, c)
        row = {
            "c": c, "mkt": 1 if c[0] in "69" else 0,
            "n": info.get("name") or c, "theme": info.get("theme") or "",
            "price": round(op, 2), "prev": round(pc, 2),
            "pct": round((op / pc - 1) * 100, 2),
            "amt": None, "vol": None, "qty": None, "main_net": None,
            "float_mv": None, "c_pct": None, "bar": None, "net_src": None,
            "lbc": info.get("lbc"), "src": info.get("src") or "rebuild",
        }
        if info.get("close"):
            row["c_pct"] = round((info["close"] / pc - 1) * 100, 2)
        exact = None
        if use_minute:
            kl = _ac_min_klines(secid)
            fkl = _ac_fflow_min_any(secid) if kl else []
            exact = _ac_auction_from_bars(kl, fkl, day_dash) if kl else None
        if exact and exact.get("amt"):
            row.update({"price": exact["price"], "amt": exact["amt"], "vol": exact["vol"],
                        "main_net": exact.get("main_net"), "bar": exact["bar"],
                        "net_src": "em-min" if exact.get("main_net") is not None else None})
        else:
            # 腾讯 m1 窗口仅约最近 4 个交易日，更早日期直接跳过（省一次无效请求）
            if not AC_TX_MIN_DAY[0] or day_dash >= AC_TX_MIN_DAY[0]:
                tx = _ac_tx_firstbar(c, day_dash)
                if tx and tx.get("amt"):
                    row["amt"] = tx["amt"]
                    # 腾讯首bar＝纯竞价成交额（2026-11-13 原站 11 样本校准一致）
                    row["bar"] = "tx-auction"
            if row.get("main_net") is None:
                sn = _ac_sina_main_net(c, day_dash)
                if sn is not None:
                    row["main_net"] = sn
                    row["net_src"] = "sina-day"
        rows["%d.%s" % (row["mkt"], c)] = row
    return rows


def _ac_rebuild_day(day_dash, deep=False, hs_a=None):
    """重建 day_dash 竞价终值 + 四策略命中（幂等：已达目标质量则跳过）。
    quality 目标：东财分钟可用 → rebuild-exact；否则 rebuild-approx；deep 追加全市场抢筹候选。
    返回 {"status": ok/skip/err, "quality":..., "count":..., "note":...}。"""
    with AC_REBUILD_LOCK:
        try:
            market = _json_load(os.path.join(AC_MARKET_DIR, day_dash + ".json"), {})
            q = _ac_market_quality(market)
            # 东财分钟链路可用性（熔断打开＝不可用）
            em_ok = not _up_circuit_open("push2his.eastmoney.com")
            if em_ok:
                _ac_calibrate()
                em_ok = AC_BAR["mode"] in ("explicit", "first_bar", "plus1min")
            target = "rebuild-exact" if em_ok else "rebuild-approx"
            # main_net 覆盖自愈：rebuild-approx 文件建成时若新浪被限流（主力净额整批缺失），
            # 原地补 main_net（不重建整文件，避免反复擦除已补好的数据）；上游不可用则本轮
            # 跳过破坏性重建，nurse 下一周期重试（2026-11-17：88 行 main_net 全空导致
            # 每日一票/二炮退化为竞价额近似、抢筹=0，deep 重建每 5 分钟擦除一次回填）。
            if (q == "rebuild-approx" and not em_ok
                    and market.get("rv") == AC_RULE_VERSION
                    and market.get("quality") == "rebuild-approx"):
                rows_ = market.get("rows") or {}
                missing = [r for r in rows_.values() if r.get("main_net") is None]
                if rows_ and len(missing) > max(1, int(len(rows_) * 0.2)):
                    filled = 0
                    for r in missing:
                        sn = _ac_sina_main_net(r.get("c"), day_dash)
                        if sn is not None:
                            r["main_net"] = sn
                            r["net_src"] = "sina-day"
                            filled += 1
                        time.sleep(0.1)
                    if filled:
                        market["main_net_filled"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        with AC_LOCK:
                            _json_save(os.path.join(AC_MARKET_DIR, day_dash + ".json"), market)
                        _ac_compute_picks(day_dash)
                        return {"status": "ok", "quality": "rebuild-approx",
                                "count": len(rows_), "note": "main_net backfill %d/%d" % (filled, len(missing))}
                    if not deep:
                        return {"status": "skip", "quality": q, "count": len(rows_),
                                "note": "main_net pending %d（新浪暂不可用）" % len(missing)}
                    # deep 需要新增抢筹候选 → 放行整文件重建；旧 main_net 由下方继承逻辑保护，不丢
            if q in ("live",) or (q == "rebuild-exact" and not deep):
                return {"status": "skip", "quality": q, "count": market.get("count")}
            if q == "rebuild-exact" and target == "rebuild-approx":
                return {"status": "skip", "quality": q, "count": market.get("count")}   # 不降级
            if deep and q == "live":
                return {"status": "skip", "quality": q, "count": market.get("count")}   # 实时采集已全覆盖
            # 真·重建产物（显式 quality=rebuild-approx、规则版本最新）且无升级空间才跳过；
            # 盘中误存的 live（降级）与 rv 过期（口径改过，如 prev 修复）必须重跑
            if (q == "rebuild-approx" and not deep and not em_ok
                    and market.get("quality") == "rebuild-approx"
                    and market.get("rv") == AC_RULE_VERSION):
                return {"status": "skip", "quality": q, "count": market.get("count")}
            prev = _ac_prev_trade_date(day_dash)
            zt = _ac_zt_pool_norm(prev) if prev else {}
            zt_today = _ac_zt_pool_norm(day_dash)
            zb_today = _ac_zb_pool_norm(day_dash)
            if hs_a is None:
                hs_a = _ac_hs_a_snapshot() if day_dash == time.strftime("%Y-%m-%d") else {}
            cands = {}
            # 池内候选（昨日涨停 ∪ 当日涨停 ∪ 当日炸板）：一字/每日一票/二炮精确候选
            for c, meta in zt.items():
                if _sc_ok_code(c):
                    cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                "name": meta.get("name") or c, "theme": meta.get("hy") or "",
                                "lbc": meta.get("lbc"), "src": "rebuild-pool"}
            for c, meta in zt_today.items():
                if _sc_ok_code(c) and c not in cands:
                    cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                "name": meta.get("name") or c, "theme": meta.get("hy") or "",
                                "src": "rebuild-pool"}
            for c in zb_today:
                if _sc_ok_code(c) and c not in cands:
                    cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                "name": zb_today[c].get("name") or c, "theme": "",
                                "src": "rebuild-zb"}
            # 前日炸板池（弱转强首板的「弱」源）：任意开级收录，避免 <2% 开级的弱板股漏出候选
            zb_prev_pool = _ac_zb_pool_norm(prev) if prev else {}
            for c, meta in zb_prev_pool.items():
                if _sc_ok_code(c) and c not in cands:
                    cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                "name": meta.get("name") or c, "theme": "",
                                "src": "rebuild-zb-prev"}
            # deep 候选（全市场高开≥2%）：抢筹池覆盖（原站抢筹不限昨日涨停）。
            # 当日优先用 hs_a 全市场快照（即时全量）；历史日用 opens 日K缓存。
            deep_added = 0
            if deep:
                if hs_a:
                    for c, s in hs_a.items():
                        if not _sc_ok_code(c) or c in cands:
                            continue
                        if not _ac_ok_stock({"n": s.get("name") or c}):
                            continue
                        pct = (s["open"] / s["prev"] - 1) * 100 if s["prev"] > 0 else 0
                        if pct >= AC_GRAB_MIN_PCT and pct < 9.8:
                            cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                        "name": s.get("name") or c, "theme": "",
                                        "src": "rebuild-deep"}
                            deep_added += 1
                else:
                    rec = _json_load(AC_OPENS_PATH, None)
                    opens = rec.get("data") if isinstance(rec, dict) else {}
                    for c, row in _ac_deep_candidates(day_dash, opens).items():
                        if not _sc_ok_code(c) or c in cands:
                            continue
                        pct = row[2]
                        if pct >= 9.8:
                            continue
                        cands[c] = {"open": None, "prev": None, "close": None, "vol": None,
                                    "name": _ac_all_codes().get(c) or c, "theme": "",
                                    "src": "rebuild-deep"}
                        deep_added += 1
            if not cands:
                return {"status": "err", "why": "no candidates (pool fetch failed?)"}
            # 幂等加固：deep 候选未变化（现有文件已含全部候选）时不跑破坏性重建——
            # 否则每 5 分钟整文件重建会擦掉已回填的 main_net（2026-11-17 17:57 事故）。
            if (deep and q == "rebuild-approx" and not em_ok
                    and market.get("quality") == "rebuild-approx"
                    and market.get("rv") == AC_RULE_VERSION):
                old_keys = set((market.get("rows") or {}).keys())
                if old_keys and all(
                        ("%d.%s" % (1 if c[0] in "69" else 0, c)) in old_keys for c in cands):
                    return {"status": "ok", "quality": "rebuild-approx",
                            "count": len(old_keys), "note": "candidates covered, skip rebuild"}
            # 补价格数据：优先 hs_a（当日全市场），历史用新浪日K（池内+deep 才拉，deep 直接用 opens 缓存价）
            opens_rec = _json_load(AC_OPENS_PATH, None)
            opens = opens_rec.get("data") if isinstance(opens_rec, dict) else {}
            for c, info in cands.items():
                if hs_a and c in hs_a:
                    info.update({"open": hs_a[c]["open"], "prev": hs_a[c]["prev"],
                                 "close": hs_a[c]["close"], "vol": None})
                elif c in opens and day_dash in opens[c]:
                    row = opens[c][day_dash]
                    info.update({"open": row[0], "prev": row[1], "close": row[2], "vol": row[3]})
                else:
                    dm = _ac_sina_daily_map(c, 30)
                    dl = sorted(dm.keys())
                    if day_dash in dm:
                        j = dl.index(day_dash)
                        info.update({"open": dm[day_dash]["open"],
                                     "prev": dm[dl[j - 1]]["close"] if j > 0 else None,
                                     "close": dm[day_dash]["close"], "vol": dm[day_dash]["vol"]})
            cands = {c: i for c, i in cands.items() if i.get("open") and i.get("prev")}
            if not cands:
                return {"status": "err", "why": "no price data"}
            rows = _ac_build_rows(day_dash, cands, hs_a, use_minute=em_ok)
            # 继承旧文件已回填的 main_net（同日同码口径不变）：重建失败/限流时不丢已有数据
            if not em_ok:
                old_rows = market.get("rows") or {}
                for r in rows.values():
                    if r.get("main_net") is None:
                        o = old_rows.get("%d.%s" % (r["mkt"], r["c"]))
                        if o and o.get("main_net") is not None:
                            r["main_net"] = o["main_net"]
                            r["net_src"] = o.get("net_src") or "sina-day"
            # deep 候选的抢筹门槛预筛（竞价额近似/精确≥800万），控制资金流请求量
            if deep:
                keep = {}
                for k, r in rows.items():
                    if r["src"] != "rebuild-deep":
                        keep[k] = r
                        continue
                    if isinstance(r.get("amt"), (int, float)) and r["amt"] >= AC_GRAB_MIN_AMT:
                        keep[k] = r
                rows = keep
            # 流通值：hs_a 快照免费填充（当日）；历史日的 qt 逐股查询延迟到 rank 命中行时惰性计算
            for r in rows.values():
                if r.get("float_mv") is None and hs_a and r["c"] in hs_a:
                    r["float_mv"] = hs_a[r["c"]].get("float_mv")
            os.makedirs(AC_MARKET_DIR, exist_ok=True)
            note_bits = ["本地重建（真实开盘价/涨停池候选）"]
            if em_ok:
                note_bits.append("竞价额/主力净额＝东财分钟口径（11-13 样本校准）")
            else:
                note_bits.append("竞价额＝腾讯首bar近似；主力净额＝新浪全日口径近似（东财限流，恢复后自动升级）")
            if deep_added:
                note_bits.append("deep 候选 +%d" % deep_added)
            # 当日锁透传（2026-12-02）：重建若是已锁当日（盘后升级），保留 locked 不解锁
            _lock = bool((_json_load(os.path.join(AC_MARKET_DIR, day_dash + ".json"), {}) or {}).get("locked"))
            _newmkt = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "final": bool(em_ok),
                       "count": len(rows), "quality": "rebuild-exact" if em_ok else "rebuild-approx",
                       "rows": rows, "note": "；".join(note_bits), "rv": AC_RULE_VERSION}
            if _lock:
                _newmkt["locked"] = True
            # 防抖（2026-12-02）：东财限流期近似口径（新浪全日主力净额）盘中会持续累积更新，
            # 每周期重算 picks 会让「刷新不断换票」重现。新构建未改善（仍 rebuild-approx）且
            # picks 已出（rv 匹配）且非已锁文件 → 跳过落盘+重算；仅当东财恢复升级为
            # rebuild-exact、或 picks 缺失时才重写并重算，升级后自动重排到精确口径
            if not em_ok and not _lock:
                _oldm = _json_load(os.path.join(AC_MARKET_DIR, day_dash + ".json"), {}) or {}
                if _ac_market_quality(_oldm) == "rebuild-approx":
                    try:
                        _rec = (_json_load(AC_PICKS_PATH, {}) or {}).get(day_dash) or {}
                        _have = bool(_rec.get("picks")) and _rec.get("rv") == AC_RULE_VERSION
                    except Exception:  # noqa: BLE001
                        _have = False
                    if _have:
                        sys.stderr.write("[ac-nurse] rebuild %s skip churn-approx "
                                         "(picks 已出，东财限流；升级精确口径后自动重算)\n" % day_dash)
                        return {"status": "skip-churn", "quality": "rebuild-approx", "count": len(rows)}
            _json_save(os.path.join(AC_MARKET_DIR, day_dash + ".json"), _newmkt)
            _ac_compute_picks(day_dash)
            sys.stderr.write("[ac-nurse] rebuild %s quality=%s count=%d deep+%d\n"
                             % (day_dash, "rebuild-exact" if em_ok else "rebuild-approx",
                                len(rows), deep_added))
            return {"status": "ok", "quality": "rebuild-exact" if em_ok else "rebuild-approx",
                    "count": len(rows)}
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[ac-nurse] rebuild %s err %s\n" % (day_dash, e))
            return {"status": "err", "why": str(e)}


def _ac_fill_close_pct(day_dash):
    """刷新当日 picks 命中行的现涨幅 c_pct＝当日（收盘/盘中最新）相对昨收的涨幅（东财 ulist
    限流时用新浪日K）。幂等：按新浪日K close/prevclose 重算，值不变则不落盘。
    （2026-12-15 修：原「只补 c_pct 为 None」会漏掉建仓时已按竞价开盘价预填的 c_pct，
    导致现涨幅一直卡在竞价值（如西安饮食 5.47%）而非真实收盘值。）"""
    with AC_LOCK:
        allp = _json_load(AC_PICKS_PATH, {})
    rec = allp.get(day_dash) or {}
    picks = rec.get("picks") or {}
    changed = False
    for sid, items in picks.items():
        for it in items:
            c = it.get("c")
            if not c:
                continue
            dm = _ac_sina_daily_map(c, 30)
            if day_dash not in dm:
                continue
            dl = sorted(dm.keys())
            j = dl.index(day_dash)
            if j > 0 and dm[dl[j - 1]]["close"] > 0:
                new = round((dm[day_dash]["close"] / dm[dl[j - 1]]["close"] - 1) * 100, 2)
                if it.get("c_pct") != new:
                    it["c_pct"] = new
                    changed = True
    if changed:
        rec["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        allp[day_dash] = rec
        with AC_LOCK:
            _json_save(AC_PICKS_PATH, allp)


def _ac_nurse_save(day, results):
    try:
        rec = _json_load(AC_NURSE_PATH, {}) or {}
        log = rec.get("log") or []
        log.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "day": day, "results": results})
        _json_save(AC_NURSE_PATH, {"log": log[-60:],
                                   "bar": AC_BAR, "running": AC_NURSE.get("running", False)})
    except Exception:  # noqa: BLE001
        pass


def _ac_nurse_loop():
    """竞价猎龙数据自愈线程（Part12b）：
    · 交易日 9:28:30 后：当日兜底（实时采集失败/旧口径 → 东财实时重试 → 重建）；
    · 盘后/非交易时段：最近 AC_HIST_DAYS 个交易日历史回补 + 全市场开盘缓存 bootstrap +
      deep 抢筹候选 + 东财恢复后的精确升级；
    · 9:15–9:28:30 不干预实时采集；所有重建串行、幂等、限速。"""
    AC_NURSE["running"] = True
    while True:
        day = time.strftime("%Y-%m-%d")
        results = []
        try:
            now = time.localtime()
            t = now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec
            wd = now.tm_wday
            in_live = (wd <= 4 and 33300 <= t <= 34110)      # 9:15–9:28:30 实时采集窗口，不干预
            in_session = (wd <= 4 and 34110 < t <= 54800)    # 盘中
            after_open = wd <= 4 and t >= 34110
            off_hours = wd >= 5 or t >= 54800 or t < 33300   # 盘后 / 周末 / 早间
            # ---- 当日兜底（交易日 9:28:30 后）----
            if after_open and not in_live:
                p = os.path.join(AC_MARKET_DIR, day + ".json")
                m = _json_load(p, {}) or {}
                q = _ac_market_quality(m)
                if q in ("", "backfill-sina", "rebuild-approx") and not m.get("locked"):
                    # 东财实时口径只在竞价窗口（9:30 前）内可用：盘中 clist 的
                    # f2/f3/f6 是盘中值，落库会污染竞价口径（2026-11-17 11:25 事故）。
                    pulled = False
                    if t < 34200 and not _up_circuit_open("push2.eastmoney.com"):
                        try:
                            rows = _ac_market_pull()
                            if rows and _ac_rows_live(rows):
                                os.makedirs(AC_MARKET_DIR, exist_ok=True)
                                with AC_LOCK:
                                    _json_save(p, {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                                   "final": True, "count": len(rows),
                                                   "quality": "live", "rows": rows})
                                _ac_compute_picks(day)
                                results.append("today:live-%d" % len(rows))
                                pulled = True
                        except Exception as e:  # noqa: BLE001
                            sys.stderr.write("[ac-nurse] today live-pull %s\n" % e)
                    if not pulled:
                        st = _ac_rebuild_day(day, deep=False)
                        results.append("today:%s" % st.get("status"))
                        # 盘中（≥9:35）也补抢筹候选（幂等：候选已覆盖则秒跳；main_net 待补不挡 deep）
                        if off_hours or t >= 34500:
                            st2 = _ac_rebuild_day(day, deep=True)
                            results.append("today-deep:%s" % st2.get("status"))
                    # 新浪实时主力代理回填（东财限流 main_net 缺失 → ssggzj；幂等，覆盖充分即跳过；
                    # capture-fail 不落 results（避免每周期刷屏），只在 stderr 留痕）
                    try:
                        sf = _ac_sina_ff_fill_if_needed(day)
                        if sf and sf != "capture-fail":
                            results.append("today-sinaff:%s" % sf)
                    except Exception as e:  # noqa: BLE001
                        sys.stderr.write("[ac-nurse] sinaff %s\n" % e)
                    _ac_fill_close_pct(day)
                    # 当日首个结果已定局 → 锁市场文件（2026-12-01，12-02 恢复无条件）：
                    # 用户要求「9:25 出结果即定死，当天不再变动」——不管 live 还是近似(rebuild-approx)
                    # 都锁。东财限流日锁 9:25:30 的竞价快照（本地/云端同快照 → 选股收敛一致），
                    # 不再盘中升级重排（选择稳定优先于口径升级）。
                    with AC_LOCK:
                        mm = _json_load(p, {}) or {}
                        if mm and not mm.get("locked"):
                            mm["locked"] = True
                            _json_save(p, mm)
                elif m.get("locked") and q in ("rebuild-approx", "backfill-sina"):
                    # 2026-12-15 用户拍板：锁定档若主力净额仍缺失（限流早晨近似档锁死）→
                    # 放行 main_net 回填 + 全量重排（口径优先：main_net 补齐后 5 卡全按主力净额重排，
                    # 抢筹不再空一整天）。_ac_sina_ff_fill_if_needed 幂等：main_net 覆盖 >80% 即跳过，
                    # 回填后重算 picks（一次定局，之后不再 churn）。
                    try:
                        sf = _ac_sina_ff_fill_if_needed(day)
                        if sf and sf != "capture-fail":
                            results.append("locked-sinaff:%s" % sf)
                    except Exception as e:  # noqa: BLE001
                        sys.stderr.write("[ac-nurse] locked-sinaff %s\n" % e)
                    # 现涨幅 c_pct 也按新浪日K 刷新（锁定日同样要，避免卡在竞价值；幂等）
                    try:
                        _ac_fill_close_pct(day)
                    except Exception as e:  # noqa: BLE001
                        sys.stderr.write("[ac-nurse] locked-close-pct %s\n" % e)
            # ---- 9:25:30 提前兜底：竞价已撮合定局，实时链路失效（东财限流）时不等 9:28:30+ 的
            # 周期（11-19/11-20 曾拖到 9:37–9:42 才出数据），立即建池内兜底文件；
            # 东财正常时 live 文件已在（quality=live）→ 自动跳过 ----
            if in_live and t >= 33930:
                p2 = os.path.join(AC_MARKET_DIR, day + ".json")
                q2 = _ac_market_quality(_json_load(p2, {}) or {})
                if q2 in ("", "backfill-sina"):
                    st = _ac_rebuild_day(day, deep=False)
                    results.append("today-early:%s" % st.get("status"))
                    if st.get("status") == "ok":
                        # 9:25:30 竞价定局即锁当日（12-02 恢复无条件）：live/近似都锁，
                        # 出结果即定死、当天不再变动；东财限流日锁 9:25:30 竞价快照（双端同快照→选股一致）
                        with AC_LOCK:
                            mm = _json_load(p2, {}) or {}
                            if mm and not mm.get("locked"):
                                mm["locked"] = True
                                _json_save(p2, mm)
            # ---- 历史回补 / 升级（盘后）----
            if off_hours and not in_live:
                days = _ac_recent_trade_days(AC_HIST_DAYS)
                # 早间（9:15 前）且当日市场文件缺失 → 历史环让路（它会独占 20+ 分钟，
                # 11-19 服务 9:14 启动时正是它把当日兜底拖到 9:42）
                hist_blocked = t < 33300 and _ac_market_quality(
                    _json_load(os.path.join(AC_MARKET_DIR, day + ".json"), {}) or {}) in ("", "backfill-sina")
                if days and not hist_blocked:
                    # 腾讯 m1 窗口下限（最近 4 个交易日的最早一天）
                    try:
                        AC_TX_MIN_DAY[0] = _ac_recent_trade_days(4)[0]
                    except Exception:  # noqa: BLE001
                        AC_TX_MIN_DAY[0] = None
                    # 第一轮：池内重建（快：约百只/日，真实开盘价+涨停炸板池）
                    for d in days:
                        m = _json_load(os.path.join(AC_MARKET_DIR, d + ".json"), {}) or {}
                        q = _ac_market_quality(m)
                        if m.get("locked"):
                            continue   # 已锁定的当日文件不重建/升级（选择已定局，2026-12-01）
                        if q in ("", "backfill-sina"):
                            st = _ac_rebuild_day(d, deep=False)
                            results.append("%s:%s" % (d[5:], st.get("status")))
                        elif q == "rebuild-approx":
                            # 东财恢复后自动升级为精确口径
                            if not _up_circuit_open("push2his.eastmoney.com"):
                                st = _ac_rebuild_day(d, deep=False)
                                results.append("%s-up:%s" % (d[5:], st.get("status")))
                        # picks 缺失/规则版本过期补算（纯本地：market 文件在）
                        if q:
                            with AC_LOCK:
                                have = _json_load(AC_PICKS_PATH, {})
                            if d not in have or have[d].get("rv") != AC_RULE_VERSION:
                                try:
                                    _ac_compute_picks(d)
                                    results.append("%s:picks-fixed" % d[5:])
                                except Exception as e:  # noqa: BLE001
                                    results.append("%s:picks-err %s" % (d[5:], e))
                        _ac_fill_close_pct(d)
                    # 全市场开盘缓存（抢筹深筛基础）：未覆盖完全则 bootstrap（慢，逐股日K）
                    codes = _ac_all_codes()
                    rec = _json_load(AC_OPENS_PATH, None)
                    data = rec.get("data") if isinstance(rec, dict) and isinstance(rec.get("data"), dict) else {}
                    need_days = set(days) - set(rec.get("days") or []) if isinstance(rec, dict) else set(days)
                    if codes and (need_days or len(data) < len(codes) * 0.98):
                        done, _cov = _ac_opens_bootstrap(days, codes)
                        results.append("opens:%s" % ("done" if done else "partial"))
                    # 第二轮：deep 补抢筹候选（全市场高开≥2%）
                    for d in days:
                        if (_json_load(os.path.join(AC_MARKET_DIR, d + ".json"), {}) or {}).get("locked"):
                            continue   # 已锁定的当日不参与 deep 重排名
                        st = _ac_rebuild_day(d, deep=True)
                        if st.get("status") == "ok":
                            results.append("%s-deep:%s" % (d[5:], st.get("status")))
            if results:
                sys.stderr.write("[ac-nurse] %s\n" % " | ".join(results))
            _ac_nurse_save(day, results)
            # 周期末预热胜率缓存（新浪兜底路径较慢，避免看板首次访问被拖慢）
            try:
                for s in AC_STRATEGIES:
                    _ac_win_stats(day, s["id"])
            except Exception:  # noqa: BLE001
                pass
            # 交易时段（9:15–15:13）4 分钟一轮：当日兜底/deep/升级要快；盘外维持 15 分钟
            busy = (wd <= 4 and 33300 <= t <= 54800)
            time.sleep(240 if (results or busy) else 900)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[ac-nurse] loop %s\n" % e)
            _ac_nurse_save(day, ["loop-err:" + str(e)])
            time.sleep(120)


AC_NURSE["running"] = False


API_ROUTES = {
    "/api/kline": (api_kline, "application/json; charset=utf-8", False),
    "/api/ktrends": (api_ktrends, "application/json; charset=utf-8", False),
    "/api/hq": (api_hq, "application/json; charset=utf-8", False),
    "/api/stock/snapshot": (api_stock_snapshot, "application/json; charset=utf-8", True),
    "/api/stock/ffmin": (api_stock_ffmin, "application/json; charset=utf-8", True),
    "/api/stock/ffday": (api_stock_ffday, "application/json; charset=utf-8", True),
    "/api/stock/klineturnover": (api_stock_klineturnover, "application/json; charset=utf-8", True),
    "/api/stock/chips": (api_stock_chips, "application/json; charset=utf-8", True),
    "/api/stock/block": (api_stock_block, "application/json; charset=utf-8", True),
    "/api/stock/lhb": (api_stock_lhb, "application/json; charset=utf-8", True),
    "/api/stock/search": (api_stock_search, "application/json; charset=utf-8", True),
    "/api/market/rank": (api_market_rank, "application/json; charset=utf-8", True),
    "/api/market/volume": (api_market_volume, "application/json; charset=utf-8", True),
    "/api/market/boards": (api_market_boards, "application/json; charset=utf-8", True),
    "/api/market/boardstocks": (api_market_boardstocks, "application/json; charset=utf-8", True),
    "/api/market/picks": (api_market_picks, "application/json; charset=utf-8", True),
    "/api/market/changes": (api_market_changes, "application/json; charset=utf-8", True),
    "/api/stock/changes": (api_stock_changes, "application/json; charset=utf-8", True),
    "/api/stock/mxdark": (api_stock_mxdark, "application/json; charset=utf-8", True),
    "/api/stock/mxdarkhist": (api_stock_mxdarkhist, "application/json; charset=utf-8", True),
    "/api/stock/ztpool": (api_stock_ztpool, "application/json; charset=utf-8", True),
    "/api/stock/screener": (api_stock_screener, "application/json; charset=utf-8", True),
    "/api/market/theme": (api_market_theme, "application/json; charset=utf-8", True),
    "/api/market/linkage": (api_market_linkage, "application/json; charset=utf-8", True),
    "/api/stock/quotes": (api_stock_quotes, "application/json; charset=utf-8", True),
    "/api/sector/list": (api_sector_list, "application/json; charset=utf-8", True),
    "/api/sector/ffmin": (api_sector_ffmin, "application/json; charset=utf-8", True),
    "/api/sector/ffcurves": (api_sector_curves, "application/json; charset=utf-8", True),
    "/api/auction/watch": (api_auction_watch, "application/json; charset=utf-8", True),
    "/api/stock/auction": (api_stock_auction, "application/json; charset=utf-8", True),
    "/api/auction/board": (api_auction_board, "application/json; charset=utf-8", True),
    "/api/auction/rows": (api_auction_rows, "application/json; charset=utf-8", True),
    "/api/auction/live": (api_auction_live, "application/json; charset=utf-8", True),
    "/api/auction/ticks": (api_auction_ticks, "application/json; charset=utf-8", True),
    "/api/user/mxstate": (api_user_mxstate, "application/json; charset=utf-8", True),
    "/api/margin/daily": (api_margin_daily, "application/json; charset=utf-8", True),
}

STATIC_FILES = {
    "/board.html": ("board.html", "text/html; charset=utf-8"),
    "/design-demo.html": ("design-demo.html", "text/html; charset=utf-8"),   # 设计语言 demo（独立文件）
    "/demo-netflix.html": ("demo-netflix.html", "text/html; charset=utf-8"),
    "/demo-appletv.html": ("demo-appletv.html", "text/html; charset=utf-8"),
    "/demo-google.html": ("demo-google.html", "text/html; charset=utf-8"),
    "/demo-mac.html": ("demo-mac.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/data.js": ("data.js", "application/javascript; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/app-stock.js": ("app-stock.js", "application/javascript; charset=utf-8"),
    "/app-watch.js": ("app-watch.js", "application/javascript; charset=utf-8"),
    "/app-auction.js": ("app-auction.js", "application/javascript; charset=utf-8"),
    "/app-margin.js": ("app-margin.js", "application/javascript; charset=utf-8"),
    "/ui-sample.html": ("ui-sample.html", "text/html; charset=utf-8"),
    "/cumdays.json": ("cumdays.json", "application/json; charset=utf-8"),
    "/alt_netflow.json": ("alt_netflow.json", "application/json; charset=utf-8"),
    "/sw.js": ("sw.js", "application/javascript; charset=utf-8"),
    "/echarts.min.js": ("echarts.min.js", "application/javascript; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    server_version = "ETFBoard/1.0"
    protocol_version = "HTTP/1.1"

    # ---- helpers ---------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _token(self):
        return hmac.new(ARGS.password.encode("utf-8"),
                        b"etf-board-replica-v1", hashlib.sha256).hexdigest()[:24]

    def _authed(self):
        return True   # 访问密码门已按需求关闭：所有页面与接口直接放行

    def _send(self, code, content_type, body, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, obj, code=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, "application/json; charset=utf-8", body, extra_headers)

    def _send_file(self, rel, content_type):
        path = os.path.join(SITE_DIR, rel)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self._send(404, "text/plain; charset=utf-8", b"not found")
            return
        self._send(200, content_type, body)

    # ---- GET -------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        # 上报埋点：与原站一样静默成功即可
        if path == "/api/ping":
            self._send_json({"ok": True})
            return

        if path in API_ROUTES:
            fn, ctype, need_auth = API_ROUTES[path]
            if need_auth and not self._authed():
                self._send_json({"ok": False, "error": "unauthorized"}, 401)
                return
            try:
                payload = fn(qs)
            except Exception as e:  # noqa: BLE001
                # 降级（2026-11-16）：不再硬 502——上游限流/熔断且无 lastgood 时返回 200 + unavailable 标记，
                # 前端各视图按 ok===false 走失败分支（显示「暂不可用」而非整页报错）；参数错误（bad q 类）不带 unavailable。
                msg = str(e)[:200]
                upstream = any(s in msg for s in
                               ("coalesce", "circuit", "upstream", "Remote", "timed out", "404", "502", "Connection"))
                self._send_json({"ok": False, "unavailable": upstream, "error": msg}, 200)
                return
            body = payload if isinstance(payload, bytes) else payload.encode("utf-8")
            self._send(200, ctype, body)
            return

        if path == "/api/verify" :
            self._send_json({"ok": False, "error": "POST only"}, 405)
            return

        # 静态与门禁
        if not self._authed():
            if path in ("/", "/index.html"):
                self._send_file("index.html", "text/html; charset=utf-8")
            else:
                # 与原站一致：未登录跳回登录页
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            return

        if path in ("/", "/board.html"):
            self._send_file("board.html", "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, "image/x-icon", b"")
            return
        if path in STATIC_FILES:
            rel, ctype = STATIC_FILES[path]
            self._send_file(rel, ctype)
            return
        self._send(404, "text/plain; charset=utf-8", b"not found")

    # ---- POST ------------------------------------------------------------
    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path not in ("/api/verify", "/api/admin/mxkey", "/api/user/mxkey", "/api/relay/push"):
            self._send_json({"ok": False, "error": "not found"}, 404)
            return
        try:
            cap = 5000000 if path == "/api/relay/push" else 65536   # 中继包可达数 MB（板块曲线），放宽上限
            n = min(int(self.headers.get("Content-Length", "0") or 0), cap)
            req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            self._send_json({"ok": False, "error": "bad request"}, 400)
            return
        if path == "/api/verify":
            pwd = str(req.get("password", ""))
            if hmac.compare_digest(pwd, ARGS.password):
                cookie = "etf_auth=%s; HttpOnly; Path=/; Max-Age=%d; SameSite=Lax" % (
                    self._token(), 86400 * 30)
                self._send_json({"ok": True}, 200, [("Set-Cookie", cookie)])
            else:
                self._send_json({"ok": False}, 401)
            return
        if path == "/api/admin/mxkey":
            # 管理员注入妙想 key：站点密码校验，key 落数据盘（不进代码包）
            if not hmac.compare_digest(str(req.get("password", "")), ARGS.password):
                self._send_json({"ok": False, "error": "bad password"}, 401)
                return
            k = str(req.get("key", "")).strip()
            if not re.match(r"^em_[A-Za-z0-9_-]{16,90}$", k):
                self._send_json({"ok": False, "error": "key 格式不合法（em_ 开头）"}, 400)
                return
            with MX_KEY_LOCK:
                with open(_wpath("mx_key.txt"), "w", encoding="utf-8") as f:
                    f.write(k + "\n")
                MX_SESSIONS.clear()
            self._send_json({"ok": True, "hint": "管理员 key 已注入数据盘（不随代码包分发）"})
            return
        if path == "/api/relay/push":
            # 本地→云端 数据中继（2026-12-03）：站点密码校验，modules 落数据盘（不进代码包）
            if not hmac.compare_digest(str(req.get("password", "")), ARGS.password):
                self._send_json({"ok": False, "error": "bad password"}, 401)
                return
            mods = req.get("modules")
            clean = {}
            if isinstance(mods, dict):
                for name in RELAY_MODULES:
                    m = mods.get(name)
                    if isinstance(m, dict) and isinstance(m.get("payload"), str):
                        clean[name] = {"ts": float(m.get("ts") or time.time()), "payload": m["payload"]}
            if not clean:
                self._send_json({"ok": False, "error": "no valid modules"}, 400)
                return
            _relay_write(clean)
            # datatransfer：按白名单把数据文件落 /data → 竞价/涨停池/选股器/暗盘 读自己的文件即恢复
            dtw = 0
            dt = clean.get("datatransfer")
            if dt:
                try:
                    dtw = _datatransfer_write(json.loads(dt["payload"]).get("files"))
                except Exception:  # noqa: BLE001
                    pass
            self._send_json({"ok": True, "modules": list(clean.keys()),
                             "datatransfer_files": dtw})
            return
        # /api/user/mxkey：访客自填 key（众包额度），存数据盘
        uid = str(req.get("uid", "")).strip()[:64]
        k = str(req.get("key", "")).strip()
        nm = str(req.get("name", "")).strip()[:20]
        if not re.match(r"^[A-Za-z0-9_-]{8,64}$", uid):
            self._send_json({"ok": False, "error": "bad uid"}, 400)
            return
        if not re.match(r"^em_[A-Za-z0-9_-]{16,90}$", k):
            self._send_json({"ok": False, "error": "key 格式不合法（em_ 开头）"}, 400)
            return
        now = time.time()
        if now - USER_KEY_RATE.get(uid, 0) < 60:
            self._send_json({"ok": False, "error": "操作过于频繁，稍后再试"}, 429)
            return
        # IP 限频（10 次/分钟）+ 总条目上限，防 uid 枚举撑爆数据盘
        ip = self.client_address[0]
        with MX_KEY_LOCK:
            ip_hits = [t for t in IP_MXKEY_RATE.get(ip, []) if now - t < 60]
            if len(ip_hits) >= 10:
                IP_MXKEY_RATE[ip] = ip_hits
                self._send_json({"ok": False, "error": "IP 限频中，稍后再试"}, 429)
                return
            IP_MXKEY_RATE[ip] = ip_hits + [now]
            for old in [u for u, t in USER_KEY_RATE.items() if now - t > 600]:
                USER_KEY_RATE.pop(old, None)
            rec = _user_keys_load()
            if not rec.get(uid) and len(rec) >= USER_KEYS_CAP:
                self._send_json({"ok": False, "error": "共享 key 库已满（%d），不再接受新 key" % USER_KEYS_CAP}, 429)
                return
            USER_KEY_RATE[uid] = now
            rec[uid] = {"key": k, "name": nm, "added": time.strftime("%Y-%m-%d %H:%M")}
            _user_keys_save(rec)
        self._send_json({"ok": True,
                         "hint": "已保存：实时查询走你的 key（本地不限额，妙想侧额度用完自动提示），采得数据入共享库惠及全站"})


def main():
    global ARGS
    ap = argparse.ArgumentParser(description="重点ETF资金看板本地复刻服务")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8021)
    ap.add_argument("--password", default=os.environ.get("ETF_BOARD_PWD", "jinke@dongcai"))
    ARGS = ap.parse_args()

    if not os.path.isdir(SITE_DIR):
        print("缺少 site/ 目录: %s" % SITE_DIR, file=sys.stderr)
        sys.exit(1)

    try:
        os.makedirs(WRITABLE_DIR, exist_ok=True)
    except OSError:
        print("可写目录创建失败（%s），运行期落盘将不可用" % WRITABLE_DIR, file=sys.stderr)
    threading.Thread(target=auction_scheduler, daemon=True,
                     name="auction-scheduler").start()
    threading.Thread(target=_ac_market_scheduler, daemon=True,
                     name="auction-market-scheduler").start()
    threading.Thread(target=netflow_scheduler, daemon=True,
                     name="netflow-scheduler").start()
    threading.Thread(target=margin_scheduler, daemon=True,
                     name="margin-scheduler").start()
    threading.Thread(target=_ac_nurse_loop, daemon=True,
                     name="auction-nurse").start()
    threading.Thread(target=_mx_pending_drain_loop, daemon=True,
                     name="mx-pending-drain").start()
    threading.Thread(target=_sina_sector_ff_loop, daemon=True,
                     name="sina-sector-ticks").start()
    threading.Thread(target=relay_pusher_loop, daemon=True,
                     name="relay-pusher").start()
    threading.Thread(target=_upstream_selfheal_loop, daemon=True,
                     name="upstream-selfheal").start()

    srv = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    print("看板复刻服务已启动: http://%s:%d/  （访问密码: %s）"
          % (ARGS.host, ARGS.port, ARGS.password))
    print("上游: 新浪(分钟K) + 东方财富(行情/资金流/大宗/龙虎榜)  Ctrl+C 退出")
    # 看护循环：深夜断网/休眠时 accept 可能抛 OSError 使整进程退出（exit 1），
    # 这里对 serve_forever 做自动重启（瞬态错误退避 2s 后恢复），Ctrl+C 才真正退出。
    try:
        if ARGS.password == "jinke@dongcai" and IS_CLOUD:
            print("[warn] 云端部署使用默认密码，请经环境变量 ETF_BOARD_PWD 设强密码（/api/admin/mxkey 等管理端点暴露于公网）",
                  file=sys.stderr)
        while True:
            try:
                srv.serve_forever(poll_interval=0.5)
            except KeyboardInterrupt:
                raise
            except OSError as e:
                print("[watchdog] serve_forever 瞬态错误 %s，2s 后恢复监听" % e,
                      file=sys.stderr)
                time.sleep(2)
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
