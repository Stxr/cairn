# Cairn Web 量化可视化工作台使用指南

`Cairn Web` 是与 `cairn` CLI、飞书 WebSocket 机器人并列的第三套交互表现层，采用 **FastAPI + React (Vite/TypeScript) + Tailwind CSS + TradingView Lightweight Charts v5 + Apache ECharts**，面向港股（HK）、美股（US）、A 股（CN）提供专业暗色金融终端体验。

> 前端分层架构图、自研路由器与 Keep-Alive 协调机制、状态分层及扩展开发规范详见 [`docs/FRONTEND_ARCHITECTURE.md`](FRONTEND_ARCHITECTURE.md)。

---

## 1. 技术选型与架构定位（ADR 摘要）

| 层级 | 技术栈 | 职责 |
| :--- | :--- | :--- |
| **统一应用服务层** | `src/cairn/service/` (`AuthService` + `RuntimeManager`) | 与 CLI、飞书共享 OAuth/Token 认证热重载、Doctor 体检、单 WS 进程锁与实时监控生命周期 |
| **后端 API 与静态托管** | `FastAPI` + `Uvicorn` (`src/cairn/web/`) | 复用 `MarketDataStore`（DuckDB 零锁读 Parquet）、`StateDatabase`（SQLite WAL）、`BacktestEngine` 与 `run_parameter_grid`，提供 REST + SSE 接口并托管 `web/dist/` 静态产物 |
| **前端应用** | `React 19` + `Vite` + `TypeScript` + `Tailwind CSS v4` (`web/`) | 纯展示与交互工作台，**零策略/指标计算逻辑分叉**，所有指标序列与回测结果均由 Python 内核统一产出 |
| **金融 K 线主图** | `TradingView Lightweight Charts v5` | Canvas 渲染，支持多副图（主图 K 线 + EMA/布林带/ORB 叠加 + 买卖点箭头 Marker；副图成交量 + RSI/量比），自动折叠非交易时段空隙 |
| **绩效与寻优分析图** | `Apache ECharts` | 净值 vs 基准与水下回撤双图联动、单笔回合盈亏分布、日收益柱状图、2D 参数寻优热力图 |

### 为什么这样选型？

1. **图表双引擎组合（Lightweight Charts v5 + ECharts）**：
   - 分钟级回测往往包含上万根 K 线，SVG 渲染容易卡顿；Lightweight Charts v5 基于 Canvas 60fps 渲染、原生支持多副图与插件化买卖点 Marker，且横轴天然按 Bar 索引折叠港/A 股午休与美股跨夜空隙。
   - ECharts 补齐金融统计分析短板（水下回撤双图联动、回合盈亏分布、2D 参数寻优热力图），相比 Plotly 体积更轻、深色金融终端视觉质感与交互响应更优。
2. **前后端分离 + 单进程静态托管（FastAPI + React vs NiceGUI / Streamlit）**：
   - Streamlit 的整页重跑模型在“点成交明细定位 K 线 / 调参局部刷新”等高频量化交互下体验割裂；NiceGUI 深度定制 Lightweight Charts v5 多副图仍需大量 JS 胶水且视觉上限受限于后台组件风格。
   - 采用 React + Vite 构建后由 `cairn web` 单进程静态托管，既拥有专业暗色金融终端的交互与视觉上限，又保持日常使用单命令零心智负担。

> **主目录与实时监控共存**：`cairn web` 默认锚定 `~/.cairn/`（与 `cairn`、`cairn daemon` 共享同一份 `.env`、`config/` 与 Parquet 缓存）。得益于 Parquet 不可变分片 + DuckDB 内存读 + SQLite WAL + `.monitor.lock` 单 WS 锁，Web 工作台既可直接启停 `QuoteHub` 监控，也可在终端已有 `cairn daemon` 运行时无缝切换为只读实时观测。

---

## 2. 快速启动

### 方式一：单进程生产模式（推荐日常使用）

```bash
# 1. 首次构建前端静态产物（需 Node.js + pnpm）
pnpm --dir web install
pnpm --dir web build

# 2. 前台启动 Cairn Web 工作台（默认监听 0.0.0.0:8787，同时支持本机 127.0.0.1 与局域网访问并自动打开浏览器）
cairn web

# 或作为后台守护进程常驻（Web 工作台 + 实时监控 + 飞书 WS 三合一，并在启动与 status 中同时展示本机与局域网链接）
cairn daemon start
cairn daemon status
```

常用参数：

```bash
cairn web --port 8787 --no-open
cairn web --host 127.0.0.1 --port 9000   # 仅限本机访问
```

### 方式二：前后端热更新开发模式

在两个终端中分别运行：

```bash
# 终端 1：启动 FastAPI 后端 API
cairn web --port 8787 --no-open

# 终端 2：启动 Vite 前端热更新（自动代理 /api 到 127.0.0.1:8787）
pnpm --dir web dev
```

访问 `http://localhost:5173`，后端 OpenAPI 交互文档位于 `http://127.0.0.1:8787/api/docs`。

---

## 3. 企业级左侧导航、URL 路由体系与十一大工作区（与 CLI 能力全面共通）

> **URL 路由与深链接分享**：全站采用基于浏览器 History API 的零依赖路由体系（`web/src/lib/router.ts`），搭配 FastAPI SPA Fallback 托管。每个工作区均有语义化路径，支持刷新保活、浏览器前进/后退、`Cmd/Ctrl + 点击` 新标签页打开，以及顶部一键「分享」复制含当前核心选项的完整 URL（默认选项自动省略以保持链接简洁）。
>
> | 路由路径 | 工作区 | 体现于 URL 的核心参数（非默认值时自动同步） |
> | :--- | :--- | :--- |
> | `/markets` | 全球市场行情 | `group`、`as_of`、`asset`、`period`、`macro` |
> | `/research` | 大盘与历史研究 | `symbol`、`period`、`days`（`start`/`end`）、`adjust`、`session`、`ind` |
> | `/intel` | 资讯与 AI 投研 | `view`（`macro_csi300`）、`symbol`、`feed`、`period`、`scope` |
> | `/backtest` | 单标的回测（默认） | `symbol`、`period`、`strategy`、`days`（`start`/`end`）、`adjust`、`session`、`capital`、`pos`、`yield`、`slippage`、`tab`、`p.<param>`、`focus` |
> | `/portfolio` | 多标的组合回测 | `allocs`、`strategy`、`period`、`days`（`start`/`end`）、`rebalance`、`drift`、`yield`、`capital`、`pos`、`slippage`、`adjust`、`session`、`p.<param>` |
> | `/compare` | 策略与标的横评 | `mode`、`symbol`、`strategy`、`symbols`、`period`、`metric`、`days`（`start`/`end`）、`adjust`、`session`、`capital`、`pos`、`yield`、`slippage` |
> | `/grid` | 参数网格寻优 | `symbol`、`period`、`strategy`、`metric`、`days`（`start`/`end`）、`adjust`、`session`、`capital`、`pos`、`yield`、`slippage`、`x`、`y` |
> | `/monitor` | 实时监控看板 | `tab`（`signals`/`orders`/`events`）、`market`、`side` |
> | `/cache` | 缓存与配额 | `symbol`、`period`、`adjust`、`q` |
> | `/ops` | 运维中心 | `hours`、`lookback`、`market`、`source` |
> | `/system` | 连接与体检 | — |
>
> **零终端闭环体验**：任意需要联网拉取或启动监控的操作若检测到尚未认证，后端返回结构化 `AUTH_REQUIRED`，前端会自动弹出 **Longbridge 一键连接弹窗**（自动完成 OAuth 客户端注册、写 `.env` 热生效并打开浏览器授权，或直接填写 Token 凭证），全程无需回终端敲命令或重启服务。
>
> **新手友好 `?` 知识浮层**：策略下拉选项与标题、K 线图所有主图/副图指标徽章、常用指标选择条、全球宏观资产卡片以及回测六大 KPI 卡片（总收益/α、夏普/索提诺/卡玛、最大回撤、胜率/盈亏比、最终净值、摩擦成本）均配有可点击 `?` 白话解读卡片，降低量化入门门槛。

> **全站交互参数持久化与统一原语**：前端接入 **`ahooks`** 与 **`dayjs`**（启用 `utc` / `timezone` / `customParseFormat` 插件），通过统一持久化封装（`web/src/hooks/usePersistedState.ts`，基于 `ahooks.useLocalStorageState` + `listenStorageChange`）、`ahooks` 常用 Hooks（`useInterval`、`useResponsive`、`useClickAway`、`useKeyPress`、`useDebounce`）、统一日期时间工具（`web/src/lib/date.ts`）与统一时间窗口组件（`web/src/components/ui/TimeWindowControls.tsx`），将各工作区的 K 线周期、时间窗口/自定义日期区间、复权口径、交易时段、叠加指标、宏观图区间、同步/运维筛选项以及当前导航页与侧边栏状态统一持久化至 `localStorage`（带 Schema 校验与同/跨标签页同步），切股或刷新页面均不会重置已选周期与窗口。

左侧可折叠企业导航栏按 4 大业务分组组织 9 个独立页面：

### 📊 行情与投研
1. **全球市场行情（Global Markets）**
   - 覆盖 6 大资产维度（中国 A 股 6 大指数、香港恒生系列、美国标普/纳指/道指/罗素、日韩台/德英股指、伦敦金/银/COMEX 金/WTI & 布伦特原油/铜、离岸人民币/美元指数/港币/日元/欧元/中美 10 年国债收益率/恐慌 VXX/比特币 ETF），零长桥配额消耗并与长桥收盘价精确对齐。
   - 顶部内置**市场温度与宏观情绪仪表盘**（港/美/A 三地市场温度、CNN/加密恐慌贪婪、金银比、中美 10Y 利差）与独立**「中美宏观经济」** 8 项核心指标区（**美国 CPI/核心 CPI、美国核心 PPI、中国 CPI、中国 PPI 与 PPI−CPI 剪刀差、美联储联邦基金目标利率、中国 M2/M1 货币增速与剪刀差、中国制造业/非制造业 PMI、美国 ISM 制造业/服务业 PMI**）；**全部卡片均支持点击原地展开交互式折线/面积走势大卡（支持追溯近 3 年、默认展示近 1 年）**及顶部时间轴历史回溯。
   - 支持**红心（♥）卡片收藏与扁平「收藏」视图**：每张全球行情卡片、宏观比值卡片与中美宏观经济卡片右上角均可一键点亮收藏，持久化存于本地 SQLite（`cairn_state.sqlite` 的 `user_favorites` 表，跨浏览器同步并随 Google Drive 自动热备），点击顶部 `♥ 收藏` 筛选后直接平铺汇聚所有收藏卡片、不再按板块分类。
   - 内置**吸顶历史时间轴滑块（带进度条正下方跟手日期气泡与悬停预览、松手刷新）与暗色自定义日历**（默认最新实时行情 + 30s 自动刷新，可回溯**近 3 年**任意历史日期快照，内置 1 周/1 月/3 月/半年/1 年/3 年快捷跳点）；首屏完整呈现全球 6 大板块卡片，**点击任意卡片在该行正下方原地展开全宽 K 线大卡（再次点击或按 `Esc` 收起）**，展开期间顶部时间轴仍可实时拖动联动，日线支持追溯近 3 年（默认视口展示近 1 年，拖曳或点「全览」可看完整 3 年），支持切换 `1h` 小时线与当日 `5m`/`1m` 分钟线、叠加常用技术指标与一键联动长桥研究/回测。
2. **大盘与历史研究（Market Research）**
   - 面向纯看盘与历史走势复盘，**无策略买卖点干扰**，默认标的为**创业板指（`399006.SZ`）**、默认 `day`（日线）+ 最近 `1 年` 窗口，支持港/美/A 大盘指数与个股搜索、周期/窗口/前复权/交易时段切换及缺失自动拉取；标的、K 线周期、时间窗口、复权口径、交易时段与叠加指标均持久化于浏览器 `localStorage`（`cairn.research.prefs.v2`），切股不会重置已选周期与窗口。
   - **自由叠加常用技术指标**（全部由 Python `cairn.strategy.indicators` 统一计算，零前端逻辑分叉）：主图叠加 `MA (5/10/20/60)`、`EMA (12/26/60)`、`BOLL`、`VWAP`；独立多副图 `VOL (量柱 + MA5/20)`、`MACD (DIF/DEA + 红绿能量柱)`、`RSI`、`KDJ`、`MFI`、`RVOL`，各副图按量纲独立分屏展示，并支持按需展开该标的长桥关联资讯或一键带入单标的回测。
2. **资讯与 AI 投研（News & AI Intel）**
   - 通过 Longbridge `AsyncContentContext` 与 `AsyncQuoteContext` 实时展示港/美/A 三地**市场温度计（温度/估值/情绪）**、个股**长桥实时资讯**与**社区热议**（带 180s TTL 缓存）。
   - 内置**可插拔 AI 深度研判与自动回测闭环**（通过 `LLMProvider` 抽象与具体厂商解耦，当前默认 Google Gemini，`CAIRN_AI_PROVIDER=gemini`）：一键综合 K 线量价特征（VWAP/RVOL/CMF/MFI/OBV）+ **全部内置确定性策略自动回测验证结果** + 长桥资讯输出结构化方向评级、量价诊断、资讯催化、支撑/阻力位、风险提示与实测背书的策略推荐，并支持**一键套用任意策略跳转回测**。
   - 内置**AI 研判准度追踪台账**（SQLite `ai_analyses` 自动核算方向命中率与按模型统计）与**A 股宏观看板 · 头部沪深300 ETF 市值占比**（读取本地 Parquet 宏观归档库 `~/.cairn/data/macro/`）。

### 🧪 量化实验室
4. **单标的回测（Backtest Workbench）**
   - **缓存优先 + 缺失自动拉取**：本地有缓存时直接走 DuckDB 零 API 消耗；本地无缓存且开启「缓存缺失时自动拉取」（默认开启）时，后端自动通过统一 `DataSyncService`（支持 Longbridge HTTP 与 Tushare 自动路由）拉取落盘并无缝完成回测。
   - **分组策略库**：涵盖**宏观资金流与经济周期策略**（`五维宏观全天候打分卡`，融合股债性价比 ERP + M1 3M 拐头 + 社融信用脉冲 + 300ETF 国家队资金/MA60 + CPI-PPI 剪刀差，严格次月公布日滞后防未来函数；以及 `300ETF 宏观资金流双引擎`，基于四大头部沪深300 ETF 占流通市值比 + 标的 MA60，支持 `0%/50%/100%` 分档仓位与纯脉冲模式）、**量价与短线因子策略**（`隔夜-日内背离低吸`、`强势趋势回踩短线`、`高波防损耗快趋势`、`日内开盘动量（零隔夜）`、`VWAP 量价通道回归`、`VPA 量价动能突破`、`MFI 资金流量共振`，均附带目标研究标的与周期说明）、**AI 融合策略**（`AI 量价资讯融合`，基于可插拔 `LLMProvider` 抽象，严格过滤 `published_at <= bar.timestamp` 防未来函数）以及**经典技术策略**（`EMA 双均线`、`ORB 开盘区间突破`、`RSI + 布林带`）。
   - **专注单标的深度复盘**：默认 1 小时线 + 最近 1 年并支持暗色自定义起止日期；K 线主图自动叠加策略指标线（多副图独立分屏）与买卖点箭头；底部聚焦「完整回合」「成交流水」「长桥资讯」三视图联动，点击任意成交/回合行平滑定位 K 线。
5. **多标的组合回测（Portfolio Backtest）**
   - 基于 `PortfolioBacktestEngine` 共享资金池引擎，支持自定义多只标的配比篮子（内置 `五维宏观全天候 50% 300 + 50% 创业板`、`50% 沪深300 + 50% 创业板双引擎`、`50% 沪深300 + 50% 科创50` 与 `均衡三剑客` 一键模板）、周期再平衡（如每 60 交易日）与空仓货基计息。
   - 复用统一 `BaseStrategy.on_bar()` 与三地交易规则（先卖后买、A 股 ETF 免印花税、T+1 与整手约束），输出组合净值/水下回撤曲线、**分标的 K 线买卖点与宏观指标复盘图（点击任意成交行平滑定位对应标的 K 线）**、**最新一期建议目标仓位卡片**、分标的收益归因与调仓流水。
5. **策略与标的横评（Strategy & Symbol Compare）**
   - 独立全宽择优大屏，支持双模式切换：**同股比策略（选最优策略，单次读盘零重复 IO）** 与 **同策略比股票（选最优标的）**。
   - 顶部展示 Top 3 优胜卡片 + ECharts 横向对比柱状图 + 全宽排序明细表，支持按夏普/总收益/超额 α/卡玛/索提诺/胜率/盈亏比/最小回撤即时重排，并一键载入最优组合跳转「单标的回测」看 K 线。
6. **参数网格寻优（Grid Optimizer）**
   - 支持一维（柱状图）或二维（ECharts 热力图）参数扫描，内置安全上限（单次最多 200 组）并自动跳过非法组合（如 `fast_period >= slow_period`、`oversold >= overbought`）与不支持网格扫描的 AI 策略。
   - 支持按夏普比率、总收益率、索提诺、卡玛、盈亏比、胜率或最小最大回撤排序；**点击热力图任意格子或排行榜行**，一键载入该参数组合并跳转单标的回测展开完整 K 线复盘。

### 📡 实盘与信号
7. **实时监控看板（Live Monitor）**
   - 支持**网页一键启动 / 停止 `QuoteHub` 实时监控**（安全锁定 `SIGNAL_ONLY`，停止监控时保持飞书/微信机器人独立在线）与**飞书 WS 机器人**，内置 `data/.monitor.lock` 跨进程单 WebSocket 防冲突锁（如终端已跑 `cairn monitor`，自动切换为只读实时观测）。
   - **SQLite 动态监控策略 CRUD + 热同步 + 五维宏观全天候 D1 盘后巡检**：所有盘中与 D1 监控策略统一持久化于 SQLite `monitor_strategies`（首次启动自动从 `config/strategies.yaml` 一次性迁移并补齐默认 `macro_all_weather_d1`），以**紧凑可筛选表格**（按周期 `D1/盘中`、启停状态与关键字搜索，参数折叠为摘要并支持点击行展开完整参数与全部标的，固定最大高度滚动）呈现，支持在界面动态新增、编辑、启停、删除策略，按策略自定义标的、周期、参数、推送渠道（可独立勾选飞书/微信/macOS）及仅推买入开关；变更盘中策略或全局通知渠道时自动热同步运行中的 `QuoteHub`（已无启用的盘中策略时自动停机释放 WS）；顶部可直接按勾选开关全局通知渠道并触发盘后巡检或发送**当前状态快照（不污染实盘信号表）**。
   - 顶部内置**默认收起的极简三地自选观察池折叠条**（基于原生 `<details>` 与统一 `WatchlistService`；因后台同步已自动覆盖全量已缓存 `1m` 语料与启用策略标的，默认仅以单行摘要展示自选数与预览价格，展开后保留多选自动补全批量添加、筛选与批量移除），原子写入 `universe.yaml` 并强制 A 股只读，与 CLI `cairn watchlist`、飞书 `/watch` 三端完全同步。
   - 通过 SSE（`/api/monitor/stream`，默认 3 秒间隔）持续推送最新快照、三地观察池最新价与**实时确认 K 线 / 系统事件流**；点击任意历史信号可一键跳转 K 线复盘。
8. **实时模拟交易（Paper Trading，`/paper`，只读）**
   - 汇总全部已配置监控策略的模拟实盘成绩单（在持市值、基于本地最新 1m/D1 K 线的实时盯市浮盈亏、已实现盈亏、闭环胜率与最近触发信号），支持点击策略行过滤下方明细及点击标的直跳「单标的回测」复盘。
   - 提供**当前持仓（SQLite 按策略隔离影子账本）**、**模拟成交流水（含券商委托号与触发理由）**与**长桥模拟盘（`lb_papertrading`）只读对账**三视图（强制仅在 `CAIRN_AUTH_MODE=token` + `CAIRN_EXECUTION_MODE=paper` 且核验通道含 `paper` 时拉取，绝不回显实盘账户，且 Web 端严格不暴露直连下单入口）。

### ⚙️ 数据与系统
8. **缓存与配额（Cache & Quota）**
   - 内置「在线增量同步」工具条，支持按中文简称 / 英文 / 代码多标的自动补全，支持 7 天 / 15 天 / 30 天 / 90 天 / 1 年 / 3 年 / 8 年及自定义日期区间回补。
   - 内置「三地名称目录」一键同步与**Google Drive 云端自动备份状态/定时调度**，展示 `sync_coverage` 本地确定性缓存水位线、Parquet Zstd 磁盘占用与当月免费独立标的配额账本（`used / 380`），并支持一键跳转「大盘与历史研究」或「单标的回测」。
9. **连接与体检（System & Doctor）**
   - 管理 Longbridge 连接状态（OAuth 2.0 一键注册授权 / Token 凭证切换 / `cn|hk|global` 节点热切换）、Tushare 启用开关、运行全链路 **Doctor 系统体检**与外部已查标的月度配额补登（`quota seed`）。
   - 统一**通知渠道管理中心**（飞书自建应用凭证配置与 Card 2.0 渲染、微信原生 iLink 扫码绑定与卡片风 Markdown 渲染、macOS 原生桌面通知），支持逐渠道勾选启停与发送独立标识的**通道联调测试**（严格区分于真实买卖信号，不写入 `signals_log`）。

---

## 4. API 接口概览

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/health` | 健康检查、执行模式、认证就绪状态与 A 股只读护栏 |
| `GET /api/overview` | 顶部全局摘要（认证状态、监控运行态、缓存、配额、策略、信号） |
| `GET /api/auth/status` | Longbridge 认证状态与 OAuth 授权流状态机（绝不回传明文密钥） |
| `POST /api/auth/oauth/start` | 自动注册 OAuth Client（若缺失）并启动浏览器授权流，返回 `auth_url` |
| `POST /api/auth/oauth/cancel` | 取消进行中的 OAuth 授权流程 |
| `POST /api/auth/token` | 保存 API Token 模式凭证至 `.env` 并热生效 |
| `POST /api/auth/prefs` | 热更新接入节点（`auto|cn|hk|global`）与夜盘开关 |
| `POST /api/auth/doctor` | 运行全链路系统体检（等价于 `cairn doctor`） |
| `GET /api/cache` | 本地 Parquet 缓存水位线、静态元数据、名称映射、目录统计与观察池标的列表 |
| `GET /api/symbols/search` | 三地标的自动补全与全目录分页检索（支持 `offset`/`limit` 分段无限加载，优先缓存/观察池 → 本地 SQLite `symbol_catalog` → 首页稀疏时免费在线联想兜底并回写缓存） |
| `GET /api/catalog/status` / `POST /api/catalog/sync` | 查询或同步港/美/A 全市场证券名称目录到本地 SQLite（零 Longbridge 配额消耗） |
| `POST /api/sync` | 缓存优先增量同步指定标的或观察池行情（HTTP 通道） |
| `GET /api/quota` / `POST /api/quota/seed` | 查询或手动补登当月独立标的配额账本 |
| `GET /api/bars` | 按标的/周期/时段/复权口径查询本地历史 K 线，支持可选 `indicators=ma,ema,boll,vwap,vol,macd,rsi,kdj,mfi,rvol` 计算常用技术指标与 `auto_sync=true` 缺失自动拉取 |
| `GET /api/strategies` | 已注册策略模板（含分类/参数 Schema/网格支持标记）、AI Provider 状态与 `strategies.yaml` 实例 |
| `GET /api/markets/global/quotes` | 全球 6 大板块极速实时报价与衍生宏观比值（金银比/中美 10Y 利差），不阻塞于日线历史与海外情绪源；支持磁盘持久化缓存与 SWR 后台刷新 |
| `GET /api/markets/global/timeline` | 全球 34 标的近 3 年交易日时间轴与 30 日迷你折线（支持 `as_of=YYYY-MM-DD` 历史快照切片，2h 磁盘缓存 + SWR） |
| `GET /api/markets/global/macro` | 港/美/A 市场温度（并发拉取）、CNN/加密恐慌贪婪与中美 8 项月度宏观指标（30min/6h 磁盘缓存 + SWR） |
| `GET /api/markets/global` | 全球市场兼容聚合快照接口（含 6 大板块、市场温度、恐慌贪婪、金银比/利差、中美宏观与时间轴，支持 `as_of=YYYY-MM-DD`，零长桥配额） |
| `GET /api/markets/global/kline` | 全球行情单标的日线（近 3 年）/小时线(`1h`)/当日分钟线(`5m`/`1m`) K 线与常用技术指标 |
| `GET /api/markets/global/macro-history` | 港/美/A 市场温度（综合温度+估值+情绪）、CNN/加密恐慌贪婪、金银比与中美 10Y 利差近 3 年日频历史走势序列 |
| `GET /api/markets/global/favorites` / `PUT /api/markets/global/favorites` | 读取或持久化全球市场红心收藏列表至本地 SQLite (`cairn_state.sqlite`) |
| `GET /api/ops/errors` | 查询独立运维错误日志库 (`cairn_ops.sqlite`) 中的近期接口与上游拉取失败记录 |
| `GET /api/ops/report` | 运维中心全量健康报告：常驻守护 `launchd KeepAlive`、4 路定时同步任务、Google Drive 备份、错误热点 Top 与近期任务执行记录 |
| `GET /api/ops/gaps` / `POST /api/ops/repair-gaps` | 扫描本地 1m 分钟线缺口（盘中少根/断电空洞/整日缺失）并后台触发 Longbridge 精确区间补洞（15 次重试 + 飞书告警） |
| `GET /api/ops/audit` | 量化数据质量哨兵：零联网扫描本地 Parquet 缓存与 SQLite 状态，发现未复权悬崖、OHLCV 逻辑倒挂/负值、单真理源违规、假成交额单位偏差与元数据漂移 |
| `GET /api/ops/freshness` | 全库数据新鲜度巡检：零联网汇总三地 `1m`/`day` K 线与 `macro/` 宏观/ETF份额/净值/指数市值/行业/美股ETF 最新日期及滞后样本 |
| `POST /api/ops/sync-daily` / `POST /api/ops/sync-macro` / `POST /api/ops/schedule` / `POST /api/ops/alert-test` | 后台触发每日 K 线+宏观增量同步、独立宏观/ETF/因子增量同步、一键安装/卸载 macOS `launchd` 定时任务与联调测试飞书运维告警卡片 |
| `GET /api/news` | 拉取长桥个股资讯、社区热议与港/美/A 三地市场温度（180s TTL 缓存） |
| `GET /api/jin10/status` / `POST /api/jin10/config` / `POST /api/jin10/test` | 查询金十数据 MCP 状态与北京时间单工具日配额账本（绝不回传明文 Token）、热更新配置与标准 MCP 协议连通测试 |
| `GET /api/jin10/flash` / `GET /api/jin10/news` / `GET /api/jin10/news/{id}` / `GET /api/jin10/calendar` | 金十 7×24 快讯流/搜索、`cursor` 分页深度文章与正文阅读、本周全球宏观财经日历（支持星级/日期/关键词/待公布零额外配额本地筛选） |
| `GET /api/jin10/codes` / `GET /api/jin10/quote` / `GET /api/jin10/quotes` / `GET /api/jin10/kline` | 查询金十 `quote://codes` 97 品种目录、跨市场实时行情与近 24h 1 分钟线（作为日内快照与全球行情跨源兜底，严禁混入 `cache/bars/`） |
| `GET /api/ai/status` | 查询当前可插拔 AI Provider 就绪状态、默认模型（默认 `gemini-4-neon`）与推理档位（默认 `medium`）（绝不回传 API Key） |
| `POST /api/ai/config` | 持久化修改默认 AI Provider / 模型 / 推理思考档位至 `~/.cairn/.env` 并热生效（与 CLI `cairn ai config`、飞书 `/ai` 卡片同步） |
| `POST /api/ai/analyze` | 综合 K 线量价特征 + 自动内置策略回测验证 + 长桥资讯与市场温度生成结构化 AI 研判报告并持久化落盘 |
| `GET /api/ai/history` | 查询历史 AI 研判记录并结合本地缓存后续 K 线核算方向命中率、高置信度命中率与按模型准度统计 |
| `GET /api/macro/csi300-etf-ratio` | 从本地 Parquet 宏观库计算头部 4 只沪深300 ETF 合并市值占沪深300当日流通市值比例日频序列与历史分位；传 `refresh=true` 时先增量拉取最新 `000300.SH` 流通市值、四大 ETF 份额/净值与日线再重算 |
| `POST /api/backtest/run` | 单标的完整回测（支持 `target_weight` 分档仓位、空仓计息与 `auto_sync=true` 缺失自动拉取） |
| `POST /api/backtest/portfolio` | 多标的共享资金池组合回测（支持自定义配比篮子、周期再平衡、空仓货基计息与分标的归因/最新建议目标仓位） |
| `POST /api/backtest/compare-strategies` | 单标的多策略横向对比择优（支持全选或自选策略列表、多指标排序，单次读盘零重复 IO） |
| `POST /api/backtest/batch` | 同策略多自选标的横向回测对比择优（支持 `auto_sync=true` 与多指标排序） |
| `POST /api/backtest/grid` | 1D/2D 参数网格寻优与热力图数据（支持 `auto_sync=true`） |
| `GET /api/watchlist` / `POST /api/watchlist` / `POST /api/watchlist/batch` / `POST /api/watchlist/batch-remove` / `DELETE /api/watchlist/{symbol}` | 查询、单个或批量添加/移除三地观察池（原子写入 `universe.yaml`，共享 `WatchlistService`） |
| `GET /api/channels` / `POST /api/channels/{channel_key}/toggle` / `POST /api/channels/feishu/config` | 统一查询通知渠道状态（飞书/微信/macOS 及其 Render 格式）、勾选启停渠道、在线保存飞书自建应用凭证 |
| `GET /api/channels/feishu/targets` / `POST /api/channels/feishu/targets` / `DELETE /api/channels/feishu/targets/{receive_id}` / `GET /api/channels/feishu/chats` | 飞书多群/多目标定向策略路由 CRUD（按群订阅不同监控策略与运维告警开关）及拉取机器人已加入群聊列表 |
| `GET /api/monitor/strategies` / `POST /api/monitor/strategies` / `DELETE /api/monitor/strategies/{name}` | SQLite 监控策略动态 CRUD（支持盘中与 D1 策略、按策略配置目标渠道、关联定向飞书群组与仅推买入） |
| `GET /api/monitor/snapshot` / `GET /api/monitor/stream` | 实时监控看板快照与 SSE 推送流（含运行态、渠道状态、飞书定向目标、SQLite 策略、D1 宏观状态与实时日志流） |
| `GET /api/paper/summary` | 实时模拟交易只读汇总（按策略成绩单、影子持仓实时盯市盈亏、成交流水及可选 `include_broker=true` 长桥模拟盘只读对账） |
| `POST /api/monitor/start` / `POST /api/monitor/stop` | 启停 `QuoteHub` 单长连接监控（Web 强制锁定 `SIGNAL_ONLY`） |
| `POST /api/monitor/bot/start` / `POST /api/monitor/bot/stop` | 独立启停飞书 WebSocket 长连接机器人 |
| `POST /api/monitor/notify-test` | 发送带 `NotificationKind.TEST` 标识的通道联调测试（不写入 `signals_log`，支持指定 `channels` 或单个 `feishu_target`） |
| `GET /api/backup/status` / `POST /api/backup/run` / `POST /api/backup/schedule` | 查询 Google Drive 备份与 30T 容量状态、后台触发 SQLite WAL 热快照 + Parquet 增量备份、启停 macOS `launchd` 纯脚本定时同步（0 AI） |

> **安全边界**：Web 服务默认监听 `0.0.0.0:8787` 以便局域网多设备访问（如需仅限本机，请传 `--host 127.0.0.1`）。所有 Web API **绝不返回**任何 Token、App Secret、Member ID 或 Webhook 密钥，也不暴露直接下单接口（实时监控在 Web 端强制锁定 `SIGNAL_ONLY`）。

---

## 5. 前端统一提示系统（Toast & Alert 规范）

为保证全站暗色金融终端视觉一致且不因瞬时提示抖动布局，前端统一封装了两层反馈原语（共享 `success` / `info` / `warning` / `error` 四套语义色板与图标）：

| 组件 | 位置 | 适用场景 | 交互特性 |
| :--- | :--- | :--- | :--- |
| **Toast（轻提示）** | `web/src/components/ui/Toast.tsx` (`toast.*` + `<ToastViewport />`) | 瞬时操作反馈：观察池增删、监控/飞书 WS 启停、数据/目录同步完成、配置保存、参数校验、请求报错、复制链接等 | 挂载于右上角 Portal（不挤压布局）、四语义左侧色条、静默自动消失（`success`/`info` 3.6s，`warning` 5s，`error` 6s）、悬停/聚焦暂停计时、同内容自动去重刷新、最多堆叠 5 条 |
| **Alert（内联提示条）** | `web/src/components/ui/Alert.tsx` (`<Alert />`) | 与当前视图状态绑定的持久上下文提示：外部监控进程占锁只读提示、多年回补说明、横向对比跳过项明细、弹窗内表单错误等 | 复用同一套语义色板与图标，支持 `compact` 紧凑模式与可选 `dismissible` 手动关闭 |

示例：

```ts
import { toast } from "../components/ui/Toast";

toast.success("已添加 AAPL.US 至 US 观察池", { description: "三端同步生效，当前共 12 只标的" });
toast.info("DIA.US 道琼斯ETF-SPDR 已在 US 观察池中");
toast.warning("自定义区间请先选择起始日期");
toast.error("同步失败", { description: err.message });
```

---

## 6. 自动化 E2E 巡检、API 契约模糊测试与量化数据质量哨兵

为避免人工回归遗漏，仓库内置三层自动化质量哨兵：

1. **Playwright 浏览器全站 E2E 巡检（`web/e2e/app-sentinel.spec.ts` & `web/e2e/workflows.spec.ts`）**：
   - 自动遍历全站 11 个工作区路由，强断言 **0 `pageerror`、0 `console.error`、0 HTTP 5xx、0 非预期 4xx**；
   - 校验 SPA `index.html` 禁用强缓存、A 股只读锁定、路由别名规范化、深链接与 `localStorage` 持久化、Keep-Alive 跨 Tab 保活与浏览器前进/后退；
   - 校验 TradingView Lightweight Charts 与 ECharts `<canvas>` 实际像素渲染（捕获空白图/塌陷图）、图表周期切换 + 滚轮缩放 + 刷新稳定、时间轴 `as_of` 回溯、收藏持久化、指标芯片叠加，以及单标的回测 / 组合回测 / 策略横评 / 网格寻优四大实验室闭环。
   - 默认通过 `scripts/e2e_fixture_server.py` 启动零联网隔离夹具服务（不触碰 `~/.cairn`，零 Longbridge 配额消耗）；也可通过 `CAIRN_E2E_BASE_URL` 直连本机实盘/常驻服务巡检：

```bash
# 离线隔离模式（自动起夹具后端 + 跑全套 E2E，适合提交前与 CI）
pnpm --dir web build
pnpm --dir web test:e2e

# 实机巡检模式（直接巡检本机正在运行的 cairn web / daemon）
pnpm --dir web test:e2e:live
# 或自定义地址
CAIRN_E2E_BASE_URL=http://127.0.0.1:8787 pnpm --dir web test:e2e

# Midscene.js 全站自主探索式 AI QA（模拟真人点击 11 个页面并输出 web/midscene_run/explore/report.md）
pnpm --dir web test:e2e:explore:live
# 或仅探索指定页面（逗号分隔）
CAIRN_EXPLORE_PAGES=/markets,/portfolio pnpm --dir web test:e2e:explore:live
```

2. **Schemathesis + Hypothesis FastAPI 契约与深层模糊测试（`tests/test_api_contract_fuzz.py`）**：
   - 自动读取 FastAPI `/openapi.json`，对所有只读查询与纯计算回测接口生成边界、畸形及对抗参数，断言 **0 未捕获 5xx、响应符合 OpenAPI Schema、绝不泄露密钥**；
   - 叠加定向深层逻辑模糊测试，注入真实缓存标的/策略/全球资产 ID，专门轰炸日期边界、周期组合、非法策略参数类型与指标叠加逻辑：

```bash
# 默认快速契约模糊测试（包含在 uv run pytest -v 中）
uv run pytest tests/test_api_contract_fuzz.py -v

# 深度挖坑模式（提高每个接口的随机样本数）
CAIRN_FUZZ_EXAMPLES=80 uv run pytest tests/test_api_contract_fuzz.py -v
```

3. **量化数据质量与单真理源哨兵（`src/cairn/data/quality_audit.py` / `cairn ops audit` / `GET /api/ops/audit`）**：
   - 零联网全量扫描本地 Parquet K 线、`corp_actions`、`sync_coverage` 与 `macro/` 目录，自动捕获：
     - 前复权日线未解释跳变 / 缺失拆合股悬崖（`unexplained_cliff`）
     - OHLCV 逻辑倒挂、NaN/Inf、非正价格、负成交量/成交额、重复时间戳（`ohlcv_invalid`）
     - 非指数标的成交额/量价单位严重偏离（`suspicious_turnover`）
     - `macro/` 目录下违规平行 K 线表（`ssot_violation`）与 `sync_coverage` 磁盘漂移（`coverage_drift`）
   - 支持 `--probe-feeds` 附加探测全球行情上游通道与降级/WAF 健康状态，以及 `--fail-on-error` 接入 CI/定时任务：

```bash
# 扫描日线数据质量（重点抓复权断层、单真理源与 OHLCV 异常）
cairn ops audit

# 扫描全部周期（day / 1h / 1m）并附加外源行情通道健康探针
cairn ops audit --period all --probe-feeds

# 输出 JSON 并在发现 error 级异常时返回非零退出码
cairn ops audit --json --fail-on-error
```
