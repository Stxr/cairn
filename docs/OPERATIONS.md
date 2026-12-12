# Cairn 运维与后台同步任务指南（`scripts/`）

本文档说明 Cairn 的本地运维脚本统一架构、目录收口规范，以及如何使用 `scripts/jobs.sh` 托管所有长耗时数据同步与云端备份任务。

---

## 1. 统一目录架构

所有运维与数据管道脚本均收敛在仓库 `scripts/` 下（纳入 Git 版本管理），本机主目录 `~/.cairn/scripts` 以单个目录软链指向当前激活仓库的 `scripts/`（执行 `cairn upgrade` 切换 worktree 时会自动更新软链）：

```text
仓库 scripts/（Git 权威源码）         本机运行主目录 ~/.cairn/
├── jobs.sh                          ├── .env                  # 密钥配置（永不入 Git，永不上传 GDrive）
├── sync_tushare_archive.py          ├── config/               # universe.yaml / strategies.yaml
├── sync_symbol_catalog.py           ├── data/                 # SQLite WAL / Parquet cache & macro / daemon.json
└── sync_gdrive.sh                   ├── logs/                 # 所有守护进程与同步任务日志
                                     ├── reports/              # 回测 HTML 报告
                                     └── scripts -> <repo>/scripts
```

### 设计原则

- **常驻服务 vs. 批处理管道分离**：
  - 常驻 Web 工作台 + 唯一行情 WebSocket + 飞书机器人：由 `cairn daemon` 管理，支持 `cairn daemon install-launchd` 托管到 macOS `launchd`（`com.cairn.daemon`，`RunAtLoad=true` + `KeepAlive=true` + `/usr/bin/caffeinate -i`），实现开机自启、防空闲休眠与崩溃自动拉起。
  - 常态化每日盘后增量同步与缺口自愈（Longbridge 优先，统一收口于 `DataSyncService`，**与实时监控关注池 `universe.yaml` 彻底解耦**）：默认覆盖 `universe.yaml ∪ 启用策略标的 ∪ 本地已缓存 1m 全量研究语料`，并对仅含日线的 A 股 ETF 自动走 Tushare 零配额刷新，**同时顺带增量刷新对应市场的 `MacroDataStore` 宏观/ETF份额净值/指数市值/行业/美股ETF 归档**（CN 盘后刷新 `index_dailybasic`、`fund_share`、`fund_nav`、`flows`、CN 宏观、`sw_daily`、`daily_basic`、`TRADE_CAL`；US 盘后刷新 FRED/FOMC、美债曲线与 25 只美股 ETF `us_daily_adj`）；也可通过 `cairn ops sync-macro --scopes cn,us` 随时单独补拉。由 `cairn ops schedule --install` 托管到 macOS `launchd`（`com.cairn.daily-sync-apac` 每天 `16:45`、`com.cairn.daily-sync-us` 每天 `06:45`、`com.cairn.daily-gap-check` 每天 `07:30` 巡检近 14 天 1m 盘中少根/断电空洞/整日缺失并精确补洞、`com.cairn.catalog-sync` 每周日 `03:30`）；盘后 D1 宏观信号巡检 `com.cairn.macro-signal` 默认排在工作日 `16:55`（统一覆盖 `macro_all_weather`、`etf_flow_regime`、`us_macro_all_weather`、`gold_macro_all_weather`，并自动刷新 300ETF 资金流与社融等核心因子）。单标的失败自动指数退避**最多重试 15 次**，若任务前半段遭遇长于单次退避窗口的瞬时断网且后续标的已恢复连通，本轮末尾会自动执行一次有界**尾轮补拉（tail recovery pass，含 `static_info` 与补洞任务）**自愈；尾轮仍失败或遇不可重试错误（认证/配额）时自动写入 `~/.cairn/data/cairn_ops.sqlite` 并推送**飞书 Card 2.0 告警 + macOS 系统通知**；源头确无成交的分钟自动记入 `verified_gaps` 避免重复白拉。
  - 一次性长耗时历史全量补录与云端备份：由 `~/.cairn/scripts/jobs.sh` / `cairn backup schedule` 托管到 macOS `launchd` + `/usr/bin/caffeinate -i`（`KeepAlive=false`），彻底避免因关闭终端、AI Agent 重启或系统休眠导致任务中途被杀。
- **动态解释器解析**：`jobs.sh` 自动从 `cairn` 可执行文件解析全局 `uv tool` 解释器与当前链接仓库，不硬编码 worktree 路径。
- **防重复启动与断点续传**：所有拉取任务均支持断点续传；任务运行期间再次执行 `start` 会自动跳过并输出当前进度。

---

## 2. 统一纳管的常态化服务与数据同步任务

| 任务名（别名） | 方向 / 类型 | LaunchAgent Label | 定时 / 保活 | 统一底层命令 | 日志文件 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `daemon` | 常驻核心 | `com.cairn.daemon` | `RunAtLoad + KeepAlive` | `cairn web --auto-monitor` | `~/.cairn/logs/cairn-daemon.log` |
| `daily-apac` | 每日盘后增量 | `com.cairn.daily-sync-apac` | 每天 `16:45` | `cairn ops sync-daily --markets CN,HK --max-retries 15` | `~/.cairn/logs/daily-sync-apac.log` |
| `daily-us` | 每日盘后增量 | `com.cairn.daily-sync-us` | 每天 `06:45` | `cairn ops sync-daily --markets US --max-retries 15` | `~/.cairn/logs/daily-sync-us.log` |
| `daily-gap-check` | 每日缺口补全 | `com.cairn.daily-gap-check` | 每天 `07:30` | `cairn ops repair-gaps --lookback-days 14 --max-retries 15` | `~/.cairn/logs/daily-gap-check.log` |
| `catalog` (`cat`) | 每周目录刷新 | `com.cairn.catalog-sync` | 每周日 `03:30` | `cairn ops sync-catalog --max-retries 15` | `~/.cairn/logs/catalog-sync.log` |
| `gdrive` (`gd`) | 本地 → 云端备份 | `com.cairn.gdrive-backup` | 每 6 小时 | `cairn backup run --source launchd` | `~/.cairn/logs/gdrive-backup.log` |
| `longbridge` (`lb`, `sync380`) | 一次性历史补录 | `com.cairn.sync380` | 手动按需 | `cairn sync --source longbridge` | `~/.cairn/logs/sync-380-3y-1m.log` |
| `tushare` (`ts`) | 一次性历史归档 | `com.cairn.tushare-sync` | 手动按需 | `cairn sync --source tushare` | `~/.cairn/logs/tushare-sync.log` |

### 故障日志与运维诊断（`~/.cairn/data/cairn_ops.sqlite`）

所有定时同步失败（重试 15 次耗尽或认证/配额错误）、目录同步告警、备份失败、Web 5xx 以及上游行情拉取异常均记录到独立 SQLite WAL 库 `~/.cairn/data/cairn_ops.sqlite`（`api_error_logs` + `job_runs` 两张表，默认滚动保留 30 天，与核心 `cairn_state.sqlite` 彻底隔离）：

```bash
# 查看最近 24 小时运维健康报告（错误热点、定时任务执行状态、Daemon 与备份健康度）
cairn ops report --hours 24
cairn ops report --hours 24 --json      # 供 Orca 每日自动巡检解析

# 巡检与精确补齐本地 1m 分钟线缺口（盘中少根 / 断电空洞 / 整日缺失）
cairn ops check-gaps --lookback-days 14
cairn ops repair-gaps --lookback-days 14 --max-retries 15

# 查看近期失败明细
cairn ops errors --limit 30

# 开启/查看/卸载常驻 daemon 与每日盘后增量定时任务
cairn daemon install-launchd
cairn ops schedule --install
cairn ops schedule
cairn ops alert-test                    # 测试飞书 Card 2.0 + macOS 告警通道
```

---

## 3. 常用命令速查

```bash
# 1. 一览全部 4 类任务状态、运行时长、检查点与最新进度
~/.cairn/scripts/jobs.sh status

# 2. 启动或断点续跑（均走 launchd + caffeinate，关终端不中断）
~/.cairn/scripts/jobs.sh start longbridge
~/.cairn/scripts/jobs.sh start tushare
~/.cairn/scripts/jobs.sh start gdrive
~/.cairn/scripts/jobs.sh start catalog

# 3. 给云端备份或目录同步配置定时计划（同时立即执行一次）
~/.cairn/scripts/jobs.sh start gdrive --daily 23:30
~/.cairn/scripts/jobs.sh start catalog --every 86400

# 4. 透传底层脚本自定义参数（放在 -- 之后）
~/.cairn/scripts/jobs.sh start tushare -- --phases 1,2,3,4,5 --interval 1.7 --backoff 65
~/.cairn/scripts/jobs.sh start longbridge -- --period 1m --start 2023-11-01 --session intraday
~/.cairn/scripts/jobs.sh start gdrive -- --dry-run

# 5. 查看 / 实时追踪日志
~/.cairn/scripts/jobs.sh logs tushare -f
~/.cairn/scripts/jobs.sh logs longbridge -f
~/.cairn/scripts/jobs.sh logs gdrive -f

# 6. 停止或重启
~/.cairn/scripts/jobs.sh stop tushare
~/.cairn/scripts/jobs.sh restart gdrive
```

> Google Drive 备份脚本（`scripts/sync_gdrive.sh`）内置 SQLite 在线 `.backup` + `PRAGMA quick_check` 热备、单实例原子锁，并硬排除 `.env*` / `*secret*` / `*token*` / `*.key`，在 `cairn daemon` / `cairn sync` / `sync_tushare_archive.py` 并发运行时可安全执行。
