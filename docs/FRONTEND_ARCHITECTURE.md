# Cairn（叠石量化）前端架构文档

> 本文档聚焦 `web/` 前端工程的分层设计、路由与状态模型、双图表引擎与扩展规范；功能使用说明与后端 API 清单见 [`docs/WEB_UI.md`](WEB_UI.md)，整站与 Python 后端架构见 [`docs/ARCHITECTURE.md`](ARCHITECTURE.md)。

---

## 1. 设计定位与核心原则

`Cairn Web` 是与 `cairn` CLI、飞书 WebSocket 机器人并列的第三套表现层，设计上严格遵守四条工程铁律：

1. **薄展示层，零计算逻辑分叉**：前端不实现任何技术指标、回测撮合、复权或风控计算；所有指标序列、K 线买卖点、回合流水与校验结果均由 Python 内核统一产出，前端只负责交互编排与高性能可视化渲染。
2. **极简运行时依赖（Occam's Razor）**：`web/package.json` 仅保留 7 个核心运行时依赖（`react`、`react-dom`、`lightweight-charts`、`echarts`、`lucide-react`、`clsx`、`tailwind-merge`），路由、提示系统、下拉框、暗色日历与标的自动补全均为轻量原生封装，避免重型框架与版本耦合。
3. **单向分层与状态收口**：页面不直接跨页面互相引用；跨工作区联动一律通过统一路由器深链接（`navigateDeepLink`）或 `App.tsx` 顶层回调完成。
4. **安全只读护栏**：前端不持有、不回显任何 API Secret / Token / Webhook 密钥，且全站工作区强制运行在 `SIGNAL_ONLY`（A 股硬锁定只读），不暴露任何直接下单入口。

---

## 2. 总体分层架构

```mermaid
flowchart TB
    subgraph HOST["托管与网络边界"]
        VITE["Vite Dev Server (:5173)<br/>HMR + /api Proxy"]
        FASTAPI["FastAPI (src/cairn/web/app.py)<br/>REST API + SSE + web/dist SPA Fallback"]
    end

    subgraph SHELL["应用壳层 (web/src/App.tsx)"]
        BOOT["Bootstrap 聚合器<br/>overview / cache / quota / strategies / auth"]
        NAV["企业侧边栏 + 顶栏<br/>&lt;a href&gt; 路由导航 / 一键分享 / 状态胶囊"]
        KA["Keep-Alive 工作区宿主<br/>懒挂载 + hidden 保活 + active 节流"]
        GLOBAL_UI["全局浮层<br/>AuthConnectModal + ToastViewport Portal"]
    end

    subgraph INFRA["基础设施层 (web/src/lib/ &amp; types/)"]
        ROUTER["lib/router.ts<br/>History API + useSyncExternalStore<br/>ROUTES 路由表 + useTabQuerySync"]
        API["lib/api.ts<br/>统一 requestJson + ApiError<br/>AUTH_REQUIRED 全局拦截器"]
        GLOSS["lib/glossary.ts<br/>策略 / 指标 / KPI / 宏观白话词典"]
        TYPES["types/api.ts<br/>前后端强类型契约"]
    end

    subgraph PAGES["十二大业务工作区 (web/src/pages/)"]
        P_MKT["行情与投研<br/>GlobalMarkets / MarketResearch / NewsAi"]
        P_LAB["量化实验室<br/>Backtest / PortfolioBacktest / StrategyCompare / GridOptimizer"]
        P_LIVE["实盘与信号<br/>LiveMonitor (SSE 实时流) / PaperTrading (只读模拟账本)"]
        P_SYS["数据与系统<br/>CacheQuota / OpsCenter / SystemConnect"]
    end

    subgraph CHARTS["双图表引擎层 (web/src/components/charts/)"]
        LWC["TradingView Lightweight Charts v5<br/>KlineChart (主图K线 + 多副图自动分屏 + 买卖点Marker)"]
        EC["Apache ECharts 5<br/>EChartBox 底座 + EquityDrawdown / PnlDist / GridHeatmap / MacroHistory / Csi300EtfRatio"]
    end

    subgraph UI["原子 UI 原语层 (web/src/components/ui/)"]
        UI_PRIMS["SymbolInput / SymbolMultiInput / Select / DatePicker<br/>HelpPopover / KpiCard / Toast / Alert"]
    end

    VITE -.开发代理.-> FASTAPI
    FASTAPI <-->|JSON REST / SSE| API
    FASTAPI <-->|index.html SPA 回落| ROUTER

    SHELL --> ROUTER
    SHELL --> API
    SHELL --> PAGES
    SHELL --> GLOBAL_UI
    API -.AUTH_REQUIRED 事件.-> GLOBAL_UI

    PAGES --> ROUTER
    PAGES --> API
    PAGES --> GLOSS
    PAGES --> CHARTS
    PAGES --> UI
    CHARTS --> UI
    CHARTS --> GLOSS

    INFRA -.类型约束.-> TYPES
    PAGES -.类型约束.-> TYPES
```

### 模块单向依赖约束

```text
types/api.ts
   ▲
lib/{router, api, glossary}.ts     components/ui/*
   ▲                                   ▲
   └──────────────┬────────────────────┘
                  │
       components/charts/*   components/AuthConnectModal.tsx
                  ▲
             pages/*.tsx
                  ▲
              App.tsx  ──▶  main.tsx
```

- `components/ui/*` 除 `SymbolInput`（需调用 `/api/symbols/search`）与 `Toast`（依赖 `Alert` 语义色板）外，保持纯展示无业务耦合。
- `pages/*.tsx` 之间**零直接互相 import**，跨页跳转统一走 `router.ts` 深链接。

---

## 3. 目录结构与职责清单

```text
web/
├── index.html                        # 暗色主题 HTML 根模板
├── package.json                      # React 19 + Vite 6 + TypeScript 5.8 + Tailwind CSS v4
├── vite.config.ts                    # 开发代理 (/api -> 127.0.0.1:8787) 与 dist 构建配置
└── src/
    ├── main.tsx                      # React 19 StrictMode 挂载入口
    ├── index.css                     # Tailwind v4 样式入口与金融等宽数字类 (.font-mono-num)
    ├── App.tsx                       # 顶层布局壳、Bootstrap 拉取、Keep-Alive 调度、全局鉴权与分享
    ├── types/
    │   └── api.ts                    # 全站 REST/SSE 响应与领域联合类型 (TabId / Period / Backtest* 等)
    ├── lib/
    │   ├── router.ts                 # 零依赖 History API 路由器、ROUTES 单一路由表与 useTabQuerySync
    │   ├── backtestPrefs.ts          # 量化实验室共用参数持久化 Store (localStorage + URL 参数覆写)
    │   ├── api.ts                    # 统一 HTTP 客户端、ApiError、AUTH_REQUIRED 拦截与格式化工具
    │   └── glossary.ts               # 新手友好 ? 知识浮层文案（指标 / 策略 / KPI / 宏观资产）
    ├── pages/                        # 12 个独立业务工作区（均接入 URL 路由与查询参数同步）
    │   ├── GlobalMarketsView.tsx     # /markets   全球 6 大资产板块 + 时间轴回溯 + 宏观/情绪 + 收藏（默认首页）
    │   ├── MarketResearchView.tsx    # /research  大盘与个股纯看盘复盘 + 多指标自由叠加
    │   ├── NewsAiView.tsx            # /intel     长桥资讯/热议 + AI 研判台账 + 沪深300 ETF 占比
    │   ├── BacktestWorkbench.tsx     # /backtest  单标的回测工作台
    │   ├── PortfolioBacktestView.tsx # /portfolio 多标的共享资金池组合回测与周期再平衡
    │   ├── StrategyCompareView.tsx   # /compare   同股比策略 / 同策略比标的横评 + 页内预览
    │   ├── GridOptimizer.tsx         # /grid      1D/2D 参数网格寻优与热力图
    │   ├── LiveMonitorView.tsx       # /monitor   QuoteHub & 飞书 WS 启停、观察池管理、SSE 信号流
    │   ├── PaperTradingView.tsx      # /paper     实时模拟交易只读看板（策略成绩单、影子持仓、成交流水、长桥模拟盘对账）
    │   ├── CacheQuotaView.tsx        # /cache     Parquet 缓存水位线、在线回补、配额账本、GDrive 备份
    │   ├── OpsCenterView.tsx         # /ops       launchd 守护/定时任务、1m 缺口补洞、错误热点
    │   └── SystemConnectView.tsx     # /system    OAuth/Token 授权、Doctor 体检、AI 模型配置与推送联调
    └── components/
        ├── AuthConnectModal.tsx      # 全局 OAuth 2.0 自动注册授权 / Token 凭证热生效弹窗
        ├── charts/
        │   ├── KlineChart.tsx        # Lightweight Charts v5 多副图 K 线引擎
        │   ├── EChartBox.tsx         # ECharts 5 Canvas 容器（ResizeObserver 自适应 + 生命周期托管）
        │   ├── EquityDrawdownChart.tsx   # 净值 vs 基准 + 水下回撤双图联动
        │   ├── PnlDistributionChart.tsx  # 单笔回合盈亏分布 + 日收益柱状图
        │   ├── GridHeatmapChart.tsx      # 1D 柱状 / 2D 参数热力图（点击格点直跳回测）
        │   ├── MacroHistoryChart.tsx     # 全球宏观/市场温度 3 年历史趋势折线面积图
        │   └── Csi300EtfRatioChart.tsx   # 头部沪深300 ETF 市值占比历史走势
        └── ui/
            ├── SymbolInput.tsx       # 单选/多选三地标的搜索自动补全（分页无限滚动 + 在线兜底）
            ├── Select.tsx            # 统一暗色下拉框（键盘导航 + Portal 浮层防裁切）
            ├── DatePicker.tsx        # 暗色自定义单日期与日期区间选择器
            ├── HelpPopover.tsx       # ? 白话知识解释浮层
            ├── KpiCard.tsx           # 指标 KPI 卡片
            ├── Toast.tsx             # 外部单例 Store + 右上角 Portal 轻提示系统
            └── Alert.tsx             # 内联语义提示条（与 Toast 共享四态色板）
```

---

## 4. URL 路由、Keep-Alive 与双向状态同步

### 4.1 为什么自研 `lib/router.ts`？

Cairn Web 是典型的**多工作区 Keep-Alive 金融终端**：用户频繁在“全球行情 ↔ 大盘研究 ↔ 单标的回测 ↔ 策略横评”之间切换，已渲染的上万根 K 线与回测报告不能在切换 tab 时销毁重建。

直接引入重型路由库往往与 Keep-Alive 保活、页内选项免污染后退栈、跨页深链接水合产生额外胶水代码。因此 `web/src/lib/router.ts` 基于浏览器原生 History API + React 19 `useSyncExternalStore` 封装了约 400 行零依赖核心路由层：

- **单一路由表 `ROUTES`**：集中定义每个 `TabId` 的规范路径（如 `/markets`、`/backtest`）、页面标题与兼容别名（如 `/global` → `/markets`、`/news` → `/intel`）；访问 `/` 或未知路径时无刷新规范化至首个 Tab 默认页 `/markets`。
- **双轨历史记录策略**：
  - 侧边栏切换（`navigateToTab`）与跨页深链接跳转（`navigateDeepLink`）调用 **`history.pushState`**，完整支持浏览器前进/后退；侧边栏渲染标准 `<a href>`，原生支持 `Cmd/Ctrl + 点击` 新标签页打开与右键复制链接。
  - 页内核心选项变更（切换标的、周期、策略、分组、时间区间等）通过 `useTabQuerySync` 调用 **`history.replaceState`**，实时更新可分享 URL 且不污染后退历史；**默认值自动省略**以保持链接干净。
- **动态标签标题**：`App.tsx` 订阅路由快照，实时更新 `document.title`（如 `单标的回测 · 700.HK · Cairn 叠石量化`）。
- **单工作区查询记忆 `tabLastSearch`**：每个保活工作区会记住自己最近一次的 query string；从侧边栏切回已挂载的保活页时，地址栏自动恢复该页当前状态。

### 4.2 Keep-Alive 与外部导航的协调时序

Keep-Alive 架构下最大的隐患是**竞态反写**：当页面 A 处于隐藏态（旧状态 `symbol=700.HK`），页面 B 发起深链接跳转到页面 A（新 URL `?symbol=NVDA.US`）时，页面 A 激活的首帧里 React state 仍是旧值，若直接触发 state→URL 同步就会把新 URL 冲掉。

`useTabQuerySync` 通过**导航来源（`source`）+ 外部导航序号（`externalSeq`）**彻底规避了该问题：

```mermaid
sequenceDiagram
    participant User as 用户 / 浏览器
    participant Router as lib/router.ts<br/>(Singleton Store)
    participant App as App.tsx<br/>(Keep-Alive 宿主)
    participant Page as 目标工作区<br/>(如 BacktestWorkbench)

    Note over Page: 已挂载但隐藏 (active=false)<br/>内部 state: symbol=700.HK, lastSeq=0

    User->>Router: 跨页点击“带入单标的回测”或浏览器前进/后退
    Router->>Router: pushState("/backtest?symbol=NVDA.US")<br/>externalSeq: 0 → 1, source: "deeplink" / "popstate"
    Router-->>App: useSyncExternalStore 通知重渲染
    App->>Page: active 变为 true

    Page->>Page: useTabQuerySync 检查:<br/>route.externalSeq (1) !== lastSeq (0)
    Note over Page: 命中外部导航 -> 跳过 state→URL 写入!
    Page->>Page: 更新 lastSeq=1，调用 onExternalParams(params)<br/>setSymbol("NVDA.US") 并触发回测

    Page->>Page: React 提交新 state 重渲染 (symbol=NVDA.US)
    Page->>Router: externalSeq === lastSeq (1) -> syncTabQuery()<br/>对比 URL 一致，安全幂等
```

- **后端协同**：生产环境下由 `src/cairn/web/app.py` 的 `serve_spa` 路由托管 `web/dist/index.html`，所有非 `/api` 与 `/api/*` 且未命中静态文件的路径均返回 `index.html`，确保任意深链接刷新或分享打开都能直达对应工作区。

---

## 5. 数据流、状态分层与实时通讯

```mermaid
flowchart LR
    subgraph STATE["前端三层状态模型"]
        S1["1. 应用级共享引导态 (App.tsx)<br/>overview / cache / quota / strategies<br/>authStatus / symbolNameMap"]
        S2["2. 全局外部 Store (无 Provider 嵌套)<br/>router.ts (useSyncExternalStore)<br/>Toast.tsx (模块级订阅队列)"]
        S3["3. 工作区局部态 + URL 同步<br/>表单选项 / 图表数据 / 分页状态<br/>全球收藏: SQLite + localStorage 乐观缓存"]
    end

    subgraph IO["通信与一致性机制"]
        HTTP["REST JSON (lib/api.ts)<br/>统一 ApiError + AUTH_REQUIRED 拦截"]
        SSE["Server-Sent Events<br/>EventSource('/api/monitor/stream')"]
        SEQ["并发防乱序 (seqRef)<br/>单调递增请求序号丢弃旧响应"]
        POLL["激活态节流 (active guard)<br/>隐藏态停止 30s 行情/运维轮询与 SSE 渲染开销"]
    end

    S1 <--> HTTP
    S3 <--> HTTP
    S3 <--> SSE
    HTTP --> SEQ
    S3 --> POLL
    S2 -.URL 参数双向绑定.-> S3
```

### 关键工程实践

1. **零终端鉴权闭环（`AUTH_REQUIRED` 全局拦截）**：
   - `lib/api.ts` 的 `requestJson` 检查后端错误体中的 `code === "AUTH_REQUIRED"`，触发 `App.tsx` 注册的 `authRequiredListener`，自动拉起 `AuthConnectModal` 完成 OAuth 2.0 授权或 Token 热更新，成功后自动回调 `loadBootstrap()` 刷新全站状态。
2. **并发防乱序（`seqRef` 模式）**：
   - 在高频切换标的、拖动历史时间轴或快速点击卡片展开 K 线时（`GlobalMarketsView`、`MarketResearchView`、`BacktestWorkbench`、`StrategyCompareView`），每次异步请求自增局部 `seqRef.current`，响应返回时校验序号一致才写入 state，彻底杜绝慢请求覆盖快请求。
3. **Keep-Alive 节能守卫（`active` prop）**：
   - 后台保活页面虽然保留 DOM 与图表状态，但所有定时任务均以 `active` 为前置条件（例如 `GlobalMarketsView` 30s 实时行情刷新、`OpsCenterView` 后台任务进度轮询、`LiveMonitorView` SSE 连接管理），切走后零多余网络消耗。
4. **乐观缓存、分片并行加载与骨架屏**：
   - 全球市场红心收藏以 SQLite（`/api/markets/global/favorites`）为权威数据源，同时写入 `localStorage` 作为离线/首屏秒开乐观缓存。
   - 全球市场总览页（`GlobalMarketsView`）将首屏数据拆分为 `quotes`（极速报价）、`timeline`（3 年时间轴与 30 日 sparkline）、`macro`（三地温度 + 情绪 + 中美宏观）3 路独立并行请求，彻底消除慢接口木桶效应；实时视图额外将合成快照缓存至 `localStorage`（`cairn.global.snapshot.v1`）实现 0ms 刷新秒开，冷态则通过 `.cairn-shimmer` 分区骨架屏与卡片内迷你折线占位实现零 CLS 渐进渲染，30s 自动轮询仅请求轻量的 `quotes` 端点。

---

## 6. 双图表引擎架构

针对量化研究“**高频超长 K 线**”与“**多维统计分析**”两类截然不同的渲染诉求，前端采用双引擎正交分工：

| 维度 | TradingView Lightweight Charts v5 | Apache ECharts 5 |
| :--- | :--- | :--- |
| **封装位置** | `components/charts/KlineChart.tsx` | `components/charts/EChartBox.tsx` + 5 个专题图表组件 |
| **渲染引擎** | Canvas 60fps 专用金融时间序列引擎 | Canvas 通用统计可视化引擎 |
| **核心场景** | 万级分钟线 K 线主图、主图叠加线（MA/EMA/BOLL/VWAP/ORB）、买卖点箭头 Marker、点击成交流水精准定位（`focusTime`） | 净值 vs 基准 & 水下回撤双图联动、单笔回合盈亏分布、2D 参数寻优热力图、宏观 3 年历史趋势、沪深300 ETF 市值占比 |
| **核心工程特性** | 1. 横轴按 Bar 索引天然折叠午休与隔夜空隙<br/>2. **动态多副图自动分屏**：按后端 `IndicatorSeriesData.pane` + `group`（`vol` / `macd` / `rsi` / `kdj` / `mfi` / `rvol` / `cmf` / `obv`）按量纲独立分屏，避免不同量级指标挤压变形<br/>3. 悬停十字线浮层自动适配交易所本地时区 | 1. `EChartBox` 统一接管 `echarts.init`、`ResizeObserver` 容器自适应与销毁释放<br/>2. `setOption(..., { notMerge: true })` 保证切换维度无残留系列<br/>3. 支持图表点击事件反哺业务（如热力图点击格点一键深链跳转单标的回测） |

---

## 7. 设计系统与 UI 原语

- **暗色金融终端视觉语言**：基于 Tailwind CSS v4，深蓝黑画布底色（`#060a13` / `#080d18` / `#0d1424`）搭配青蓝主强调色（`cyan`）、涨跌语义色（`emerald` / `rose`）以及统一等宽数字字体工具类 `.font-mono-num`，避免行情跳动引起列宽抖动。
- **高频金融交互原语（`components/ui/`）**：
  - `SymbolInput` / `SymbolMultiInput`：接入 `/api/symbols/search` 三地全目录分段检索，支持中文简称/拼音/英文/代码模糊匹配、无限滚动加载与在线联想兜底。
  - `Select` / `StrategySelect` / `RecentChips`：统一可搜索组合下拉框（支持 `searchable` 模糊筛选、`allowCustomValue` 自定义输入、`recentStorageKey` 自动 MRU 历史胶囊持久化与 IME 中文输入安全），与 `SymbolInput` 共享一致的「收起展示 + 点击搜索 + 历史记录胶囊」交互范式，全面覆盖策略模板、AI 模型、参数扫描轴与错误来源筛选；`DatePicker` 统一替代原生日期输入。
  - `HelpPopover` + `lib/glossary.ts`：覆盖策略、指标、KPI、宏观卡片的 `?` 白话解读卡片，降低新手理解门槛。
  - `Toast` + `Alert`：分层反馈体系（瞬时操作走右上角 Portal Toast，持久上下文提示走内联 Alert，详见 [`docs/WEB_UI.md`](WEB_UI.md#5-前端统一提示系统toast--alert-规范)）。

---

## 8. 开发工作流与扩展指南

### 8.1 开发与构建命令

```bash
# 安装依赖（pnpm）
pnpm --dir web install

# 类型检查（零构建产物快速验证）
pnpm --dir web typecheck

# 前后端联调热更新（需同时启动 cairn web --no-open）
pnpm --dir web dev

# 生产构建（输出至 web/dist/，供 FastAPI 单进程静态托管）
pnpm --dir web build
```

### 8.2 如何规范地新增一个工作区页面

以新增“多标的组合回测（`portfolio`）”为例，仅需 4 步即可完整接入导航、路由、Keep-Alive、深链接分享与文档标题体系：

1. **扩展类型**：在 `web/src/types/api.ts` 的 `TabId` 联合类型中追加 `"portfolio"`。
2. **注册路由**：在 `web/src/lib/router.ts` 的 `ROUTES` 数组中追加一条配置：
   ```ts
   { id: "portfolio", path: "/portfolio", title: "多标的组合回测" },
   ```
3. **实现页面并接入 URL 同步**：新建 `web/src/pages/PortfolioBacktestView.tsx`，接收 `active: boolean`，在初始化时调用 `getInitialTabParams("portfolio")`，并使用 `useTabQuerySync("portfolio", active, queryObj, onExternalParams)` 双向绑定关键参数（只写入非默认值）。
4. **挂载到应用壳层**：在 `web/src/App.tsx` 的 `NAV_GROUPS` 中添加侧边栏入口，并在 `<main>` 中按 Keep-Alive 模式挂载该页面组件。
