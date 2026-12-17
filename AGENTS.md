# AGENTS.md — Cairn（叠石量化）工程与开发规范

本文件为所有参与 `Cairn` 仓库开发的 AI Agent 与人类工程师的最高约束规范。

---

## 1. 核心架构哲学

1. **如无必要，勿增实体（Occam's Razor）**
   - 拒绝为了“看起来完整”而引入多余抽象层、空壳接口、冗余依赖或临时兼容分支。
   - 能用标准库或现有核心依赖（`polars` / `duckdb` / `pydantic` / `httpx`）优雅解决的，不轻易新增第三方包。
2. **一切从架构最合理的行为出发**
   - 遇到需求或缺陷时，先回到数据流与领域边界思考“最合理的长期设计是什么”，而不是打局部补丁。
   - 这是一个个人项目，没有历史包袱，设计时不需要考虑历史逻辑；该删就删，该推倒重来就推倒重来，一切以最合理的架构为主。
   - 做需求应该从全局来看，特别是新加一个功能，得看看现在全局的设计，这个功能应该放在哪里比较好。一个例子就是微信渠道：新增的微信渠道就新增了微信扫码验证。但这个时候，是不是应该把之前漏加的飞书扫码也想想加过来？微信有个渠道，飞书有个渠道，那是不是应该把这两个渠道抽象一下？微信渠道新增了一个指标通知功能。这个功能之前已经有实时监控，那是不是应该加到实时监控里面？诸如此类吧，做新的需求要从全局考虑，保持整个系统最优、最合理。
   - 回测与实盘监控必须共享同一套 `BaseStrategy.on_bar(bar, ctx)` 策略代码与 `Bar` 领域模型，禁止分叉两套指标/信号逻辑。
3. **高内聚、低耦合、模块化封装**
   - 严格维持单向分层依赖，禁止跨层循环引用：
     - `core/`（纯领域模型与配置）← 不依赖任何外层模块
     - `data/`（配额账本、限流器、Parquet+DuckDB 缓存、增量同步器）← 仅依赖 `core/` 与 `broker/auth`
     - `strategy/`（纯策略逻辑与指标）← 仅依赖 `core/`（可无网络、零外部状态运行）
     - `backtest/`（三地市场规则、事件撮合、绩效报告）← 仅依赖 `core/` + `strategy/`
     - `notify/`（终端、macOS、飞书 `lark-oapi` 推卡与 WS 指令路由）← 依赖 `core/` + `data/`
     - `execution/`（事前风控与 OMS 执行）← 依赖 `core/` + `data/`
     - `live/`（单长连接 `QuoteHub` 编排）← 组装 `broker/` + `data/` + `strategy/` + `notify/` + `execution/`
     - `service/`（统一应用服务层：`AuthService` / `RuntimeManager`）← 封装认证热更新、OAuth 网页/终端授权流、Doctor 体检、单 WS 进程锁与监控/飞书机器人生命周期，被 `cli/`、`web/`、`notify/` 平等复用
     - `web/`（FastAPI REST/SSE 与前端静态托管；前端源码位于 `web/`）← 仅组装 `service/` + `data/` + `strategy/` + `backtest/`，不承载策略与风控逻辑，禁止暴露密钥与直连下单接口（Web 端监控强制锁定 `SIGNAL_ONLY`）
     - `cli/`（`cairn` 命令入口）← 仅做参数解析、调用 `service/` 与 Rich 输出渲染，不承载业务逻辑
   - 每个模块对外暴露最小清晰契约，核心纯逻辑（风控、回测规则、命令路由、复权计算、配额账本）必须可脱离网络 100% 单元测试。

---

## 2. 文档组织规范

- **所有技术设计、协议调研、部署与运维文档统一归档在 [`docs/`](docs/) 目录下**：
  - [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)：系统架构、存储模型、三地交易规则与安全边界
  - [`docs/FRONTEND_ARCHITECTURE.md`](docs/FRONTEND_ARCHITECTURE.md)：前端分层架构、URL 路由与 Keep-Alive 状态同步、双图表引擎与扩展规范
  - [`docs/AGENT_DEPLOY_GUIDE.md`](docs/AGENT_DEPLOY_GUIDE.md)：AI Agent 与新环境从零部署、CLI/凭证必需与可选矩阵及验收 SOP
  - [`docs/WEB_UI.md`](docs/WEB_UI.md)：Web 量化可视化工作台架构、开发流与 API 文档
  - [`docs/LONGBRIDGE_RESEARCH.md`](docs/LONGBRIDGE_RESEARCH.md)：Longbridge OpenAPI / CLI / SDK 5.5.0 限频、配额与实测踩坑参考
  - [`docs/FEISHU_BOT_SETUP.md`](docs/FEISHU_BOT_SETUP.md)：飞书自建应用 OpenAPI + WebSocket 长连接接入指南
- 根目录 `README.md` 保持精炼，仅保留项目定位、快速上手命令与 `docs/` 导航索引。
- 修改核心架构、数据表结构、CLI 子命令或交易安全规则时，**必须同步更新对应 `docs/` 文档**。
- 严禁将个人账户余额、Member ID、App Secret、Token 或 `.env` 写入 `docs/` 或提交到 Git。

---

## 3. 量化领域不可违背的工程铁律

以下规则均基于实盘与真机接口实测沉淀，任何重构不得破坏：

1. **A 股硬锁定只读（`SIGNAL_ONLY`）**
   - Longbridge OpenAPI 不支持 A 股自动交易；`RiskManager` 必须硬拦截所有 `.SH` / `.SZ` 订单，A 股只做行情缓存、回测、监控与信号推送。
2. **单一 K 线真理源（Single Source of Truth）+ 原始不复权（`NoAdjust`）+ 动态复权**
   - **唯一 K 线存储**：全系统所有标的的 OHLCV K 线（`1m` / `1h` / `day`）**只能**存于 `MarketDataStore`（`~/.cairn/data/cache/bars/`）的 `NoAdjust` 原始不复权 Parquet 分区；Web 行情研究、单/多标的回测、网格寻优、实时监控与因子打分必须统一从此读取，**严禁在 `macro/` 或其他目录保存重复/平行的 K 线表**（如 `index_daily`、`fund_daily`），杜绝多套 K 线更新不同步造成的数据分裂。
   - **职责分离**：`~/.cairn/data/macro/`（`MacroDataStore`）仅存放非 K 线的扩展研究数据（如 ETF 净值 `fund_nav`、份额 `fund_share`、估值 `daily_basic`/`index_dailybasic`、资金流 `flows`、宏观经济与财报指标）；需要收盘价计算折溢价或比率时，必须从 `MarketDataStore` 读取。
   - **统一动态复权**：所有分红、派息、拆合股事件（含长桥 `corp_actions`、Tushare `adj_factor`、A 股 ETF `fund_nav` 复权净值跳变、美股拆股与分红）统一归一写入 `cairn_state.sqlite` 的 `corp_actions` 表，查询时通过 `MarketDataStore.load_bars(..., adjust=AdjustMode.FORWARD)` 动态计算前复权，避免除权日产生拼接跳空断层。
   - **缓存优先**：同步历史数据前必须先核查 `sync_coverage` 水位线，命中本地已确定区间时必须做到 **0 API 请求**。
3. **三地数据口径强制标准化**
   - **成交量单位**：Longbridge 对 A 股返回**手（100 股）**、港美股返回**股**；入库统一归一化为 `volume`（股），同时保留 `raw_volume` 审计字段。
   - **Longbridge SDK 双向时区**：Python SDK 5.5.0 返回的 `candle.timestamp` 为**本机时区 naive `datetime`**，入库必须准确转为 UTC；而 `history_candlesticks_by_offset(..., time=...)` 传入游标必须转为**交易所本地时区**（`America/New_York` / `Asia/Hong_Kong` / `Asia/Shanghai`）。
4. **严格遵守免费配额与双限流约束**
   - 历史 K 线限流器不得高于 `55 次 / 30 秒`（官方上限 60/30s）且同标的保留间隔防 `301606`；新标的查询前必须过 `StateDatabase` 月度独立标的账本（`QuotaLedger`）防 `301607`。
   - 交易 API 限流器不得高于 `25 次 / 30 秒`、间隔 `≥ 50ms`（SDK `TradeContext` 不自动流控），且必须传唯一 `client_request_id` 保证幂等。
   - 单账号仅允许 1 条行情 WebSocket 长连接：离线拉取（`sync` / `doctor` / `/quote`）一律走 `QuoteTransport.Http`，绝不抢占 `monitor` 的 WebSocket。
5. **实盘与模拟盘安全边界**
   - 严禁在 OAuth 模式下启用 `PAPER` 模拟盘（Longbridge 服务端在 OAuth 下忽略 `enable_papertrading` 并直连实盘）。
   - 平仓卖出前必须校验 `available_quantity`；美股盘前/盘后/夜盘禁止 `MO`，碎股强制 `RTH_ONLY`；实盘 `LIVE` 必须显式核验 `CAIRN_CONFIRM_MEMBER_ID`。
6. **飞书 WebSocket 隔离**
   - `lark_oapi.ws.Client` 必须在独立后台线程和独立事件循环中运行，禁止与主 `asyncio` 循环冲突；Cairn 应使用独立飞书自建应用，不与 `botmux` 共用同一个 `App ID`。

---

## 4. 代码质量与提交检查清单

- **环境管理**：统一使用 `uv`（Python `>=3.12,<3.14`），不手动修改 `.venv`。
- **编码风格**：所有公共函数与数据模型使用显式类型注解（`from __future__ import annotations`）；不静默吞掉关键交易/网络异常；写盘使用临时文件 + `os.replace` 原子替换。
- **提交前必跑**：
  ```bash
  uv run pytest -v
  git status   # 确认未包含 .env、data/、reports/ 或任何密钥文件
  ```
- 提交信息遵循 Conventional Commits（如 `feat:`、`fix:`、`docs:`、`refactor:`、`test:`）。
