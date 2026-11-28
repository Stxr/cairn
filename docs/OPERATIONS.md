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
  - 常驻 Web 工作台 + 唯一行情 WebSocket + 飞书机器人：由 `cairn daemon`（`~/.cairn/data/daemon.json`）管理。
  - 长耗时批处理数据同步与云端备份：统一由 `~/.cairn/scripts/jobs.sh` 托管到 macOS `launchd` + `/usr/bin/caffeinate -i`（`KeepAlive=false`），彻底避免因关闭终端、AI Agent 重启或系统休眠导致任务中途被杀。
- **动态解释器解析**：`jobs.sh` 自动从 `cairn` 可执行文件解析全局 `uv tool` 解释器与当前链接仓库，不硬编码 worktree 路径。
- **防重复启动与断点续传**：所有拉取任务均支持断点续传；任务运行期间再次执行 `start` 会自动跳过并输出当前进度。

---

## 2. 统一纳管的四类数据同步任务

| 任务名（别名） | 方向 | LaunchAgent Label | 统一底层命令 | 日志文件 |
| :--- | :--- | :--- | :--- | :--- |
| `longbridge` (`lb`, `sync380`) | 远端 → 本地 | `com.cairn.sync380` | `cairn sync --source longbridge` | `~/.cairn/logs/sync-380-3y-1m.log` |
| `tushare` (`ts`) | 远端 → 本地 | `com.cairn.tushare-sync` | `cairn sync --source tushare` | `~/.cairn/logs/tushare-sync.log` |
| `catalog` (`cat`) | 远端 → 本地 | `com.cairn.catalog-sync` | `cairn catalog sync` | `~/.cairn/logs/catalog-sync.log` |
| `gdrive` (`gd`) | 本地 → 远端 | `com.cairn.gdrive-backup` | `cairn backup run --source launchd` | `~/.cairn/logs/gdrive-backup.log` |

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
