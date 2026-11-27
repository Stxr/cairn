# Cairn（叠石量化）

> 积石成山，步步为营 — 基于 Python 3.12 + Longbridge OpenAPI SDK 5.5.0 的港股 / A 股 / 美股三地量化研究、本地分钟线缓存、回测与实时信号监控系统。

## 核心特性

- **三地统一模型（HK / US / CN）**：统一 UTC 时间戳与成交量口径（A 股自动由手 `×100` 标准化为股），完整还原港股 `lot_size`、A 股 `T+1` & 涨跌停与美股 `T+0`/盘前盘后夜盘规则。
- **本地分钟线确定性缓存库**：按 `market/period/session/symbol/year` 分区存储不可变原始不复权（`NoAdjust`）Parquet 分钟线 + DuckDB 零拷贝并发查询 + SQLite WAL 水位线索引，历史已确定区间零重复请求，按需动态前复权。
- **免费配额与双限流保护**：内置自然月独立标的配额账本（默认安全预算 `380/400`）、历史 K 线专用限流器（`55 次/30 秒`）与交易 API 限流器（`25 次/30 秒`）。
- **一次编写，回测与实盘共用**：统一 `BaseStrategy.on_bar()` 接口；实时监控基于唯一 `AsyncQuoteContext` WebSocket 与 `PushCandlestickMode.Confirmed` 收盘定型触发，自动写本地缓存并监测 A 股 15 分钟延迟。
- **原生飞书自建应用 + WebSocket 双向机器人**：基于 `lark-oapi` 无需公网 IP，主动发私聊/群交互卡片并通过 WS 接收 `/ping` `/status` `/quota` `/cache` `/quote` `/pause` `/resume` 与卡片按钮回调；同步支持终端 Rich 日志与 macOS 系统通知。
- **Web 量化可视化工作台（`cairn web`）**：FastAPI + React + TradingView Lightweight Charts v5 + Apache ECharts，内置交互式 K 线/指标/买卖点回测工作台、2D 参数网格寻优热力图、本地缓存与配额浏览器以及 SSE 实时监控看板。
- **严格交易安全边界**：默认 `SIGNAL_ONLY`；**A 股硬锁定禁止向长桥下单**；港美股预留带事前风控与凭证物理隔离的 OMS 执行层。

## 技术文档与工程规范

- 工程与开发规范：[`AGENTS.md`](AGENTS.md)
- 系统架构与存储设计：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- Web 可视化工作台指南：[`docs/WEB_UI.md`](docs/WEB_UI.md)
- Longbridge OpenAPI / SDK 调研参考：[`docs/LONGBRIDGE_RESEARCH.md`](docs/LONGBRIDGE_RESEARCH.md)
- 飞书自建应用 + WebSocket 接入指南：[`docs/FEISHU_BOT_SETUP.md`](docs/FEISHU_BOT_SETUP.md)

## 快速开始

```bash
# 1. 安装依赖（Python 3.12 + uv）
uv sync --python 3.12 --extra dev

# 2. 初始化环境配置
cp .env.example .env

# 3. 注册 Longbridge OAuth 客户端并体检
uv run cairn auth register
uv run cairn doctor

# 4. 缓存优先增量同步分钟线（按 config/universe.yaml）
uv run cairn sync --period 1m --days 15
uv run cairn cache

# 5. 基于本地缓存运行三地回测并导出 HTML 报告
uv run cairn backtest --strategy ema_cross --symbols 700.HK,AAPL.US,600519.SH,510300.SH --period 1m --days 15 --html reports/backtest.html

# 6. 启动飞书 WebSocket 机器人或实盘分钟线监控（默认 signal_only 安全模式）
uv run cairn bot
uv run cairn monitor --mode signal_only

# 7. 构建并启动 Web 量化可视化工作台（回测 / 参数寻优热力图 / 缓存配额 / 实时监控看板）
pnpm --dir web install && pnpm --dir web build
uv run cairn web
```
