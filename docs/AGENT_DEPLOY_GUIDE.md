# Cairn（叠石量化）Agent 自动化部署与环境配置指南

本文档面向 **AI Agent** 与 **首次部署本项目的工程师**，提供从零拉起 `Cairn` 的标准检查清单、**必需 vs. 可选 CLI / 外部账号矩阵**、初始数据准备流程与端到端验收步骤。

> **安全红线**：部署过程中严禁将任何真实 API Key、Token、App Secret、Member ID 或 `~/.cairn/.env` 写入仓库、文档、日志或 Git 提交历史。需要人工授权（如浏览器 OAuth 登录、填写飞书/Gemini/Tushare 密钥）时，必须暂停并向用户明确说明缺失项。

---

## 1. 一键环境预检（Agent 第一步执行）

在开始安装前，先执行一次只读探测，判断当前机器已经具备哪些工具与配置：

```bash
echo "=== 1. 基础 CLI 检查 ==="
for cmd in git uv node pnpm rclone longbridge; do
  if command -v "$cmd" >/dev/null 2>&1; then
    printf "  [OK]   %-12s -> %s\n" "$cmd" "$(command -v "$cmd")"
  else
    printf "  [MISS] %-12s\n" "$cmd"
  fi
done

echo "=== 2. Node / uv 版本 ==="
uv --version 2>/dev/null || true
node -v 2>/dev/null || true
pnpm -v 2>/dev/null || true

echo "=== 3. Cairn 运行主目录检查 (~/.cairn 或 CAIRN_HOME) ==="
CAIRN_DIR="${CAIRN_HOME:-$HOME/.cairn}"
ls -la "$CAIRN_DIR" 2>/dev/null || echo "  尚未初始化（稍后执行 cairn init）"
```

---

## 2. 系统工具与 CLI 依赖矩阵（哪些必须装，哪些可选）

| 工具 / CLI | 级别 | 用途 | 缺失时的影响与安装方式 |
| :--- | :---: | :--- | :--- |
| **`git`** | **必需** | 拉取仓库与版本管理 | 无法克隆或升级源码；macOS 运行 `xcode-select --install` |
| **`uv`** | **必需** | 管理 Python 3.12 环境、依赖与全局 `cairn` CLI（严禁手改 `.venv`） | 无法运行后端与 CLI；安装：`brew install uv` 或官方脚本 |
| **`node` (≥20) + `pnpm`** | **必需（Web 端）** | 编译 `web/dist` 前端静态资源供 `cairn web` 托管 | 不编前端也能跑纯 CLI/飞书，但打开 `http://127.0.0.1:8787` 会提示未构建前端；安装：`brew install node pnpm` |
| **`rclone`** | **可选** | 将本地 SQLite 热快照与 Parquet 行情库增量备份到 Google Drive | 缺失不影响看盘/回测/监控，仅云端备份不可用；安装：`brew install rclone && rclone config` |
| **`longbridge` CLI** | **非必需（可选）** | 仅用于人工在终端临时核对长桥行情或排查接口 | **部署 Cairn 不需要安装长桥 CLI！** Cairn 已内置 `longbridge` Python SDK 5.5.0 及 `cairn auth register` / Web 一键 OAuth 授权流 |
| **`launchctl` / `caffeinate` / `osascript`** | **可选（macOS 自带）** | 开机自启守护进程、防休眠定时同步与桌面通知 | macOS 开箱自带；Linux 下可改用 `systemd` / `cron` 运行 `cairn daemon` 与 `cairn ops` |

---

## 3. 外部服务、凭证与数据依赖矩阵（哪些必须配，哪些可选）

Cairn 采用**按能力分层解锁**设计，无需一开始配齐全部密钥即可启动工作台：

| 模块 / 能力 | 级别 | 所需凭证（写入 `~/.cairn/.env`） | 缺失时的降级行为 |
| :--- | :---: | :--- | :--- |
| **全球市场行情 + 中美宏观经济 + 恐慌贪婪** | **零凭证开箱即用** | **无需任何 Key / Token**（零长桥配额） | 启动 `cairn web` 即可直接查看 34 项全球股指/黄金/白银/原油/汇率/美债、CNN/加密恐慌贪婪、金银比、中美 10Y 利差与 8 项中美 CPI/PPI/Fed/M2/PMI 及近 3 年走势 |
| **三地证券名称目录（26,000+ 标的搜索）** | **零凭证开箱即用** | **无需任何 Key / Token** | 运行 `cairn catalog sync` 或网页点击同步即可落盘本地 SQLite `symbol_catalog` |
| **Longbridge OpenAPI（港/美/A 分钟线同步、回测、实时监控、长桥资讯、三地市场温度）** | **核心推荐** | `CAIRN_AUTH_MODE=oauth` + `CAIRN_OAUTH_CLIENT_ID`（运行 `cairn auth register` 或网页一键授权自动生成，无需手填 AppKey） | 未授权时：无法拉取新的港/美/A 分钟线、无法开启实时监控、三地市场温度与长桥资讯不显示；本地已有 Parquet 缓存的回测仍可离线运行 |
| **飞书自建应用机器人** | **可选** | `CAIRN_FEISHU_APP_ID`、`CAIRN_FEISHU_APP_SECRET`、`CAIRN_FEISHU_RECEIVE_ID`（详见 [`FEISHU_BOT_SETUP.md`](FEISHU_BOT_SETUP.md)） | 未配置时仅关闭飞书推卡、WS 指令与飞书运维告警，终端与 macOS 通知不受影响；**严禁与其他机器人共用同一个 App ID** |
| **Google Gemini AI 投研引擎** | **可选** | `GEMINI_API_KEY`（可选 `GEMINI_MODEL`、`CAIRN_AI_THINKING_LEVEL`） | 未配置时仅「AI 深度研判」与 `ai_fusion` 策略提示缺少 Key，其余确定性策略、回测与网格寻优全部正常 |
| **Tushare Pro** | **可选** | `TUSHARE_TOKEN`（可选 `TUSHARE_HTTP_URL`） | 仅用于「A 股沪深 300 头部 ETF 市值占比」宏观归档及可选 A 股全历史补录；日常三地增量同步与缺口自愈已优先走 Longbridge，不依赖 Tushare |
| **Google Drive 云端增量备份** | **可选** | 已配置 `rclone` remote + `CAIRN_BACKUP_REMOTE=gdrive:cairn-backup` | 未配置时数据仅保留在本机 `~/.cairn/data/`，不影响任何核心交易研究功能 |

### 安全配置硬约束（Agent 必须核查）
1. **默认只读模式**：首次部署必须保持 `CAIRN_EXECUTION_MODE=signal_only`。
2. **A 股硬锁定**：无论何种模式，`.SH` / `.SZ` 永不向长桥发单，仅做缓存、回测与信号推送。
3. **OAuth 严禁模拟盘**：Longbridge 服务端在 OAuth 模式下会忽略 `enable_papertrading` 并直连实盘，切勿将 `CAIRN_AUTH_MODE=oauth` 与 `paper` 组合。
4. **单 WebSocket 约束**：同一长桥账号全局只允许 1 条行情 WebSocket；不要同时在终端跑 `cairn monitor` 又再起第二个监控进程（Cairn 内置 `data/.monitor.lock` 防冲突锁）。
5. **免费配额护栏**：默认 `CAIRN_MONTHLY_QUOTA_BUDGET=380`（官方免费 400 标的/月，留 20 余量），批量同步新标的前务必先评估本月剩余配额（`cairn quota`）。

---

## 4. Agent 标准部署步骤（Step-by-Step SOP）

### Step 1：安装全局可编辑 `cairn` CLI 并构建前端静态产物

```bash
# 在仓库根目录执行（自动使用 Python 3.12 虚拟环境）
uv tool install --editable . --python 3.12

# 安装前端依赖并编译 web/dist/（供 cairn web 单进程直接托管）
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
```

> 若后续拉取了新代码或变更了 `pyproject.toml` 依赖，在仓库内执行 `cairn upgrade && pnpm --dir web build` 即可无缝刷新（如后台守护进程在跑会自动平滑重启）。

### Step 2：初始化运行主目录 `~/.cairn/`

```bash
cairn init
```

该命令会自动创建并初始化（幂等，不覆盖已有密钥）：
- `~/.cairn/.env`（从 `.env.example` 复制的环境变量模板）
- `~/.cairn/config/universe.yaml`（港/美/A 三地观察池配置）
- `~/.cairn/config/strategies.yaml`（策略实例与参数配置）
- `~/.cairn/data/`（本地存储目录，运行后生成 `cairn_state.sqlite`、`cairn_ops.sqlite`、`cache/bars/`）
- `~/.cairn/logs/` 与 `~/.cairn/reports/`
- `~/.cairn/scripts` → 指向当前仓库 `scripts/` 的软链接

### Step 3：拉取零配额基础目录数据（强烈推荐先执行）

```bash
# 拉取港/美/A 全市场 26,000+ 股票与 ETF 名称目录到本地 SQLite（零 Longbridge 配额消耗）
cairn catalog sync
```

完成后，Web 端所有标的输入框即可按中文名、拼音首字母或代码自动补全与无限分段浏览。

### Step 4：引导用户完成 Longbridge 认证与全链路体检（核心推荐）

- **方式 A（推荐 · 浏览器闭环，零终端操作）**：先执行 Step 6 启动 `cairn web`，让用户在右上角点击 **「点击授权 Longbridge」**，网页会自动完成 OAuth Client 注册、写 `~/.cairn/.env` 热生效并拉起浏览器登录授权。
- **方式 B（终端执行）**：
  ```bash
  cairn auth register   # 自动注册 OAuth Client ID 并写入 ~/.cairn/.env
  cairn doctor          # 首次运行会弹出浏览器授权链接，完成后展示三地行情权限与连通性体检
  ```

> 国内网络监控 A 股实时行情时，建议在 `~/.cairn/.env` 设置 `LONGBRIDGE_REGION=cn`，避免海外节点造成 A 股 15 分钟延迟。

### Step 5：按需同步首批历史行情数据（可选，视用户观察池而定）

先确认 `~/.cairn/config/universe.yaml` 中的观察标的（或在 Web 端「实时监控看板」里增删观察池），再增量拉取缓存：

```bash
# 拉取观察池最近 1 年 1 小时线（与 Web 回测默认窗口一致）
cairn sync --period 1h --days 365

# 如需日内分钟级策略回测或实盘预热，可拉取近 15 天 1 分钟线
cairn sync --period 1m --days 15

# 查看本地 Parquet 缓存水位线与本月配额消耗
cairn cache
cairn quota
```

> **缓存优先**：已同步落盘的历史区间再次查询/回测走 DuckDB 零 API 消耗；在 Web 端「单标的回测」或「大盘与历史研究」开启「缓存缺失时自动拉取」时，也会按需自动通过 HTTP 通道补拉。

### Step 6：启动服务（按使用场景三选一）

```bash
# 场景 1：前台快速体验 Web 工作台（默认监听 0.0.0.0:8787，支持本机 127.0.0.1 与局域网访问；启动时同时打印本机与局域网地址）
cairn web

# 场景 2：后台常驻守护进程（Web 工作台 + QuoteHub 实时监控 + 飞书 WS 三合一）
cairn daemon start
cairn daemon status

# 场景 3（macOS 生产推荐）：托管到 launchd 开机自启 + 每日盘后增量同步与缺口自愈
cairn daemon install-launchd        # 注册 com.cairn.daemon (防休眠 + 崩溃自拉起)
cairn ops schedule --install        # 注册每日亚太/美股盘后增量、1m 缺口自愈、每周目录同步
```

如需启用 **Google Drive 自动云端备份**（已安装并配置 `rclone` 时）：
```bash
cairn backup status
cairn backup schedule --enable --interval 6   # 每 6 小时自动 WAL 热备 SQLite + 增量同步 Parquet
```

---

## 5. 端到端部署验收清单（Agent 交付前必跑）

```bash
# 1. 代码与测试完整性验证（离线零网络依赖）
uv run --extra dev pytest -v

# 2. HTTP 健康检查（需 cairn web 或 cairn daemon 已启动）
curl -sf http://127.0.0.1:8787/api/health | python3 -m json.tool

# 3. 运维状态与错误日志检查（确认 cairn_ops.sqlite 无异常堆积）
cairn ops report --hours 24

# 4. 如已授权 Longbridge，执行全链路连通性体检
cairn doctor
```

验收通过标准：
- `pytest -v` 全部通过；
- `/api/health` 返回 `status: "ok"` 且 `execution_mode: "signal_only"`；
- 浏览器访问 `http://127.0.0.1:8787` 可正常加载「全球市场行情」卡片、中美宏观 3 年折线图与左侧导航栏；
- 如已配置飞书，运行 `cairn notify-test` 或 `cairn ops alert-test` 可收到交互卡片。

---

## 6. 常见故障速查

| 现象 / 错误码 | 原因 | 解决方法 |
| :--- | :--- | :--- |
| 访问 `http://127.0.0.1:8787` 提示未构建前端 | 缺少 `web/dist/` 静态目录 | 在仓库根目录运行 `pnpm --dir web install && pnpm --dir web build` |
| 接口返回 `AUTH_REQUIRED` | 尚未配置 Longbridge 凭证或 OAuth 过期 | 网页右上角点「点击授权 Longbridge」，或终端运行 `cairn auth register && cairn doctor` |
| `MONITOR_LOCKED` | 已有另一个 `cairn monitor` / `cairn daemon` 占用唯一行情 WS | 运行 `cairn daemon status` 查看已有进程，切勿多开；Web 端会自动降级为只读观测 |
| 长桥报 `301607` 或配额拦截 | 当月查询独立标的数达到配额上限 | 运行 `cairn quota` 检查账本；若曾用其他工具查过同账号标的，用 `cairn quota --seed <SYMBOLS>` 补登 |
| 长桥报 `429002` | 短时间触发 1 秒级频率上限 | Cairn 历史 K 线与市场温度均内置限流器与缓存，稍候 1 秒重试即可 |
| 「沪深 300 ETF 占比」无数据 | 未配置 `TUSHARE_TOKEN` 或尚未跑宏观归档 | 按需填入 `TUSHARE_TOKEN` 后执行 `~/.cairn/scripts/jobs.sh start tushare`（详见 [`OPERATIONS.md`](OPERATIONS.md)） |
