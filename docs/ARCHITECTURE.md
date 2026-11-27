# Cairn（叠石量化）系统架构文档

## 1. 设计目标

`Cairn` 面向港股（HK）、美股（US）、A 股（CN）三地市场，在 **Longbridge OpenAPI 免费账户配额** 约束下提供：

1. **确定性本地分钟线缓存库**：历史原始分钟线一次拉取、永久本地复用、按需增量补齐；
2. **高保真三地回测与参数寻优引擎**：零未来函数，还原 A 股 T+1/整手/涨跌停、港股 `lot_size`/双边印花税、美股 T+0/平台费；支持完整开平仓回合拆解、策略指标序列录制与 1D/2D 参数网格寻优；
3. **单一 WebSocket 实时监控、双向飞书机器人与 Web 可视化工作台**：毫秒级接收收盘定型（`Confirmed`）1m K 线，自动写缓存、触发策略、通过飞书自建应用交互卡片 + 终端 + macOS 系统通知送达，并支持通过飞书 WebSocket 长连接远程查询控制，以及通过本地 `cairn web`（FastAPI + React + TradingView Lightweight Charts v5 + ECharts）进行交互式 K 线回测、热力图寻优、缓存配额管理与实时看板监控；
4. **严格隔离的交易风控护栏**：默认 `SIGNAL_ONLY`，A 股硬禁止下单，港美股预留带风控与幂等保护的 OMS。

---

## 2. 总体架构

```mermaid
flowchart TB
    subgraph LB["Longbridge OpenAPI (SDK 5.5.0)"]
        WS_Q["AsyncQuoteContext WS<br/>(唯一行情长连接 / ≤500标的)"]
        HTTP_Q["QuoteTransport.Http<br/>(离线拉取 / 历史K线 60次/30s)"]
        WS_T["AsyncTradeContext<br/>(仅 HK/US, 30次/30s)"]
    end

    subgraph FS["飞书开放平台 (lark-oapi)"]
        FS_API["OpenAPI im/v1/messages<br/>(私聊/群交互卡片推送)"]
        FS_WS["Feishu WS 长连接<br/>(收指令 & 卡片按钮回调)"]
    end

    subgraph CAIRN["Cairn (Python 3.12 + uv)"]
        AUTH["broker/auth.py<br/>(OAuth / Token + 时区/安全守卫)"]
        QUOTA["data/quota.py<br/>(SQLite WAL 配额账本 + 双限流器)"]
        SYNC["data/syncer.py<br/>(缓存优先增量同步器)"]
        STORE[("data/storage.py<br/>Parquet 原始不复权分区<br/>+ DuckDB 零拷贝 SQL")]
        STRAT["strategy/<br/>(统一 BaseStrategy.on_bar)"]
        BT["backtest/<br/>(三地规则回测 / 网格寻优 / HTML报告)"]
        SVC["service/<br/>(AuthService + RuntimeManager<br/>统一认证/体检/监控/飞书启停 + 单WS锁)"]
        WEB["web/<br/>(FastAPI REST+SSE + 静态 SPA 托管)"]
        HUB["live/quote_hub.py<br/>(Confirmed 1m Bar 实时中心)"]
        DISP["notify/dispatcher.py + lark_bot.py + cards.py<br/>(飞书 Card 2.0 / 终端 / macOS + 冷却/静默)"]
        OMS["execution/risk.py + oms.py<br/>(A股硬拦截 + 港美股事前风控)"]
    end

    UI["浏览器前端 (web/)<br/>React + TradingView v5 + ECharts"]

    HTTP_Q --> QUOTA --> SYNC --> STORE
    WS_Q --> HUB --> STORE
    HUB --> STRAT
    STORE --> BT --> STRAT
    SVC --> HUB
    SVC --> DISP
    SVC --> WEB
    STORE --> WEB
    BT --> WEB
    WEB <--> UI
    STRAT --> DISP
    DISP --> FS_API
    FS_WS <--> DISP
    STRAT -->|仅 HK/US 且非 SIGNAL_ONLY| OMS <--> WS_T
    AUTH -.配置装配.-> SYNC
    AUTH -.配置装配.-> HUB
    AUTH -.配置装配.-> OMS
```

---

## 3. 目录与模块边界

```text
cairn/
├── AGENTS.md                   # 工程哲学、架构约束与开发规范
├── README.md                   # 快速上手入口
├── pyproject.toml              # uv / Python 3.12 依赖与 cairn CLI 注册
├── .env.example                # 环境变量模板（实际 .env 不入库）
├── config/
│   ├── universe.yaml           # 港/美/A 三地观察标的池与时段配置
│   └── strategies.yaml         # 策略实例与参数配置
├── docs/
│   ├── ARCHITECTURE.md         # 本文档
│   ├── LONGBRIDGE_RESEARCH.md  # Longbridge 限频、配额与 SDK 实测参考
│   ├── FEISHU_BOT_SETUP.md     # 飞书自建应用 + WS 长连接配置手册
│   └── WEB_UI.md               # Web 量化工作台架构、开发与 API 文档
├── web/                        # React + Vite + TS + Tailwind + TradingView v5 + ECharts 前端工程
│   ├── package.json
│   └── src/                    # pages/ (回测工作台/参数寻优/缓存配额/实时监控) + components/charts/
├── src/cairn/
│   ├── core/                   # models.py (Bar/Signal/OrderIntent), config.py, errors.py (领域异常)
│   ├── broker/                 # auth.py (OAuth/Token, 双向时区转换, 模拟盘守卫)
│   ├── data/                   # quota.py (SQLite WAL + 双限流), storage.py (Parquet+DuckDB), syncer.py
│   ├── strategy/               # base.py + builtins/{ema_cross, rsi_reversion, orb_breakout}.py
│   ├── backtest/               # market_rules.py, engine.py, metrics.py, grid.py (参数网格寻优)
│   ├── notify/                 # cards.py (Card 2.0 卡片/原生表格), dispatcher.py, lark_bot.py (lark-oapi + WS)
│   ├── execution/              # risk.py (A股硬禁/美股合规), oms.py (幂等下单/TradePush)
│   ├── live/                   # quote_hub.py (单 WS 预热/实盘落盘/A股延迟告警), daemon.py (后台 start/stop/restart)
│   ├── service/                # auth_service.py (OAuth/Token热重载+Doctor), runtime_manager.py (单WS锁+监控/Bot托管)
│   ├── web/                    # app.py, schemas.py (FastAPI REST+SSE 与 web/dist 托管)
│   └── cli/                    # main.py (cairn 命令入口，含 init/upgrade/daemon/web，与 Web 共享 service/)
└── tests/                      # 全链路离线单元测试（零外部网络依赖）
```

---

## 4. 本地分钟线缓存存储设计

### 4.1 分离“不可变行情分片”与“可变状态元数据”

| 存储层 | 路径（默认在 `~/.cairn/`，支持 `CAIRN_HOME` 覆盖） | 引擎 | 职责与优势 |
| :--- | :--- | :--- | :--- |
| **配置与凭证** | `~/.cairn/.env`、`~/.cairn/config/{universe,strategies}.yaml` | Pydantic Settings + YAML | 任意目录调用 `cairn` 均读取同一份配置与密钥（`cairn init` 自动初始化模板）。 |
| **K 线列式缓存** | `~/.cairn/data/cache/bars/{market}/{period}/{session}/{symbol}/{year}.parquet` | Polars 写（原子 `.tmp` 替换）+ DuckDB 读（内存实例） | Zstd 压缩比高（20,000 根 1m Bar 仅约 `0.44 MB`）；`monitor` 写入与 `backtest` 查询互不锁库。 |
| **元数据与审计库** | `~/.cairn/data/cairn_state.sqlite`、`~/.cairn/data/daemon.json` | SQLite WAL 模式 + 原子 JSON | 维护 `monthly_symbol_quota`、`sync_coverage`（水位线与账户历史下限）、`security_static`、`corp_actions`、`signals_log`、`orders_log` 与后台进程状态。 |
| **守护进程日志** | `~/.cairn/logs/cairn-daemon.log` | 标准库自动 20 MB 轮转 | 记录后台 `monitor` / `bot` 实时输出，支持 `cairn daemon logs -f`。 |

### 4.2 不可变缓存 + 动态前复权

- 所有入库 K 线严格拉取 `AdjustType.NoAdjust`（原始不复权价格）并按 `(timestamp)` 主键去重排序。
- 分红拆股事件单独存入 `corp_actions` 表，查询 `load_bars(..., adjust=AdjustMode.FORWARD)` 时按除权日动态乘性折算。
- 优势：历史已确定的分钟线永远无需因未来发生除权除息而推倒重拉，也不会产生增量拼接的价格断层。

---

## 5. 三地市场交易规则差异矩阵

| 维度 | A 股（`CN`） | 港股（`HK`） | 美股（`US`） |
| :--- | :--- | :--- | :--- |
| **交收制度** | `T+1`（当日买入次日方可卖出） | `T+0` | `T+0` |
| **最小交易单位** | `100` 股（1 手） | 按各股 `lot_size`（来自 `static_info`） | `1` 股（可选碎股） |
| **成交量口径转换** | SDK 返回**手** → 入库自动 `×100` 转为**股** | 原值即**股** | 原值即**股** |
| **涨跌停限制** | 主板 ±10%，创业板（300/301）/科创板（688）±20% | 无 | 无 |
| **扩展时段** | 无 | 无 | 盘前/盘后/夜盘（US LV1 免费包含） |
| **默认回测费率模型** | 佣金万 2.5（最低 ¥5）+ 卖出印花税 0.05% | 佣金万 3 + 双边印花税 0.1% + 平台费 HK$15/笔 | 零佣 + 平台费 $0.0049/股（最低 $0.99） |
| **自动下单权限** | **硬锁定禁止（`SIGNAL_ONLY`）** | 支持（默认 `SIGNAL_ONLY`，按需切换） | 支持（非常规时段禁 `MO`，碎股强制 `RTH_ONLY`） |
