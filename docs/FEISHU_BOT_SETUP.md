# 飞书自建应用机器人（OpenAPI + WebSocket）接入指南

`Cairn` 原生集成飞书官方 Python SDK（`lark-oapi`），采用与 `lark-cli` / `botmux` 相同的**双通道自建应用架构**，无需公网 IP、域名或内网穿透：

- **主动发送（Outbound）**：通过 OpenAPI `POST /open-apis/im/v1/messages` 发送个人私聊（`ou_xxx`）或群聊（`oc_xxx`）交互卡片，内置 `uuid` 幂等防重。
- **实时接收（Inbound）**：通过 `lark.ws.Client` WebSocket 长连接接收文本指令与交互卡片按钮回调（独立后台线程 + 隔离事件循环，不与长桥行情 WebSocket 冲突）。

---

## 1. 飞书开放平台配置（一次性）

> **重要隔离提醒**：请为 `Cairn` 创建独立的飞书企业自建应用，**切勿与正在运行的 `botmux` 或其他守护进程共用同一个 `App ID`**，否则飞书会将下行 WebSocket 事件随机分摊到多个连接，导致指令漏收。

1. 打开 [飞书开放平台](https://open.feishu.cn/app) → 创建「企业自建应用」（如命名 `Cairn 叠石量化`）。
2. 在「应用能力」中开启 **机器人**。
3. 在「权限管理」中点击 **「批量导入/导出权限」**，直接粘贴以下 JSON 一键勾选全部必需权限：
   ```json
   {
     "scopes": {
       "tenant": [
         "im:message:send_as_bot",
         "im:message.p2p_msg:readonly",
         "im:message.group_at_msg:readonly",
         "application:app_slash_command:read",
         "application:app_slash_command:write"
       ],
       "user": []
     }
   }
   ```
   - `im:message:send_as_bot`（必须：以机器人身份发送消息与信号卡片）
   - `im:message.p2p_msg:readonly`（必须：接收你与机器人的单聊指令）
   - `im:message.group_at_msg:readonly`（可选：在群聊中 `@机器人` 触发指令）
   - `application:app_slash_command:read` / `application:app_slash_command:write`（推荐：通过官方 OpenAPI `/open-apis/application/v7/app_slash_commands` 自动同步斜杠命令，在飞书聊天输入框敲 `/` 即可弹出与 CLI 对齐的原生命令补全面板）
4. 在「事件与回调」中：
   - **事件配置**：订阅方式选择 **「使用长连接接收事件（WebSocket）」**，添加事件 `im.message.receive_v1`；
   - **回调配置**：订阅方式同样选择 **「使用长连接接收回调」**，添加回调 `card.action.trigger`（用于信号卡片上的「已知悉 / 静默 1 小时」按钮）。
5. 在「版本管理与发布」中创建版本并发布上线（个人自建应用通常自动审批或管理员秒批）。

---

## 2. 本地 `~/.cairn/.env` 配置与首次获取 `open_id`

1. 先运行 `cairn init` 初始化主目录，再在 `~/.cairn/.env` 中填入应用凭证：
   ```env
   CAIRN_FEISHU_APP_ID=cli_xxxxxxxxxxxx
   CAIRN_FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxx
   CAIRN_FEISHU_DOMAIN=feishu
   CAIRN_FEISHU_WS_ENABLED=true
   ```
2. 启动飞书长连接机器人（前台联调，或直接用 `daemon` 放后台常驻）：
   ```bash
   uv run cairn bot                         # 前台运行（Ctrl+C 停止）
   uv run cairn daemon start --target bot   # 或仅后台常驻飞书机器人
   uv run cairn daemon start                # 或后台常驻 monitor（行情监控 + 飞书机器人一体化）
   ```
3. 在飞书里搜索你的应用机器人，私聊发送 `/ping`，机器人会立即回复：
   - 你的 `open_id`（`ou_xxx`）
   - 当前会话 `chat_id`（`oc_xxx`）
4. 将你的 `open_id`（私聊收信号）或群 `chat_id`（群里收信号，需先把机器人拉进群）填入 `.env`（支持逗号分隔多个默认目标）：
   ```env
   CAIRN_FEISHU_RECEIVE_ID=ou_xxxxxxxxxxxxxxxx
   CAIRN_FEISHU_ALLOWED_OPEN_IDS=ou_xxxxxxxxxxxxxxxx
   ```
   *(强烈建议同时填写 `CAIRN_FEISHU_ALLOWED_OPEN_IDS`，防止群内他人误触发 `/pause` 等控制命令。)*
5. 运行联调测试，验证飞书交互卡片 + 终端 + macOS 通知：
   ```bash
   uv run cairn notify-test --symbol 600519.SH
   uv run cairn notify-test --symbol 600519.SH --feishu-target oc_xxxxxxxxxxxxxxxx  # 仅测单个目标群
   ```

---

## 2.5 多群 / 定向策略推送路由

除 `.env` 中的默认接收目标（默认接收全部已启用策略与系统运维告警）外，Cairn 支持在 SQLite `feishu_targets` 表中为多个飞书群或私聊分别配置不同的策略订阅规则：

- **群间隔离、互不干扰**：例如默认私聊接收全部监控策略与运维告警；群 A 仅订阅宏观全天候与黄金策略；群 B 仅订阅港美短线策略；内部运维告警默认仅发私聊、不打扰业务群。
- **独立幂等去重**：向多目标扇出同一条信号时，系统自动为每个 `(signal_id, receive_id)` 生成独立幂等 `uuid`，既防单目标重试重复、又避免飞书跨群误去重。
- **Web 端可视化管理**：在「系统连接 → 飞书多群 / 定向策略推送路由」可一键拉取机器人已加入的群聊（`im.v1.chat.list`）、为每个群勾选订阅策略并独立触发单群测试；也可在「实时监控」编辑单条策略时直接勾选关联群组，保存即热生效。
- **CLI 命令管理**：
  ```bash
  cairn bot chats                                                                # 拉取机器人已加入的群聊与 chat_id
  cairn bot targets                                                              # 查看全部飞书推送目标与策略订阅
  cairn bot set-target oc_xxxxxxxxxxxxxxxx --name "宏观策略群" \
    --strategies macro_all_weather_custom,gold_macro_gld_d1                      # 为指定群绑定策略列表
  cairn bot rm-target oc_xxxxxxxxxxxxxxxx                                        # 移除自定义飞书目标
  ```

---

## 3. 聊天框 `/` 斜杠命令自动补全同步

Cairn 接入飞书官方 **App Slash Commands OpenAPI**（`/open-apis/application/v7/app_slash_commands`），将全部与 `cairn` CLI 对齐的命令统一注册到飞书机器人：

- **启动自动同步（默认开启）**：运行 `cairn bot`、`cairn monitor` 或 `cairn daemon start` 时，只要 `.env` 中 `CAIRN_FEISHU_AUTO_SYNC_COMMANDS=true`（默认），系统会自动以幂等方式补齐缺失命令、原地更新描述差异（未变动命令零写请求）。
- **手动管理与预览**：
  ```bash
  cairn bot list-commands              # 对比飞书远端与本地 CLI 清单的同步状态
  cairn bot sync-commands --dry-run    # 仅预览新增/更新/删除计划
  cairn bot sync-commands              # 一键幂等注册/更新全部斜杠命令
  cairn bot sync-commands --prune      # 同步并清理远端不在清单中的多余命令
  ```
- **客户端缓存说明**：飞书桌面端（7.70+）与移动端（7.71+）对 `/` 命令面板有约 **3~5 分钟本地缓存**，同步完成后等待缓存刷新或重启飞书客户端，即可在聊天框输入 `/` 看到全部命令补全与中英文说明。

---

## 4. 支持的飞书双向指令与 Card 2.0 卡片交互

全部指令回复与交易信号均采用 **飞书 Card 2.0 交互卡片**（KPI 指标栏、双列明细、原生多列表格 `table` 与交互按钮），并与 `cairn` CLI 保持一致：

### 文本 / 斜杠指令（聊天框输入 `/` 补全；私聊直接发，群聊 `@机器人` 后发）

| 指令 | 对应 CLI | 回复样式与功能 |
| :--- | :--- | :--- |
| `/ping` | `cairn bot` | 状态卡片：连通性检测，回显你的 `open_id` 与当前 `chat_id` |
| `/help` 或 `帮助` | `cairn --help` | 表格卡片：自动由斜杠命令清单生成，展示全部指令与示例 |
| `/status` 或 `状态` | `cairn daemon status` | KPI 仪表盘卡片：运行模式、配额、缓存体积、订阅数与 AI 模型，附带 **暂停/恢复推送**、**刷新状态** 与 **AI 配置** 按钮 |
| `/doctor` 或 `体检` | `cairn doctor` | 全链路体检卡片：Member ID、行情档位、账户资产、权限包与港/美/A 三地实时探针（零历史配额） |
| `/quote <标的>` 或 `行情 <标的>` | — | 涨跌配色 KPI 卡片：最新价、涨跌幅、OHLC、万/亿单位成交量额，附带 **刷新行情** 原地刷新按钮 |
| `/cache` 或 `缓存` | `cairn cache` | KPI + 原生表格卡片：展示本地 Parquet 分钟线缓存标的、K 线数与覆盖区间 |
| `/quota [seed 标的]` 或 `配额` | `cairn quota` | KPI + 原生表格卡片：本月免费独立标的配额余量与明细；支持 `/quota seed 700.HK,AAPL.US` 补登外部标的 |
| `/sync [标的] [周期] [天数]` 或 `同步` | `cairn sync` | 增量同步卡片：走 HTTP 拉取（绝不抢占单 WS 监控），默认同步观察池 `1m 15d`，如 `/sync 700.HK,AAPL.US 5m 30` |
| `/backtest <标的> [策略] [周期] [天数]` 或 `回测` | `cairn backtest` | 回测报告卡片：纯本地 Parquet 缓存零未来函数回测（前复权），如 `/backtest 700.HK ema_cross 1m 15`；`/backtest list` 查看策略 |
| `/watchlist [list\|HK\|US\|CN\|add\|rm]`（兼容 `/watch`） | `cairn watchlist` | 三地观察池卡片：按市场查看或增删观察池标的（原子写入 `universe.yaml`，与 CLI / Web 三端实时共享） |
| `/catalog <关键词>` / `/catalog sync` | `cairn catalog` | 本地零配额检索 26,000+ 三地证券代码与中英文名，或在线同步全市场目录 |
| `/ai [模型] [low\|medium\|high\|off]` | `cairn ai` | AI 模型配置卡片：查看或点击按钮一键切换模型与推理思考档位并热生效 |
| `/notify-test [标的]` | `cairn notify-test` | 发送测试信号，联调终端 + macOS + 飞书交互卡片并返回通道回执 |
| `/pause` / `/resume` | — | 远程暂停或恢复实盘信号推送（本地缓存继续记录），返回最新状态卡片 |

### 卡片交互按钮（`card.action.trigger`）

- **信号卡片**：**已知悉**（`ack`）返回确认 Toast；**静默 `<标的>` 1 小时**（`mute_1h`）立即在内存 `SignalDispatcher` 中对该标的静默 3,600 秒。
- **状态卡片**：**暂停/恢复信号推送**（`toggle_pause`）、**刷新状态**（`refresh_status`）与 **AI 模型配置**（`open_ai_config`）点击后原地刷新卡片。
- **AI 配置卡片**：点击模型或推理思考档位按钮（`set_ai_config`）立即持久化至 `~/.cairn/.env` 并热生效。
- **行情卡片**：**刷新 `<标的>` 行情**（`refresh_quote`）点击后走长桥 HTTP 拉取最新快照并原地刷新卡片。
