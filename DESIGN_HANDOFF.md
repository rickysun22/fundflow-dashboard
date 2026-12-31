# 设计交接简报（给 codex）

## 项目
资金流监控台（本地复刻 + 个股暗盘资金查询），Python 标准库单文件服务端 + 纯前端（无构建、无第三方包）。

## 运行
```
python server.py            # http://127.0.0.1:8021（免密）
```
前端全部在 `site/`，服务端按磁盘实时读取（改完 HTML/CSS/JS 刷新即生效；改 server.py 需重启）。

## 目录
| 文件 | 作用 |
|---|---|
| `site/board.html` | **主界面**：左侧 sticky 导航 + 8 个可切换 part（盘中分钟观测/放量信号/日度资金/个股暗盘资金/板块资金流向/异动监控/自选股/涨停信息池），含各模块内联脚本与 ECharts 容器 |
| `site/style.css` | 全局样式（浅色主题、导航、卡片、表格、下拉、chip 等） |
| `site/app.js` + `site/data.js` | part1–3 原站看板逻辑与数据岛（基本原样，慎改） |
| `site/app-stock.js` | part4 个股模块（卡片/分钟资金流/日度/分时图/日K/龙虎榜/竞价卡/今日异动时间线） |
| `site/app-watch.js` | part7 自选股 + part8 涨停信息池（联想添加、连板天梯） |
| `server.py` | 数据层：/api/* 全部代理东财公开接口（带缓存/双通道重试），**接口契约都在注释里** |
| `site/design-demo.html` / `design-showcase.html`、根目录 `_design_demo_template.html` | 早期设计稿/演示页（可作参考，非线上） |

## 必须遵守的约定
- **A股配色：红涨绿跌**（#d93630 红 / #0aa06e 绿），全页统一；
- 所有数字走 `server.py` 的 `/api/*`（东财真实数据 + 服务端缓存），**不要**在前端造假数据；新需求优先找现成接口；
- 分时类图表模式：固定全日 241 格 x 轴（09:30–15:00，午休不留空档），y 轴当日只放大不缩小，线从左往右生长（`drawRt`/`drawFfMin` 已有范式，可照抄）；
- ECharts 6（`site/echarts.min.js`），图表容器隐藏时用 `notMerge` 全量 setOption；
- 导航切换是纯视图切换（不改地址），切 part 会触发 `__onViewShown(id)` 钩子（在 app-stock.js / app-watch.js 里注册）；
- 状态条 tag 类名：`tag`（灰）/ `tag ok`（绿）/ `tag err`（红）/ `tag warn`（黄）。

## 不要碰
`mx_key.txt`（妙想 API key）、`local_cookies.txt`、`data/`（运行时状态：竞价自选/暗盘存储/涨停缓存）、`server_run.log`、`__pycache__/`。

## 数据契约速查（server.py 注释为准）
- 个股：`/api/stock/snapshot|ffmin|ffday|chips|block|lhb|quotes|changes|auction`
- 市场：`/api/market/rank|boards|boardstocks|picks|changes`（changes=28类异动池，按类型独立缓存+合并）
- 板块：`/api/sector/list|ffmin|ffcurves`（ffcurves=强12+弱10 成分股成交额Top10聚合口径，已在状态栏注明"近似口径"）
- 涨停池：`/api/stock/ztpool`
- 字段缩放：fflow kline=当日累计元；异动 info 按类型渲染（sl=手/change=涨速%/price=元，服务端已算好 `txt`）。
