# 资金流监控器 —— 本地复刻 + 个股暗盘资金查询

复刻 `https://etf-fund-flow-board.app.workbuddy.host/` 的内容并重新设计为监控台布局：
**左侧 sticky 导航栏**（①②③ + 个股暗盘资金入口卡片），主区域**纯功能切换**（点导航/卡片
就地切换视图，地址不变），切换后自动广播 resize 让图表重排版。

## 运行

```bash
python server.py                # 默认 http://127.0.0.1:8021 ，访问密码 jinke@dongcai
python server.py --port 9000 --host 0.0.0.0 --password 你的密码
```

- 仅依赖 Python 3.8+ 标准库，无第三方包；Windows 自带 `curl.exe` 作为上游兜底通道。
- 浏览器打开 `http://127.0.0.1:8021/` → 输入密码 → 进入看板。

## 目录结构

```
server.py        服务端：密码门 + 静态服务 + /api/* 上游代理（缓存/重试/双通道）
site/
  index.html     登录页
  board.html     看板页：左侧导航（①②③ + 个股暗盘入口卡片）+ 四个可切换视图 + 视图切换脚本
  style.css      左侧导航布局 + 视图切换 + 查询模块样式
  data.js        原站静态数据岛（initData/cmpData/dailyData/broadData/cumData 等，原样）
  app.js         原站看板逻辑（原样，未改动）
  app-stock.js   个股暗盘资金模块逻辑
  cumdays.json   原站分钟累计历史（对比日期下拉用）
  echarts.min.js ECharts 6.0.0（同源托管）
  sw.js          原站 Service Worker（兜底登录页缓存）
app.js / data.js 等（根目录）＝ 抓取自原站的原始备份
```

## 接口与上游对照

| 本地接口 | 上游 | 说明 |
|---|---|---|
| `POST /api/verify` | — | 密码校验，下发 `etf_auth` HttpOnly Cookie（30天） |
| `GET /api/kline` | 新浪 `CN_MarketDataService.getKLineData` | 1分钟K，`day/close/amount` 原样透传（与原站同源同格式） |
| `GET /api/ktrends` | 新浪（并发21路） | 批量分时，投影 `{day, close, amount}` |
| `GET /api/hq` | 东财 `push2 /api/qt/ulist.np/get` (fltt=2) | 实时快照 f2/f3/f6/f12/f14/f18 |
| `GET /api/stock/search` | 东财 `searchapi /api/suggest/get` | 代码/简称联想 → QuoteID(secid) |
| `GET /api/stock/snapshot` | 东财 `push2 /api/qt/stock/get` (fltt=2) | f43现价/f48成交额/f168换手/f50量比/f60昨收/f116总市值/f170涨跌幅 |
| `GET /api/stock/ffmin` | 东财 `push2 /api/qt/stock/fflow/kline/get` (klt=1) | 分钟资金流：**当日累计值**（主力/小/中/大/超大单，元） |
| `GET /api/stock/ffday` | 东财 `push2his /api/qt/stock/fflow/daykline/get` (klt=101) | 日度资金流历史（默认120日，含收盘价/涨跌幅） |
| `GET /api/stock/block` | 东财 datacenter `RPT_DATA_BLOCKTRADE` | 大宗交易：DEAL_VOLUME=股、DEAL_AMT=元、PREMIUM_RATIO=% |
| `GET /api/stock/lhb` | 东财 datacenter `RPT_DAILYBILLBOARD_DETAILSNEW` | 龙虎榜记录（前端过滤近一年） |
| `GET /api/stock/mxdark` | 东财妙想 MCP `mx_stocks_screener` | **暗盘资金**单日值（东财APP专有口径）：流式HTTP JSON-RPC，`em_api_key` 见 `mx_key.txt`，「净流入/净流出」双问法（NLP 会降级为方向筛选），query 必须显式带交易日期；缓存 900s |
| `GET /api/stock/mxdarkhist` | 同上 | 近 N 日暗盘序列：本地持久化 `mx_dark_store.json`（每股票每日期只消耗一次妙想额度），缺失日期串行补采（单次上限 10 日 = 20 条 query） |
| `GET /api/market/rank` | 东财 `push2 /api/qt/clist/get` | 全市场个股资金流排行（移植自 anpan-self/data_source.py）；缓存 30s |
| `GET /api/market/boards` | 同上 | 行业/概念板块暗盘 TOP；缓存 60s |
| `GET /api/market/boardstocks` | 同上 | 板块成分股资金流（BK 代码下钻）；缓存 60s |
| `GET /api/market/picks` | 同上 | 大涨候选：涨幅 + max(0,主力净占比)×2（原项目打分公式）；缓存 60s |

所有上游请求：UA/Referer 伪装 + urllib→curl 双通道交替重试（东财 WAF 会间歇性掐断
python-urllib 的 TLS 指纹；Windows curl 的 schannel 指纹可通过）+ 按接口分级缓存
（hq/快照 10s，分钟K 30s，分钟资金流 60s，日度资金流 120s，大宗/龙虎榜 10min，联想 10min）。

## 第四部分 · 个股暗盘资金查询 —— 设计说明

### 「暗盘资金」口径

A股没有交易所认可的暗盘，本模块取三个**可观测**的大资金口径：

1. **主力资金流**＝超大单+大单净流入（Level-1 逐笔拆单推算，Choice 同源）
   - 分钟图：红/绿柱＝每分钟主力净流入（由当日累计值差分），橙线＝当日累计
   - 日度图：红/绿柱＝日主力净流入，橙线＝区间累计，灰虚线＝收盘价（右轴）
2. **大宗交易**（场外协议成交）：最近90笔明细 + 汇总 chips（合计成交额/平均折溢价/折价占比）
3. **龙虎榜席位**：近一年上榜记录（原因/涨跌幅/买卖/净额/解读）

### 交互

- 搜索框支持 6 位代码与简称模糊联想（东财 suggest），↑↓ 选择、回车查询；
- 概览卡：现价、成交额、换手率、总市值 + **资金框一分为二**——
  上排「今日/5日/10日明盘流入」（公开口径主力资金流），下排「今日/5日/10日暗盘流入」（妙想暗盘，
  首次查询某股会后台补采近 10 个交易日 ≈ 20 条妙想 query，之后走本地存储 `mx_dark_store.json` 秒出）；
- 分钟资金流图叠加**当日分时价格线**（新浪分钟K，缺数据自动降级）；日度图叠收盘价虚线；
- **主力资金流向趋势**（分钟 tab 顶部）：蓝线可切换「主力净流入（万元）/ 主力净流入（含暗盘）」，
  黄线为股价。含暗盘线 = 主力累计 + 当日暗盘总量（妙想）**按分钟成交额占比分摊**（估算口径，
  tooltip 已注明）；暗盘数据未到位时「含暗盘」选项自动禁用；
- Tab 切换 分钟/日度/大宗/龙虎榜 四视图（隐藏容器切换，切回自动 resize）；
- 上次查询个股存 localStorage，回访自动恢复；
- 盘中（9:15–15:05 交易日）每 60s 自动刷新快照与分钟资金流；
- 部分接口失败时状态栏如实提示哪几项失败（可点「查询」重试），不影响已成功的面板。

### 市场暗盘资金流（独立视图，侧栏⑥）

全市场排行 + 下钻：行业/概念板块暗盘 TOP12（点击下钻成分股 TOP15）、个股暗盘 TOP20、
大涨候选 TOP15（原项目打分公式：涨幅 + max(0,主力净占比)×2）；点击任意个股行
自动跳到「个股暗盘资金」查询该股（含妙想暗盘卡）。

### 数据一致性

- 「今日明盘流入」与「日度图最后一根柱」同源（东财日度资金流），与分钟累计尾值互相印证；
- 东财分钟资金流返回的是**当日累计净流入**，前端已做差分得到每分钟净流入；
- 卡片 5日/10日汇总基于日度 `main`（元）求和后 /1e8 换算为亿；暗盘序列由妙想返回值
  解析后直接以亿元存储，汇总不再二次换算。

### 已知边界

- 东财 push2/push2his 在部分网络（尤其海外/深夜）会限流：表现为 RemoteDisconnected/空响应，
  server 已用 curl 通道 + 多镜像 + 重试缓解；若仍失败，状态栏会明示，稍后重试即可。
- 龙虎榜/大宗为 T-1 更新口径；当日大宗交易当晚才会在东财数据中心出现。
- 「暗盘」若指港股上市前暗盘交易，则本模块口径不适用（那是另一套数据源）。
