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
├── scripts/
│   ├── sync_symbol_catalog.py  # 独立可复现脚本：拉取港/美/A 全市场证券名称目录到本地 SQLite（零配额）
│   └── sync_tushare_archive.py # 独立可断点续传脚本：限频拉取 Tushare 沪深300 ETF 占比、8 年三地日线、宏观资金面、估值因子与 A 股 1m 归档
├── src/cairn/
│   ├── core/                   # models.py (Bar/Signal/OrderIntent), config.py, errors.py (领域异常)
│   ├── broker/                 # auth.py (OAuth/Token, 双向时区转换, 模拟盘守卫)
│   ├── data/                   # quota.py (SQLite WAL + 双限流 + provider_daily_quota + symbol_catalog), catalog.py (三地目录同步/在线兜底), storage.py (Parquet+DuckDB), syncer.py, cn_macro_free.py (免费中国宏观刷新), us_macro_free.py (免费 FRED + 美联储 FOMC 官方声明刷新与美债双源兜底), jin10_mcp.py (标准 MCP Streamable HTTP 2025-11-25 零依赖客户端), tushare.py (零依赖 HTTP 客户端 + MacroDataStore + US/HK 拆股拼接校准与美股研究归档)
│   ├── strategy/               # base.py + builtins/{macro_all_weather(中国五维全天候), us_macro_all_weather(美股五维利率全天候), gold_macro_all_weather(黄金五维宏观+Decision全天候), cross_asset_rotation(跨资产ETF抗溢价轮动), etf_flow_regime, overnight_intraday_div(隔夜-日内背离低吸), trend_pullback_swing(强势趋势回踩短线), fast_trend_guard(高波防损耗快趋势), open_momentum_intraday(日内开盘动量零隔夜), vwap_reversion, vpa_breakout, mfi_flow, ai_fusion, ema_cross, rsi_reversion, orb_breakout}.py
│   ├── backtest/               # market_rules.py (含 A 股与港股 ETF/L&I 杠杆产品免印花税规则), engine.py (含 target_weight 分仓), portfolio.py (多标的共享资金池与动态横截面轮动引擎), metrics.py, grid.py (参数网格寻优)
│   ├── research/               # factor_lab.py (轻量 Polars 因子评估器与 RD-Agent 式量化防火墙), rotation_scores.py (申万 31 行业、跨资产 ETF、美股五维宏观、美股跨资产 ETF、美股四维正交多因子与美/港股 3~5 日短线四因子离线打分), alpha_campaign.py (美/港多袖子正交因子打分、美股半导体领先联动港股免印花税 2x ETP 与滚动因子 IC 审计)
│   ├── notify/                 # cards.py (Card 2.0 卡片/原生表格), slash_commands.py (斜杠命令清单与 v7 同步器), dispatcher.py, lark_bot.py (lark-oapi + WS)
│   ├── execution/              # risk.py (A股硬禁/美股合规), oms.py (幂等下单/TradePush), paper_rebalancer.py (严格模拟盘隔离的目标权重调仓器、可空/额度核验与回撤刹车)
│   ├── live/                   # quote_hub.py (单 WS 预热/启动持仓同步/实盘落盘/A股延迟告警), daemon.py (后台 start/stop/restart)
│   ├── service/                # auth_service.py, runtime_manager.py, backup_service.py (rclone+launchd 云端增量备份), news_service.py (长桥资讯/社区/市场温度), jin10_service.py (金十 MCP 7x24 快讯/深度资讯/本周财经日历/宏观行情 + TTL 缓存与北京时间日配额保护), gold_radar_service.py (FRED/FOMC + Gemini Decision 1 + 金十 MCP 黄金实时雷达), ai_service.py (LLMProvider 抽象 + GeminiProvider 含 Decisions API + AiService)
│   ├── web/                    # app.py, schemas.py (FastAPI REST+SSE 与 web/dist 托管)
│   └── cli/                    # main.py (cairn 命令入口，含 init/upgrade/daemon/web/factor/campaign，与 Web 共享 service/)
└── tests/                      # 全链路离线单元测试（零外部网络依赖）
```

---

## 4. 三端平等交互架构与统一应用服务层（`service/`）

Cairn 将 **CLI（`cairn`）**、**Web 工作台（`cairn web`）** 与 **飞书机器人（`lark_bot`）** 设计为完全平等的三端适配器（Adapters），三端共享同一套 `src/cairn/service/` 应用服务层，避免将业务编排写死在终端命令中或要求 Web 用户切回终端执行操作。

```mermaid
flowchart TB
    subgraph ADAPTERS["三大平等交互入口（仅负责参数解析与终端/网页/卡片渲染）"]
        CLI["cli/main.py<br/>(Typer + Rich)"]
        WEB["web/app.py + web/<br/>(FastAPI REST+SSE + React)"]
        BOT["notify/lark_bot.py<br/>(飞书 Card 2.0 + WS 指令)"]
    end

    subgraph SVC["统一应用服务层 src/cairn/service/（三端 100% 共用）"]
        AUTH_S["auth_service.py (AuthService)<br/>• OAuth 自动注册 + 异步浏览器授权状态机<br/>• Token 凭证持久化与 ~/.cairn/.env 热刷新<br/>• Doctor 全链路账户与三地行情探针体检"]
        RT_S["runtime_manager.py (RuntimeManager)<br/>• 单进程托管 QuoteHub 与飞书 WS 启停<br/>• ~/.cairn/data/.monitor.lock 单 WS 防冲突锁<br/>• 实时运行事件环形缓冲与 notify_test 联调"]
        DATA_BT["data/ + backtest/ 共享内核<br/>• 缓存优先增量同步 / 缺失自动拉取<br/>• 单标的/多标的回测与 1D/2D 网格寻优"]
    end

    subgraph CORE["核心领域底座（单向分层，零反向依赖）"]
        BASE["core/ · broker/ · data/ · strategy/ · backtest/ · notify/ · execution/ · live/"]
    end

    CLI --> SVC
    WEB --> SVC
    BOT --> SVC
    SVC --> BASE
```

### 4.1 三端能力对齐矩阵

| 能力域 | 共享服务 / 内核 | CLI (`cairn ...`) | Web 工作台 (`cairn web`) | 飞书机器人 |
| :--- | :--- | :--- | :--- | :--- |
| **Longbridge 注册与授权** | `AuthService` | `cairn auth register` + 终端拉起浏览器授权 | 弹窗**一键自动注册 + 跳转浏览器授权 + 热生效**（亦支持 Token 模式） | `/status` 查看状态 |
| **系统全链路体检** | `AuthService.run_doctor()` | `cairn doctor` (Rich 表格) | 「连接与体检」页一键运行，可视化呈现权限包与三地探针 | `/doctor` 全链路体检卡片 + `/status` 摘要 |
| **消息推送与双端控制** | `RuntimeManager` (`NotificationChannel`：飞书 Card 2.0 / 微信 Markdown / macOS + `MacroSignalService`) | `cairn notify-test` / `cairn weixin login\|status\|test` / `cairn ops macro-signal` | 统一渠道中心（`/api/channels*` 按需勾选与凭证热更新）+ 实时监控策略 SQLite CRUD（`/api/monitor/strategies*`）+ 严格分离 `SIGNAL`/`SNAPSHOT`/`TEST`/`ALERT` 语义 | `/status` / `/macro` |
| **行情同步与配额管理** | `DataSyncService` (`HistorySyncer` + `TushareSyncer` + `StateDatabase`) | `cairn sync --source auto\|longbridge\|tushare` / `cache` / `quota --seed` | 回测缺失自动同步 + 在线同步（支持 `auto`/`longbridge`/`tushare`）+ `/api/sync/status` + `/api/sync/tushare-config`（`TUSHARE_ENABLED` 热开关） | `/sync` / `/cache` / `/quota [seed]` |
| **三地观察池与证券目录** | `WatchlistService` + `catalog.py` | `cairn watchlist` / `cairn catalog` | 页面管理三地观察池 + 在线证券代码检索 | `/watchlist`（兼容 `/watch`）+ `/catalog` |
| **历史回测与参数寻优** | `BacktestEngine` + `run_parameter_grid` | `cairn backtest` + HTML 报告 | 回测工作台（K 线/指标/买卖点联动）+ 2D 参数热力图 | `/backtest <标的> [策略] [周期] [天数]` |
| **实时监控与飞书 WS** | `RuntimeManager` | `cairn monitor` / `cairn bot [sync-commands]` / `cairn daemon` | 实时监控看板**一键启停监控与飞书 WS**、查看实时事件流 | `/` 原生斜杠补全 + `/pause` `/resume` `/status` `/quote` |
| **通知通道联调** | `RuntimeManager.send_test_signal()` | `cairn notify-test` | 页面一键「测试通知」并实时展示终端 / macOS / 飞书回执 | `/notify-test [标的]` + 收到测试卡片 |
| **AI 模型与推理档位配置** | `AuthService` + `AiService` (`LLMProvider`) | `cairn ai status` / `cairn ai config --model ... --thinking ...` | 「连接与体检」与「资讯与 AI」页可视化配置并热生效 | `/ai` Card 2.0 按钮一键切换并热生效 |
| **金十数据 MCP（宏观快讯/日历/行情）** | `Jin10Service` (`Jin10McpClient` + `provider_daily_quota`) | `cairn jin10 status\|config\|test\|flash\|news\|calendar\|quote\|codes` | 「资讯与 AI」页浏览 7×24 快讯/深度资讯/本周财经日历与 1m 宏观快照，「连接与体检」页热配置 Token 与监控各工具日配额；自动融合进 AI 研判与全球行情跨源兜底 | — |
| **Google Drive 云端增量备份** | `BackupService` (`rclone` + `launchd` · 0 AI) | `cairn backup status/run/schedule` | 「缓存配额」页一键增量备份、查 30T 容量与配置 1~24h 定时 | `/backup` Card 2.0 按钮触发备份与开关定时 |

### 4.2 六项关键工程设计

1. **零终端 OAuth 授权状态机与 `.env` 热重载**
   - `AuthService.start_oauth_flow()` 合并「自动注册 OAuth Client ID 并原子写入 `~/.cairn/.env`」与「后台 `OAuthBuilder.build_async(on_url)` 回调监听」为单一流程：前端立即获取 `auth_url` 打开授权页并轮询 `/api/auth/status`，回调完成后自动热刷新内存 `CairnSettings` 并重置缓存的 `HistorySyncer`，全程无需重启进程。
   - 任何 API 接口绝不回传 `app_secret`、`access_token`、`client_id` 明文或飞书密钥。
2. **结构化领域异常解耦（`core/errors.py`）**
   - 底层仅抛出带机器可读错误码的领域异常（如 `AuthRequiredError(code="AUTH_REQUIRED", action="connect_longbridge")`、`MonitorLockError(code="MONITOR_LOCKED")`），严禁在领域层硬编码终端命令提示。
   - Web 端全局拦截 `AUTH_REQUIRED` 并自动弹出连接授权弹窗；CLI 端则渲染为可读终端提示。
3. **跨进程单 WebSocket 防冲突锁（`~/.cairn/data/.monitor.lock`）**
   - Longbridge 单账号仅允许 1 条行情 WebSocket。`RuntimeManager` 启动 `QuoteHub` 前先写入带 PID / 来源（`cli` / `web`）的原子锁文件，并探测已有锁 PID 存活状态（自动清理异常退出遗留的僵死锁）。
   - 若终端或 `cairn daemon` 已启动监控，Web 端自动识别外部运行态并降级为只读实时观测，杜绝互踢下线。
4. **Web 端交易安全边界**
   - Web 端启动监控强制锁定 `ExecutionMode.SIGNAL_ONLY`，不暴露任何直连下单或实盘切换接口；实盘/模拟盘仍需通过 CLI 显式校验 `CAIRN_CONFIRM_MEMBER_ID` 或独立 Token 凭证。
5. **A 股盘中智能分流与双源对齐兜底（`QuoteHub` + `data/cn_intraday_feed.py`）**
   - 针对长桥 OpenAPI WebSocket 盘中不推送 A 股 `Confirmed` 分钟线，以及 `CN_Connect` 免费包对非中华通个股与 A 股指数固定 15 分钟延时的问题，`QuoteHub` 仅在 A 股盘中时段且 WS 静默超过 90 秒时，每分钟 `:05` 秒触发轻量化兜底补拉：
     - **中华通实时标的**：继续走长桥官方 `candlesticks()`（0 延迟、10 req/s 额度、不耗历史配额）；
     - **自动识别的长桥 15 分钟延时标的**：自动升级至 `CnIntradayFeed`（东方财富 `fqt=0` 主用 + 腾讯 `mkline` 备用），按 `timestamp = 源时间 - period`（bar open UTC）与 `volume = raw_volume × 100` 精确对齐后落盘并驱动策略，内置单源随机抖动限频与连续失败 3 次冷却 10 分钟的熔断器（全失败自动降级回长桥）；
     - **盘后封口**：每天 `15:00` 后 `daily_sync:cn,hk` 仍按长桥官方口径完整覆盖校准（补齐 `15:00` 尾盘竞价）。
6. **运行态热同步与模拟影子账本对账（`RuntimeManager` + `QuoteHub` + `OrderManager`）**
   - `monitor_strategies` 增删改/启停与 `channel_prefs` 切换均实时同步运行中的 `QuoteHub`：活跃盘中策略签名变更时自动热重载订阅，全部盘中策略停用时自动停止 `QuoteHub` 并释放唯一行情 WS（保持独立的飞书/微信机器人持续在线）；`QuoteHub` 每根定型 K 线均二次核验数据库启停状态、策略级 `channels` 与 `buy_only` 规则。
   - 在非 `shadow_only` 模拟双写模式下，`QuoteHub` 启动对账与 `OrderManager` 卖出检查均同时核验券商 `available_quantity` 与总持仓 `quantity`：仅当券商总持仓确认为 `0`（如被外部调仓或手动平仓）时自动核销本地 `paper_positions` 残留影子持仓，避免幽灵持仓反复触发止损卖出告警；若总持仓 `> 0` 且仅可用为 `0`（如 T+1 或挂单冻结），则严格保留本地持仓不做误核销。

---

## 5. 本地分钟线缓存存储设计

### 5.1 分离“不可变行情分片”与“可变状态元数据”

| 存储层 | 路径（默认在 `~/.cairn/`，支持 `CAIRN_HOME` 覆盖） | 引擎 | 职责与优势 |
| :--- | :--- | :--- | :--- |
| **配置与凭证** | `~/.cairn/.env`、`~/.cairn/config/{universe,strategies}.yaml` | Pydantic Settings + YAML | 任意目录调用 `cairn` / `cairn web` 均读取同一份配置与密钥（`cairn init` 自动初始化模板）。 |
| **K 线列式缓存（唯一 K 线真理源）** | `~/.cairn/data/cache/bars/{market}/{period}/{session}/{symbol}/{year}.parquet` | Polars 写（原子 `.tmp` 替换）+ DuckDB 读（内存实例） | 全系统所有 `1m`/`1h`/`day` 原始不复权 OHLCV K 线的唯一存储位置，被 Web 研究、回测、实盘监控与因子打分统一复用；Zstd 压缩比高（20,000 根 1m Bar 仅约 `0.44 MB`），读写互不锁库。 |
| **宏观与因子扩展归档（非 K 线）** | `~/.cairn/data/macro/{fund_nav,fund_share,daily_basic,index_dailybasic,flows,macro,sw_daily,...}/*.parquet` | Polars Zstd 原子写 | 仅存非 K 线的扩展研究表（ETF 净值/份额、估值、资金流、申万行业、宏观与财报）；严禁与 `cache/bars/` 重复存 K 线，计算折溢价与比率时收盘价直读 `MarketDataStore`。 |
| **元数据与偏好库** | `~/.cairn/data/cairn_state.sqlite`、`~/.cairn/data/daemon.json`、`~/.cairn/data/.monitor.lock` | SQLite WAL 模式 + 原子 JSON | 维护 `monthly_symbol_quota`、`provider_daily_quota`（金十等按日按工具限流账本，北京时间自然日重置）、`sync_coverage`（水位线与账户历史下限）、`security_static`、`symbol_catalog`（26,000+ 三地证券名称检索目录）、`corp_actions`、`signals_log`、`orders_log`、`monitor_strategies`、`channel_prefs`、`feishu_targets`（飞书多群/多目标按策略定向推送路由）、`ai_analyses`（AI 研判快照与前向准度验证）、`user_favorites`（全球行情红心收藏等高价值用户偏好，自动随 Google Drive WAL 热快照备份）、守护进程状态与单 WS 锁。 |
| **运维诊断与错误日志库** | `~/.cairn/data/cairn_ops.sqlite` | 独立 SQLite WAL 模式 | 专门记录 `api_error_logs`（Web 5xx 接口错误、东财/CNN/Crypto 上游拉取失败、每日同步/补洞 15 次重试耗尽与备份/目录失败明细）、`job_runs`（定时任务执行历史、耗时、重试数与飞书告警状态）与 `verified_gaps`（已核实源头无成交的 1m 空洞，避免重复白拉），与核心 `cairn_state.sqlite` 彻底写隔离，支持默认 30 天滚动裁剪，不阻塞核心配额/同步写锁也不膨胀核心热备快照。 |
| **守护进程日志** | `~/.cairn/logs/cairn-daemon.log` | 标准库自动 20 MB 轮转 | 记录后台 `monitor` / `bot` 实时输出，支持 `cairn daemon logs -f`。 |

### 5.2 单一 K 线真理源 + 动态前复权

- 所有入库 K 线严格拉取 `AdjustType.NoAdjust`（原始不复权价格）并按 `(timestamp)` 主键去重排序，**全系统仅保留 `cache/bars/` 一份 K 线底表**。
- 分红拆股事件（含 Tushare 股票 `adj_factor` / ETF `fund_adj`、以及无 Tushare 时的 Longbridge `ForwardAdjust` vs `NoAdjust` 仿射反推 `longbridge_fwd_diff`）统一存入 `cairn_state.sqlite` 的 `corp_actions` 表，查询 `load_bars(..., adjust=AdjustMode.FORWARD)` 时按除权日动态乘性折算。
- 优势：历史已确定的 K 线永远无需因未来除权除息重拉，也不会因多套 K 线更新周期不一致而出现“定时任务已同步最新交易日、研究/回测页却仍停留在旧日期”的数据分裂。

---

## 6. 三地市场交易规则差异矩阵

| 维度 | A 股（`CN`） | 港股（`HK`） | 美股（`US`） |
| :--- | :--- | :--- | :--- |
| **交收制度** | `T+1`（当日买入次日方可卖出） | `T+0` | `T+0` |
| **最小交易单位** | `100` 股（1 手） | 按各股 `lot_size`（来自 `static_info`） | `1` 股（可选碎股） |
| **成交量口径转换** | SDK 返回**手** → 入库自动 `×100` 转为**股** | 原值即**股** | 原值即**股** |
| **涨跌停限制** | 主板 ±10%，创业板（300/301）/科创板（688）±20% | 无 | 无 |
| **扩展时段** | 无 | 无 | **23/5 交易**：夜盘 `21:00–04:00 ET` + 盘前 `04:00–09:30` + 常规 `09:30–16:00` + 盘后 `16:00–20:00`（每日 `20:00–21:00 ET` 维护 1 小时；`21:00–23:59 ET` 归属次一交易日） |
| **默认回测费率模型** | 佣金万 2.5（最低 ¥5）+ 卖出印花税 0.05%（ETF 免征） | 佣金万 3 + 双边印花税 0.1%（ETF / 72xx·75xx·77xx 杠杆反向 ETP 免征）+ 平台费 HK$15/笔 | 零佣 + 平台费 $0.0049/股（最低 $0.99）；扩展时段分档滑点（盘前/盘后 ≥10 bps，夜盘 ≥25 bps）且零量柱延迟撮合 |
| **自动下单权限** | **硬锁定禁止（`SIGNAL_ONLY`）** | 支持（默认 `SIGNAL_ONLY`，按需切换） | 支持（默认 `CAIRN_US_OUTSIDE_RTH=RTH_ONLY`；显式开启 `ANY_TIME`/`OVERNIGHT` 时禁 `MO`、碎股强制 `RTH_ONLY`、独立夜盘单笔上限 `CAIRN_US_OVERNIGHT_MAX_NOTIONAL` 与维护窗拦截） |

### 6.1 美股 23/5 交易工程约束

- **统一交易日归属（`core.models.resolve_trading_date`）**：美股 `21:00–23:59 ET`（含周日 `21:00 ET` 开盘）与标记为 `Overnight` 的 `20:00–23:59 ET` K 线统一归属**次一交易日**，贯通动态前复权（`storage.apply_forward_adjust`）、单/多标的回测日切、日度绩效聚合（`metrics.py`）与风控日下单计数重置。
- **1m 缺口巡检按 `(market, session)` 隔离**：`integrity.py` 严格隔离 `intraday` 与 `all` 的同行交易日历，避免 `session=all` 周日夜盘污染常规盘标的；对 `session=all` 仅校验核心常规盘 `09:30–15:59 ET` 连续性，不对夜盘合法零成交分钟误报缺口。
- **策略时段防护与 `QuoteHub` 扩容**：`BaseStrategy.accepts_bar_session(bar)` 支持按策略类或实例 `allowed_sessions` 过滤；`OrbBreakout` 锁定 `Intraday` 锚定 `09:30 ET`、`VwapReversion` 在进入常规盘时自动重锚；订阅美股 `session=all` 时 `QuoteHub` 自动扩容环形缓冲至 `≥1,500` 根并启用跳过 `20:00–21:00 ET` 维护窗的断流巡检。
