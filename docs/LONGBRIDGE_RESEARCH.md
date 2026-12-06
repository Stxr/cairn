# Longbridge OpenAPI / CLI / SDK 调研与工程参考

> 基于 Longbridge CLI `v0.32.0`、Python SDK `longbridge==5.5.0` 及 `open.longbridge.com` 官方文档与实测沉淀，作为 Cairn 开发的权威约束参考。

---

## 1. 选型定位：CLI vs `longbridge serve` vs Python SDK

| 接入方式 | 适用场景 | 不适用场景 |
| :--- | :--- | :--- |
| **`longbridge` CLI（v0.30+ 纯 HTTP REST）** | 人工投研查询、`screener` 选股、`macrodata`、`quant run`（Navi/PineScript 服务端快速回测）、日常账户巡检 | 实盘分钟线高频轮询（进程开销 + 频控冲突）；自动化下单（强制两步 `--execute <CODE>` 门禁）；`--format json` 面向 AI 展示不承诺结构不变 |
| **`longbridge serve`（JSON-RPC 2.0）** | 无官方 SDK 语言的轻量看板/桌面插件 | 实盘量化主引擎（暂未暴露 `subscribe_candlesticks` 推送与 `PushOrderChanged` 成交推送，下单仍受 `"execute"` 门禁约束） |
| **官方 Python SDK（`longbridge>=5.5.0`）** | **Cairn 核心底座**：历史同步（`QuoteTransport.Http`）、唯一长连接实时分钟线推送（`subscribe_candlesticks` + `PushCandlestickMode.Confirmed`）、港美股 OMS 下单 | — |

> 注：旧包名 `longport` 已被官方废弃，新项目一律使用 `longbridge`。

---

## 2. 官方硬性限频与连接上限

| 接口类别 | 官方限制 | Cairn 工程配置 |
| :--- | :--- | :--- |
| **通用行情 Pull API** | ≤ **10 次 / 1 秒**，并发 ≤ 5（令牌桶）；同标的 ~57ms 内连续请求可能触发 `301606` | SDK `QuoteContext` 自动流控；离线的 `sync` / `doctor` / `/quote` 统一使用 `QuoteTransport.Http` |
| **历史 K 线 Pull API**（`history_candlesticks_*`） | ≤ **60 次 / 30 秒**（均 2 次/秒），单次最多 **1,000 根** | `AsyncSlidingWindowLimiter(55, 30.0, per_key_interval_seconds=0.12)` + `301606` 指数退避 |
| **WebSocket 行情长连接** | 单账号仅 **1 条**长连接；最多同时订阅 **500 个标的**（按标的去重计数） | 单一 `QuoteHub` 集中订阅；严禁同账号同时开启多个 WS 进程或 `longbridge tui` |
| **交易 API**（`TradeContext`） | ≤ **30 次 / 30 秒**，间隔 ≥ **0.02 秒**（**SDK 不自动流控**） | `AsyncSlidingWindowLimiter(25, 30.0, min_interval_seconds=0.05)` + 唯一 `client_request_id` |

---

## 3. 免费与付费权限、历史配额阶梯

### 3.1 免费 vs 付费边界

- **免费**：交易/账户/资产/订单/网格/基本面/财报/新闻/宏观/选股器/`quant run`、WebSocket 实时推送、REST 拉取；随账户赠送 **美股 LV1（含盘前/盘后/夜盘）**、**港股 LV1（推广）**、**A 股 LV1（中华通；仅中国大陆 IP 实时，海外 IP 延迟 15 分钟）**。
- **独立付费（OpenAPI 与 App/PC/Web 权限完全独立、不互通）**：
  - `HK_L2_International_OpenAPI`（港股 10 档深度 + 券商队列）
  - `US_OPRA_LV1_OpenAPI`（美股期权实时报价与推送）
  - 均在长桥 App → 我的 → 我的行情 → 行情商店按月单独订阅。
- **暂不支持**：新加坡股（SG）OpenAPI 实时行情、美股期权历史 K 线、A 股 OpenAPI 自动下单。

### 3.2 历史 K 线月度独立标的配额与分钟线深度

规则：按**自然月**重置不结转；**同月重复查询同一标的只计 1 次额度**；资产/交易达标次交易日生效；超限返回错误码 `301607`。

| 账户资产 / 月成交档位 | 每月独立标的上限 | 分钟线可回溯年限（按自然月滚动） |
| :--- | :---: | :--- |
| 仅开户 | 100 | 近 **3 年**（`< 80,000 HKD`） |
| 总资产 ≥ HKD 10,000 | 400 | 近 **3 年** |
| 总资产 ≥ HKD 80,000 | **600** | 近 **8 年**（性价比最高拐点） |
| 总资产 ≥ HKD 400,000 或 月成交 > 160 | 1,000 | 近 8 年 |
| 总资产 ≥ HKD 4,000,000 或 月成交 > 1,600 | 2,000 | 近 8 年 |
| 总资产 ≥ HKD 6,000,000 或 月成交 > 2,500 | 3,000 | 近 8 年 |

服务端历史库存最早日期：
- 港股：日线 `2004-06` 起，分钟线 `2008-11` 起；
- 美股：日线 `2010-06` 起，分钟线 `2003-09` 起；
- A 股：日线 `1999-11` 起，分钟线 `2022-08` 起。
- 越界查询时服务端返回精确错误：`code=301600, message="out of minute candlestick limit begin date:YYYY-MM-DD"`，`HistorySyncer` 会自动捕获并记录下限。

---

## 4. 实测验证的关键 SDK 坑点（已在 Cairn 中修复封装）

1. **双向时区不一致**：
   - 响应 `candle.timestamp` 为**本机操作系统时区的 naive `datetime`**（例如在 `+08:00` 机器上返回北京时间），需用 `.astimezone(timezone.utc)` 转为 UTC 入库。
   - 请求 `history_candlesticks_by_offset(..., time=...)` 服务端按**交易所本地时区**（美股 `America/New_York`、港股 `Asia/Hong_Kong`、A 股 `Asia/Shanghai`）解释 `time`，分页游标必须先转换到对应交易所时区再剥离 `tzinfo`。
2. **A 股成交量单位差异**：A 股 `volume` 返回**手（100 股）**，港美股返回**股**；入库统一换算为股。
3. **美股 23/5 全时段单日截断与交易日归属**：美股 23/5 交易（`21:00–04:00` 夜盘 + `04:00–09:30` 盘前 + `09:30–16:00` 常规 + `16:00–20:00` 盘后，每日 `20:00–21:00 ET` 维护 1 小时）下 `--session all` 单日可达 ~1,380 根 1m Bar，超过单次 1,000 根上限，历史回补必须走 `history_candlesticks_by_offset` 向前回溯分页，不可按日整天调用 `by_date`；同时 `21:00–23:59 ET`（含周日开盘）按规则归属次一交易日，实时报价需结合 `SecurityQuote.{pre_market_quote,post_market_quote,overnight_quote}` 解析。
4. **模拟盘开关在 OAuth 模式下失效**：官方明确警示 OAuth 下 `enable_papertrading=True` 服务端不做校验，会静默打到实盘；启用模拟盘必须使用物理隔离的 Paper Account API Token（`CAIRN_AUTH_MODE=token`）。
5. **平仓与美股订单约束**：无独立平仓接口，卖出前必须查 `available_quantity`；美股盘前/盘后/夜盘禁 `MO`；美股碎股必须 `outside_rth=RTH_ONLY`（否则 `603200`）。
6. **合规红线**：依据《Longbridge API Non-Commercial Licence Agreement》，OpenAPI 仅限个人非商业用途，禁止转售/二次分发数据或对外商业跟单服务。
