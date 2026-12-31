# ETF 资金看板 · 公网部署手册（ZCode Sites）

> 交接文档：供任何 AI 助手（Codex/ZCode）或人执行。项目：`etf-board-replica/`（纯标准库 Python 单文件服务 + 静态前端，无第三方依赖）。

## 0. 前置

- **node 不在 PATH**，用这个绝对路径：
  `C:\Users\ricky.sun\AppData\Local\Programs\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\node\bin\node.exe`
- CLI 脚本：
  `C:\Users\ricky.sun\.zcode\cli\plugins\cache\zcode-plugins-official\zcode-site\0.4.2\scripts\zcode-site.mjs`
- 需要 ZCode 桌面端已登录（同机同用户运行即可复用登录态）；部署消耗**用户账号的 Sites 配额**（2026-11-12 曾因配额 3605 被挡，等周期重置）。
- 下文 `$CLI` = 上面 node + 脚本两个路径的组合。

## 1. 部署现状（2026-11-26 更新）

**站点已在线**：`https://fundflow-ulzj.zai-ai.site`（site id `2120551319682822144`，名「资金流向看板」，11-12 首次上线；11-26 更新代码；**12-01 子域由 `jingjia-glass-89bd` 改为 `fundflow`**（0.5.1 CLI `prefix` 命令原地改，site id 不变、`/data` 保留，旧地址已 404））。
> 提示：`zcode-site` 0.5.x 版（`.../zcode-site/0.5.1/skills/site-deploy/scripts/zcode-site.mjs`）比 0.4.2 多了 `prefix <词>`（原地改子域，同 id 保留 /data）和 `delete --site <id>`（永久删站）两条命令；改地址优先用 `prefix`，无需删站重建。
免费套餐**站点上限 1 个（已用满）**→ 只能更新现有站点，不能 --new：

```
cd C:\Users\ricky.sun\.zcode\workspace\draft-40427193-3d6a-495d-b0a2-3a7e7182d7bd\etf-board-replica
$CLI deploy ".zcode-site/stage" --site 2120551319682822144
```

- 项目根**没有 `.zcode-site.json`**（11-12 部署在别处关联/被清）→ 一律显式 `--site 2120551319682822144`。
- 每次部署前重建 stage（§4），并确认：无 `data/`、无 key/cookie 等敏感文件、`server.py` 与本地一致（哈希比对）、`start.sh` 为 LF 换行。
- **start.sh 必须保留两行 export**（2026-11-26 起）：
  - `export TZ=Asia/Shanghai` —— 竞价模块全链路（9:21/9:25:30/16:30/nurse 时间窗）按北京时间跑，容器默认时区可能是 UTC，**漏了整体错 8 小时**（11-12 旧代码无此需求，11-26 更新才补上）。
  - `export ETF_BOARD_PWD="<强密码>"` —— 云端登录密码（勿用默认 jinke@dongcai；强密码明文在本地 `cloud_password.txt`，轮换＝改 start.sh 重新部署）。
- 失败处理：3611=名称审核不过；PACKAGE_* 读 error.data.problems 修 stage；WARMUP_FAILED 用 `zcode-site logs <deploymentId>` 查云日志；3605=配额（等周期/升级计划，勿重试）；exit 2=重新登录 ZCode。

## 2. 部署后注入管理员 key（可选，暗盘模块用）

```
curl -X POST "https://<站点URL>/api/admin/mxkey" -H "Content-Type: application/json" -d "{\"password\":\"<云端强密码>\",\"key\":\"<真key>\"}"
```

- **云端密码是 start.sh 里的 `ETF_BOARD_PWD` 强密码（本地 `cloud_password.txt`），不是本地密码**。
- key 落云端 `/data/mx_key.txt`（实例数据盘，不进代码包）。真 key 在本地 `mx_key.txt`（本地目前缺，待用户提供；未注入前暗盘模块走「访客只读 + 用户自带 key」模式）。
- key 换新时重跑本命令即可（会清会话池）。
- 注意：云端 `/data` 是实例级临时盘，实例重建后暗盘历史与竞价 picks/胜率样本需重新积累（nurse 线程自动回补近 12 交易日）。

## 3. 部署验证清单

1. `GET /` → 200（看板页）
2. `GET /api/user/mxstate` → `"adminKey":true`（key 注入成功）
3. 无 key 访问 `GET /api/stock/mxdarkhist?code=002160&dates=<今日>` → `"nokey":true`（只读模式生效，站点 key 不被蹭）
4. 填 key 的用户（⚙ 弹层）查个股 → 暗盘当日值出现，`mx_budget.json` 计数 +1
5. `GET /api/stock/scan` → 当日扫描或 pending（云端重扫每日限 1 次）

## 4. 后续更新（维护流程）

1. 改 `server.py` / `site/*`（改完 `python -m py_compile server.py` + node `new vm.Script()` 检查 JS）
2. **重建 stage**（勿复用旧 stage）：删 `.zcode-site/stage/` → 复制 `server.py` 和 `site/` 整目录 → 写回 `start.sh`（见 §5）
3. `$CLI deploy ".zcode-site/stage"`（不带 --new，走 .zcode-site.json 关联更新同一站点）
4. 部署期间 latestDeployment 在 preparing/uploading/publishing/verifying 属正常，约 10 分钟内结束，勿重复部署

管理命令：`$CLI status | logs <deploymentId> | online | offline | rename <名> | badge hide|show | list | usage`

## 5. start.sh 内容（重建 stage 时原样写回）

```bash
#!/usr/bin/env bash
# ZCode Sites: ETF资金看板（纯标准库 Python，无第三方依赖）
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

export PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
export PORT="${PORT:-3000}"
# 实例级可写盘（暗盘库/扫描缓存/用户key/预算记账；实例重建会清空）
export DATA_DIR="${DATA_DIR:-/data}"
export ZCODE_DATA_DIR="$DATA_DIR"
mkdir -p "$ZCODE_DATA_DIR"

exec python3 server.py --host 0.0.0.0 --port "$PORT"
```

## 6. 红线（安全）

- stage 内**严禁出现**：`mx_key.txt`、`mx_dark_store.json`、`scan_store.json`、`user_keys.json`、`mx_budget.json`、`zt_*_cache.json`、`data/` 目录。打包前用清单比对（deploy 的 PACKAGE_CHECK 也会拦二进制，但不拦数据文件——靠自觉）。
- 代码包内**不得有明文 key**（服务端 `MX_KEY_FALLBACK` 只能来自环境变量 `ETF_MX_KEY`）。
- 额度治理已内建，勿绕过：每 key 每日 25 次预算闸门（`MX_DAILY_BUDGET`）、云端无 key 访客只读、涨停池暗盘只补「自选∩缺失」≤10 只、backfill 每次≤2 日、云端重扫每日 1 次。调大预算=直接改 `MX_DAILY_BUDGET`。
- POST 端点已加固：body ≤64KB、`/api/user/mxkey` 每 IP 10 次/分 + 用户库 5000 条上限；`/api/admin/mxkey` 靠站点密码（默认 `jinke@dongcai`，**云端务必设 `ETF_BOARD_PWD` 强密码**，启动时会打警告）。

## 7. 分工约定（2026-11-12）

- Codex：执行部署/更新/运维命令。
- ZCode（本会话）：代码改动与功能维护（避免两个 AI 并行改同一文件打架——改代码前先确认对方没有未落盘的修改）。
- 云端数据盘是实例级临时盘：实例重建后暗盘历史丢失，靠 backfill 重建近 10 日（更早历史可从本地 `mx_dark_store.json` 定期备份恢复）。
