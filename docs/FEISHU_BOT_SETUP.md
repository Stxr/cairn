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
         "im:message.group_at_msg:readonly"
       ],
       "user": []
     }
   }
   ```
   - `im:message:send_as_bot`（必须：以机器人身份发送消息与信号卡片）
   - `im:message.p2p_msg:readonly`（必须：接收你与机器人的单聊指令）
   - `im:message.group_at_msg:readonly`（可选：在群聊中 `@机器人` 触发指令）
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
4. 将你的 `open_id`（私聊收信号）或群 `chat_id`（群里收信号，需先把机器人拉进群）填入 `.env`：
   ```env
   CAIRN_FEISHU_RECEIVE_ID=ou_xxxxxxxxxxxxxxxx
   CAIRN_FEISHU_ALLOWED_OPEN_IDS=ou_xxxxxxxxxxxxxxxx
   ```
   *(强烈建议同时填写 `CAIRN_FEISHU_ALLOWED_OPEN_IDS`，防止群内他人误触发 `/pause` 等控制命令。)*
5. 运行联调测试，验证飞书交互卡片 + 终端 + macOS 通知：
   ```bash
   uv run cairn notify-test --symbol 600519.SH
   ```

---

## 3. 支持的飞书双向指令与 Card 2.0 卡片交互

全部指令回复与交易信号均采用 **飞书 Card 2.0 交互卡片**（KPI 指标栏、双列明细、原生多列表格 `table` 与交互按钮）：

### 文本指令（私聊直接发，群聊 `@机器人` 后发）

| 指令 | 回复样式与功能 |
| :--- | :--- |
| `/ping` | 状态卡片：连通性检测，回显你的 `open_id` 与当前 `chat_id` |
| `/help` 或 `帮助` | 表格卡片：展示全部可用指令、说明与示例 |
| `/status` 或 `状态` | KPI 仪表盘卡片：运行模式、配额、缓存体积、实时订阅数，附带 **暂停/恢复推送** 与 **刷新状态** 原地刷新按钮 |
| `/quota` 或 `配额` | KPI + 原生表格卡片：展示本月免费独立标的配额余量与调用明细 |
| `/cache` 或 `缓存` | KPI + 原生表格卡片：展示本地 Parquet 分钟线缓存标的、K 线数与覆盖区间 |
| `/quote <标的>` 或 `行情 <标的>` | 涨跌配色 KPI 卡片：展示最新价、涨跌幅、OHLC、万/亿单位成交量额，附带 **刷新行情** 原地刷新按钮 |
| `/pause` / `/resume` | 远程暂停或恢复实盘信号推送（本地缓存继续记录），返回最新状态卡片 |

### 卡片交互按钮（`card.action.trigger`）

- **信号卡片**：**已知悉**（`ack`）返回确认 Toast；**静默 `<标的>` 1 小时**（`mute_1h`）立即在内存 `SignalDispatcher` 中对该标的静默 3,600 秒。
- **状态卡片**：**暂停/恢复信号推送**（`toggle_pause`）与 **刷新状态**（`refresh_status`）点击后原地刷新卡片。
- **行情卡片**：**刷新 `<标的>` 行情**（`refresh_quote`）点击后走长桥 HTTP 拉取最新快照并原地刷新卡片。
