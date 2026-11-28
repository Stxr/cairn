# Cairn Web 量化可视化工作台使用指南

`Cairn Web` 是与 `cairn` CLI、飞书 WebSocket 机器人并列的第三套交互表现层，采用 **FastAPI + React (Vite/TypeScript) + Tailwind CSS + TradingView Lightweight Charts v5 + Apache ECharts**，面向港股（HK）、美股（US）、A 股（CN）提供专业暗色金融终端体验。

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

# 2. 前台启动 Cairn Web 工作台（默认监听 127.0.0.1:8787 并自动打开浏览器）
cairn web

# 或作为后台守护进程常驻（Web 工作台 + 实时监控 + 飞书 WS 三合一，并在 status 中展示本地链接）
cairn daemon start
cairn daemon status
```

常用参数：

```bash
cairn web --port 8787 --no-open
cairn web --host 127.0.0.1 --port 9000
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

## 3. 六大核心工作区（与 CLI 能力全面共通）

> **零终端闭环体验**：任意需要联网拉取或启动监控的操作若检测到尚未认证，后端返回结构化 `AUTH_REQUIRED`，前端会自动弹出 **Longbridge 一键连接弹窗**（自动完成 OAuth 客户端注册、写 `.env` 热生效并打开浏览器授权，或直接填写 Token 凭证），全程无需回终端敲命令或重启服务。

1. **回测工作台（Backtest Workbench）**
   - **缓存优先 + 缺失自动拉取**：本地有缓存时直接走 DuckDB 零 API 消耗；本地无缓存且开启「缓存缺失时自动拉取」（默认开启）时，后端自动通过 Longbridge HTTP 通道（`HistorySyncer`，严格受配额账本与 55/30s 限流保护，不抢占实盘 WS）拉取落盘并无缝完成回测。
   - **分组策略库**：涵盖主流**量价结合策略**（`VWAP 量价通道回归`、`VPA 量价动能突破`、`MFI 资金流量共振`）、**AI 融合策略**（`AI 量价资讯融合`，基于可插拔 `LLMProvider` 抽象，默认接入 Google Gemini，严格过滤 `published_at <= bar.timestamp` 防未来函数）以及**经典技术策略**（`EMA 双均线`、`ORB 开盘区间突破`、`RSI + 布林带`）。
   - 支持动态前复权 / 原始不复权切换、日期窗口裁剪与滑点/初始资金配置；底部内置「完整回合」「成交流水」「长桥资讯」「策略横评 · 选最优策略」「标的横评 · 选最优股票」五视图联动，支持单只股票横向对比全部或自选策略（一次读盘零重复 IO）以及单一策略对比任意自选股票池，并按夏普/总收益/超额 α/卡玛/胜率/最小回撤即时重排与一键载入最优组合出图。
   - **联动体验**：K 线主图自动叠加 Python 策略实际计算出的指标线与买卖点箭头；点击底部「完整回合」或「成交流水」的任意一行，K 线图会**平滑定位到该笔成交对应的 K 线**。
2. **参数网格寻优（Grid Optimizer）**
   - 支持一维（柱状图）或二维（ECharts 热力图）参数扫描，内置安全上限（单次最多 200 组）并自动跳过非法组合（如 `fast_period >= slow_period`、`oversold >= overbought`）与不支持网格扫描的 AI 策略。
   - 支持按夏普比率、总收益率、索提诺、卡玛、盈亏比、胜率或最小最大回撤排序。
   - **点击热力图任意格子或排行榜行**，可一键载入该参数组合并跳转回测工作台展开完整 K 线复盘。
3. **资讯与 AI 投研中心（News & AI Intel）**
   - 通过 Longbridge `AsyncContentContext` 与 `AsyncQuoteContext` 实时展示港/美/A 三地**市场温度计（温度/估值/情绪）**、个股**长桥实时资讯**与**社区热议**（带 180s TTL 缓存）。
   - 内置**可插拔 AI 深度研判与自动回测闭环**（通过 `LLMProvider` 抽象与具体厂商解耦，当前默认 Google Gemini，`CAIRN_AI_PROVIDER=gemini`）：一键综合 K 线量价特征（VWAP/RVOL/CMF/MFI/OBV）+ **全部内置确定性策略自动回测验证结果** + 长桥资讯输出结构化方向评级、量价诊断、资讯催化、支撑/阻力位、风险提示与实测背书的策略推荐，并支持**一键套用任意策略跳转回测**。
   - 内置**AI 研判准度追踪台账**：每次研判快照自动落盘至 SQLite `ai_analyses` 表，结合后续本地缓存 K 线自动核算实际涨跌、方向命中率、高置信度（≥70%）命中率、平均方向收益及按模型统计（零额外 API 消耗）。
   - 内置**A 股宏观看板 · 头部沪深300 ETF 市值占比**：读取本地 Parquet 宏观归档库（`~/.cairn/data/macro/`），展示华泰柏瑞(`510300`)/易方达(`510310`)/华夏(`510330`)/嘉实(`159919`)四大龙头 300ETF 合并日频市值占沪深300当日流通市值比例、沪深300点位叠加、历史分位与四只 ETF 规模堆叠图。
4. **缓存与配额（Cache & Quota）**
   - 内置「在线增量同步」工具条，支持按中文简称 / 英文 / 代码多标的自动补全（如 `工业富联`、`中际旭创`、`AMD`），支持 7 天 / 15 天 / 30 天 / 90 天 / 1 年 / 3 年 / 8 年及自定义日期区间回补（长周期每 20,000 根自动分段落盘支持断点续传，3 年升档 8 年自动探测头部历史）。
   - 内置「三地名称目录」一键同步（等价于 `cairn catalog sync` 或 `uv run python scripts/sync_symbol_catalog.py`），将港/美/A 全市场股票与 ETF 目录缓存到本地 SQLite `symbol_catalog`（零 Longbridge 配额消耗），并在未命中时自动走免费在线联想兜底并写回缓存。
   - 展示 `sync_coverage` 本地确定性缓存水位线、Parquet Zstd 磁盘占用、以及本月免费独立标的配额账本（`used / 380`，官方上限 400）。
   - 内置交互式历史 K 线浏览器，支持实时切换前复权/不复权查看分红除权前后价格曲线。
5. **实时监控看板（Live Monitor）**
   - 支持**网页一键启动 / 停止 `QuoteHub` 实时监控**（安全锁定 `SIGNAL_ONLY`）与**飞书 WS 机器人**，内置 `data/.monitor.lock` 跨进程单 WebSocket 防冲突锁（如终端已跑 `cairn monitor`，自动切换为只读实时观测）。
   - 内置**三地观察池管理条**（基于统一 `WatchlistService`），支持按名称/代码**多选自动补全批量添加**（含逗号粘贴多代码）与**统一批量管理模式**（单列全选 / 筛选后全选当前可见 / 一键选无缓存 / 跨市场勾选 + 二次确认批量移除，同时保留单行快捷移除），原子写入 `universe.yaml` 并强制 A 股只读，与 CLI `cairn watchlist`（同步支持多标的批量增删与 `--market ... --all` 清空）及飞书 `/watch` 三端共享。
   - 通过 SSE（`/api/monitor/stream`，默认 3 秒间隔）持续推送最新快照、三地观察池最新价与**实时确认 K 线 / 系统事件流**。
   - 支持一键发送测试通知，实时查看 `signals_log` 信号审计流与 `orders_log` 风控流水，点击任意历史信号可一键跳转 K 线复盘。
6. **连接与体检（System & Doctor）**
   - 管理 Longbridge 连接状态（OAuth 2.0 一键注册授权 / Token 凭证切换 / `cn|hk|global` 节点热切换）。
   - 一键运行全链路 **Doctor 系统体检**（Member ID、Quote Level、账户资产、已激活 OpenAPI 行情权限包、港/美/A 三地实时探针）。
   - 内置推送通道联调（`notify-test`）与外部已查标的月度配额补登（`quota seed`）。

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
| `GET /api/symbols/search` | 三地标的自动补全检索（优先缓存/观察池 → 本地 SQLite `symbol_catalog` → 免费在线联想兜底并回写缓存） |
| `GET /api/catalog/status` / `POST /api/catalog/sync` | 查询或同步港/美/A 全市场证券名称目录到本地 SQLite（零 Longbridge 配额消耗） |
| `POST /api/sync` | 缓存优先增量同步指定标的或观察池行情（HTTP 通道） |
| `GET /api/quota` / `POST /api/quota/seed` | 查询或手动补登当月独立标的配额账本 |
| `GET /api/bars` | 按标的/周期/时段/复权口径查询本地历史 K 线 |
| `GET /api/strategies` | 已注册策略模板（含分类/参数 Schema/网格支持标记）、AI Provider 状态与 `strategies.yaml` 实例 |
| `GET /api/news` | 拉取长桥个股资讯、社区热议与港/美/A 三地市场温度（180s TTL 缓存） |
| `GET /api/ai/status` | 查询当前可插拔 AI Provider 就绪状态、默认模型（默认 `gemini-4-neon`）与推理档位（默认 `medium`）（绝不回传 API Key） |
| `POST /api/ai/config` | 持久化修改默认 AI Provider / 模型 / 推理思考档位至 `~/.cairn/.env` 并热生效（与 CLI `cairn ai config`、飞书 `/ai` 卡片同步） |
| `POST /api/ai/analyze` | 综合 K 线量价特征 + 自动内置策略回测验证 + 长桥资讯与市场温度生成结构化 AI 研判报告并持久化落盘 |
| `GET /api/ai/history` | 查询历史 AI 研判记录并结合本地缓存后续 K 线核算方向命中率、高置信度命中率与按模型准度统计 |
| `GET /api/macro/csi300-etf-ratio` | 从本地 Parquet 宏观库计算头部 4 只沪深300 ETF 合并市值占沪深300当日流通市值比例日频序列与历史分位 |
| `POST /api/backtest/run` | 单标的完整回测（支持 `auto_sync=true` 缺失自动拉取） |
| `POST /api/backtest/compare-strategies` | 单标的多策略横向对比择优（支持全选或自选策略列表、多指标排序，单次读盘零重复 IO） |
| `POST /api/backtest/batch` | 同策略多自选标的横向回测对比择优（支持 `auto_sync=true` 与多指标排序） |
| `POST /api/backtest/grid` | 1D/2D 参数网格寻优与热力图数据（支持 `auto_sync=true`） |
| `GET /api/watchlist` / `POST /api/watchlist` / `POST /api/watchlist/batch` / `POST /api/watchlist/batch-remove` / `DELETE /api/watchlist/{symbol}` | 查询、单个或批量添加/移除三地观察池（原子写入 `universe.yaml`，共享 `WatchlistService`） |
| `GET /api/monitor/snapshot` / `GET /api/monitor/stream` | 实时监控看板快照与 SSE 推送流（含运行态与实时日志流） |
| `POST /api/monitor/start` / `POST /api/monitor/stop` | 启停 `QuoteHub` 单长连接监控（Web 强制锁定 `SIGNAL_ONLY`） |
| `POST /api/monitor/bot/start` / `POST /api/monitor/bot/stop` | 独立启停飞书 WebSocket 长连接机器人 |
| `POST /api/monitor/notify-test` | 发送测试信号验证全推送通道并返回回执 |
| `GET /api/backup/status` / `POST /api/backup/run` / `POST /api/backup/schedule` | 查询 Google Drive 备份与 30T 容量状态、后台触发 SQLite WAL 热快照 + Parquet 增量备份、启停 macOS `launchd` 纯脚本定时同步（0 AI） |

> **安全边界**：所有 Web API 默认仅监听 `127.0.0.1`，且**绝不返回**任何 Token、App Secret、Member ID 或 Webhook 密钥，也不暴露直接下单接口。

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
