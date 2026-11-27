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

## 2. 本地 `.env` 配置与首次获取 `open_id`

1. 在 `.env` 中先填入应用凭证：
   ```env
   CAIRN_FEISHU_APP_ID=cli_xxxxxxxxxxxx
   CAIRN_FEISHU_APP_SECRET=xxxxxxxxxxxxxxxxxxxx
   CAIRN_FEISHU_DOMAIN=feishu
   CAIRN_FEISHU_WS_ENABLED=true
   ```
2. 启动独立飞书长连接机器人：
   ```bash
   uv run cairn bot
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

## 3. 支持的飞书双向指令与卡片交互

### 文本指令（私聊直接发，群聊 `@机器人` 后发）

| 指令 | 功能 |
| :--- | :--- |
| `/ping` | 连通性检测，回显你的 `open_id` 与当前 `chat_id` |
| `/help` 或 `帮助` | 查看全部可用指令 |
| `/status` 或 `状态` | 查看当前运行模式、推送是否暂停、本月配额、缓存体积与已收 Bar 数 |
| `/quota` 或 `配额` | 查看本月免费独立标的配额账本明细 |
| `/cache` 或 `缓存` | 查看本地 Parquet 分钟线缓存清单与磁盘占用 |
| `/quote <标的>` 或 `行情 <标的>` | 实时拉取港/美/A 三地行情快照（走长桥 HTTP，不干扰实盘 WS） |
| `/pause` / `/resume` | 远程暂停或恢复实盘信号推送（本地缓存继续记录） |

### 信号卡片交互按钮

每张推送到飞书的策略信号卡片底部自带两个按钮：
- **已知悉**（`ack`）：返回确认 Toast 提示；
- **静默 `<标的>` 1 小时**（`mute_1h`）：立刻在内存 `SignalDispatcher` 中对该标的加 3,600 秒静默，避免震荡行情反复提醒。
