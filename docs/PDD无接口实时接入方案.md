# 拼多多无官方接口 · 实时消息接入与自动回复方案

> 体检对象：`D:\ALing_project\dianshang_agent`（Copilot 人机协同系统）
> 体检时间：2026-11-30
> 结论先行：**你的项目已经解决了“怎么答”，缺的是“怎么收、怎么发”。** 不依赖官方接口也能做到实时收发，推荐 **CDP 附着真实登录态 Edge + DOM 增量监听 + 可信输入发送**，并已在本仓库落地可运行代码与离线 E2E 测试。

---

## 1. 项目现状体检

### 1.1 已经具备的能力

| 模块 | 现状 | 对目标的复用价值 |
| --- | --- | --- |
| `app/agent.py` | 意图识别、上下文改写、混合检索、尺码工具、违禁词护栏、转人工判断、模板降级 | **直接复用为“大脑”**，无需改动 |
| `app/main.py` | `POST /api/assist` 单轮生成接口 | 可作为 bridge 的生成入口（也支持进程内直调） |
| `web/` | 人工粘贴买家消息 → 生成话术 → 一键采纳 | 已新增「实时接待」Tab，承载待确认队列 |
| `data/app.db` | SQLite 会话/商品/知识库 | 新增 `pdd_*` 表，复用同一库（WAL） |
| `tests/` | 26 个用例（含 5 个真实浏览器 mock E2E） | 覆盖采集、方向判定、发送确认、策略、去重 |

### 1.2 真正的缺口

| 缺口 | 说明 |
| --- | --- |
| **Ingress（消息来源）** | 没有从拼多多商家工作台读取买家消息的通道 |
| **Egress（发送通道）** | 没有把生成结果写回聊天窗口的能力 |
| **会话模型** | 没有“买家/会话/消息 id/方向”的持久化，无法做多轮与去重 |
| **发送策略** | 没有自动/人工分流、限速、人工接管、失败兜底 |
| **可观测性** | 无法度量“买家发出 → 我们回复”的真实延迟（3 分钟回复率） |

### 1.3 一个常被误解的点

`scripts/learn_playwright_copilot.py` **不能直接改成拼多多脚本**：

- 它开头有 `ensure_local_url()` 安全护栏，只允许 `127.0.0.1 / localhost`；
- 它操作的是你自己的工作台 DOM，不是拼多多页面；
- 项目 `.venv` 里当时并没有安装 Playwright（本次已安装 1.65.2）。

### 1.4 本机环境实测（会影响方案选型）

| 实测项 | 结果 | 影响 |
| --- | --- | --- |
| 正在运行的 Edge | 有，但命令行**没有** `--remote-debugging-port`，9222 未监听 | **无法直接附着当前窗口**，必须用专用实例或重启带参 |
| Playwright | 项目 venv 未安装，已装 `1.65.2` | 需要写进 `requirements.txt` |
| 本机 Chromium 内核 | `ms-playwright/chromium-1228`，与 1.65.2 需要的 1255 不匹配 | 不下载 150MB，直接 `channel="msedge"` 复用 Edge 158 |
| Edge 后台节流 | 最小化/失焦时 `setInterval` 会被降到约 1 次/分钟 | 必须由 Python 主动 `Runtime.evaluate` 扫描，并在启动参数关闭节流 |

---

## 2. 没有官方接口，为什么仍然能做实时收发？

把“客服聊天”拆成四层，官方接口只是第一层的官方版本：

```
① 会话层：登录态（Cookie / localStorage / 设备指纹）
② 传输层：WebSocket / 长轮询，服务端把新消息推给页面
③ 渲染层：Vue 把消息渲染成 DOM 气泡
④ 动作层：contenteditable 输入 + 「发送」按钮
```

浏览器里这四层**本来就完整存在**。我们要做的是：

- ① 复用你已经扫码登录的浏览器配置（不自建登录、不碰密码）；
- ② 不解析协议，直接从 ③ 的 DOM 拿增量消息（协议改了也不怕）；
- ④ 用 CDP 产生**可信输入事件**，让 Vue 正常更新并提交。

这也是为什么方案的重点不是“破解接口”，而是**工程稳定性**：去重、会话隔离、发送确认、限速、人工接管。

---

## 3. 四条技术路线对比

| 路线 | 实时性 | 稳定性 | 开发量 | 页面改版敏感 | 风控暴露面 | 结论 |
| --- | --- | --- | --- | --- | --- | --- |
| 官方开放平台 / 服务市场客服机器人 | 高 | 高 | 中 | 无 | 合规 | 你没有接口，且通常有资质/类目门槛，**不作为一期** |
| **CDP + DOM 监听（本方案）** | 高（700ms 级） | 中高 | 中 | 中（选择器可配置 + 几何兜底） | 中 | **一期推荐** |
| CDP + WebSocket 抓帧 | 最高 | 中 | 中高 | 低 | 中 | **二期增强**，能覆盖非当前会话 |
| MITM 代理（mitmproxy） | 高 | 低 | 高 | 协议/加密一变就崩 | 高（装证书、全量流量） | **不推荐** |
| Windows UIA / OCR 截图识别 | 低（秒级） | 低 | 高 | 低 | 低 | 仅作为兜底，不作为主链路 |

**为什么 MITM 不推荐**：需要给系统/浏览器装根证书；PDD 若启用证书固定直接失效；抓到的可能是 protobuf/加密帧；维护成本高，而且会把账号全部流量暴露在代理里。**DOM 路线虽然“土”，但它是页面自己渲染出来的最终事实，抗协议变更能力最强。**

---

## 4. 推荐架构（已落地）

```
┌─────────────────────────────┐
│ Edge（专用 profile，人工扫码）│
│ mms.pinduoduo.com 客服工作台 │
└──────────────┬──────────────┘
               │ CDP 127.0.0.1:9222（仅本机）
┌──────────────▼──────────────────────────────────────────┐
│ app/pdd/bridge.py  （独立进程，浏览器崩了不影响 API）    │
│                                                         │
│  watcher.js ── 增量消息（方向/会话/文本/dom_id）          │
│      │                                                  │
│      ▼                                                  │
│  store.py ── pdd_events（去重、基线、历史）               │
│      │                                                  │
│      ▼                                                  │
│  agent.assist_reply ── RAG + 尺码工具 + 护栏 + 置信度     │
│      │                                                  │
│      ▼                                                  │
│  policy.py ── 白名单 / 置信度 / 冷却 / 限速 / 人工接管    │
│      │                                                  │
│      ├── 自动发送 ── sender.py ── insertText + 点击发送   │
│      └── 待确认   ── pdd_outbox                            │
└──────────────┬──────────────────────────────────────────┘
               │ 同一 SQLite（WAL）
┌──────────────▼──────────────┐
│ FastAPI /api/pdd/*           │
│ Web 工作台「实时接待」Tab     │
│ （人工审批 → 命令表 → bridge）│
└─────────────────────────────┘
```

设计要点：

1. **bridge 独立进程**：浏览器/页面崩了只影响接待，不影响 Copilot API 与知识库。
2. **审批不需要额外消息队列**：工作台写 `pdd_commands`，bridge 每轮消费，天然幂等可重放。
3. **所有回复都落 `pdd_outbox`**：即使自动发送，也有完整审计记录（谁、何时、什么意图、置信度、耗时、失败原因）。

---

## 5. 关键设计（这些才是“能不能长期跑”的分水岭）

### 5.1 登录态：专用 profile，人工扫码一次

不要接管日常 Edge，也不要把账号密码交给脚本：

```powershell
.\scripts\start_pdd_edge.ps1
```

它会用 `--user-data-dir=data/pdd/edge-profile` 拉起一个独立 Edge：

- 首次：扫码登录拼多多商家后台，进入「客服工作台」；
- 以后：登录态保存在该 profile，直接复用；
- CDP 只监听 `127.0.0.1:9222`，不对外网开放。

**为什么不能附着你现在这个 Edge？** 实测它的命令行没有 `--remote-debugging-port`，CDP 端口没开，任何工具都接不进去。Chrome/Edge 不支持对已运行实例“中途开启”调试端口，只能重启带参，或用独立实例（推荐后者，不打断你日常使用）。

### 5.2 实时性：不要让页面自己定时

页面在后台标签/最小化时，`setInterval` 会被节流到分钟级。因此：

- **Python 每 700ms 调一次 `Runtime.evaluate`**：`scan() + drain()`，CDP 求值不受页面定时器节流影响；
- Edge 启动参数加 `--disable-background-timer-throttling` 等三项，保底；
- 实测成本：一次扫描只处理消息列表最后 10 行，单次 < 10ms，CPU 可忽略。

### 5.3 只扫最后 10 行 + 启动基线：避免“重启后把历史全回一遍”

- 每条消息在 DOM 上打 `data-aling-mid`，同一元素只上报一次；
- 只扫描列表末尾 10 行，向上滚动加载历史不会误判为新消息；
- bridge 启动时把当前可见消息记为 `is_baseline=1`，**永不回复基线消息**；
- 页面刷新/导航导致监听器丢失时，自动重装并**重建基线**。

> 注意：bridge 停机期间进来的消息，重启后会被当作历史消息（基线）处理，**不会补答**；需要补答请人工在拼多多窗口回复。这是为了避免重启后把积压消息一次性全回、触发风控。

### 5.4 去重三层

| 层 | 机制 | 解决什么 |
| --- | --- | --- |
| DOM | `data-aling-mid` | 同一条消息被重复扫描 |
| 数据库 | `pdd_events.event_key UNIQUE` | 进程重启/重放 |
| 业务 | 同会话 45s 内同文本 | 列表重渲染产生新节点 |

### 5.5 收发方向判定：class 优先，几何兜底

1. 行 class 里出现 `left/other/buyer/receive` → 买家；`right/self/mine/send` → 客服；
2. 否则比较气泡中心与消息列表中线：偏右=客服，偏左=买家；
3. 都判断不了 → 标记 `unknown`，**只记录、不回复**（宁可漏答，不可错答）。

### 5.6 发送：可信输入 + 发送确认，绝不盲目重试

```
点击输入框 → Ctrl+A / Backspace → keyboard.insert_text(回复)
→ 定位「发送」按钮坐标并 mouse.click
→ 轮询 DOM 是否出现同文客服气泡
→ 未确认且输入框仍有内容，才用 Enter 兜底一次
→ 仍未确认：标记 failed + 保存截图，不重复发送
```

- `insert_text` 产生的是可信 `input` 事件，Vue 受控输入框才会真正更新；
- 坐标点击比 `element.click()` 更接近真人，兼容被遮挡/自定义组件；
- “同文气泡确认”是**唯一**的发送成功标准，避免“以为发了其实没发”或“发重了”。

### 5.7 人工接管

如果检测到一条**不是本进程发出**的客服消息（店长/客服手动回复了），该会话自动暂停自动回复 `PDD_HUMAN_TAKEOVER_MIN` 分钟（默认 10）。这样人机不会互相抢话。

### 5.8 自动发送闸门（默认全关）

`PDD_AUTO_SEND=0`（默认）时，所有回复只进待确认箱。打开后还要同时满足：

- 意图在 `PDD_AUTO_SEND_INTENTS` 白名单（默认：寒暄/尺码/参数/物流/优惠，**不含售后、投诉、改地址**）；
- `confidence >= PDD_MIN_CONFIDENCE`（默认 0.7）；
- 未触发 `handoff_suggested` / `guardrail_hits`（高危词、过度承诺、站外导流）；
- 会话冷却 `PDD_CONV_COOLDOWN_SEC`、全局 `PDD_RATE_PER_MIN`、当日 `PDD_DAILY_LIMIT`；
- 非人工接管期。

任何一条不满足 → 留在待确认箱，人工点「发送」。图片/表情/空回复会记为 `needs_human`，不会自动发声，请直接在工作台或拼多多窗口人工回复。

### 5.9 商品绑定

按优先级：

1. `PDD_PRODUCT_ID` 显式指定；
2. 买家消息/会话标题里命中商品名（取最长匹配）；
3. 店内只有一个商品且 `PDD_PRODUCT_AUTOPICK=single` → 自动绑定；
4. 否则走全店通用知识（`product_id=None`）。

> 同一买家问多个商品时，一期会以“当前商品”或通用知识作答；二期可从右侧订单卡读取 `product_id`。

### 5.10 多会话（一期边界）

一期固定**只处理当前打开/新进入的会话**（不做自动切换）。理由：

- 只有当前会话的消息列表在 DOM 里完整渲染；
- 自动切换会话需要识别“未读角标 + 会话项”，这部分选择器强依赖页面，建议先 probe 再开；
- 对单客服小店，人工本来就会点开新会话，一期足够跑通闭环。

二期：扫描会话列表未读角标 → 依次点开 → 采集 → 回复 → 下一个；或用 WS 直采（见 5.13）。

### 5.11 3 分钟回复率

每条 `pdd_outbox` 记录 `latency_ms = 生成耗时 + 发送耗时`，`sent_at` 与 `pdd_events.created_at` 的差值就是真实首响延迟。建议目标 **P95 < 30s**（LLM 模式通常 3~8s）。

### 5.12 页面改版应对

拼多多前端类名不公开且会变，所以：

- 默认选择器只是兜底，真实值写 `data/pdd/selectors.json`，**改版只改配置不改代码**；
- `probe` 一键导出候选列表/输入框/发送按钮/选中会话项 + WebSocket 帧；
- 几何启发式保证“即使一个 class 都不匹配，也能靠左右位置判断方向”；
- 发送失败自动存截图到 `data/pdd/failures/`，便于定位。

### 5.13 WebSocket 直采（二期增强，值得提前了解）

Playwright 可以监听页面 WebSocket 帧：

```python
page.on("websocket", lambda ws: ws.on("framereceived", handler))
```

若帧是 JSON（很多商家后台是），可以直接拿到 `msgId / conversationId / 时间戳 / 文本`：

- 覆盖**非当前会话**的消息，实时性比 DOM 更好；
- 发送仍走 DOM（WS 发送涉及签名/序列化，没必要碰）；
- 代价：需要 `page.reload()` 才能挂上新连接；协议字段一变就要改解析。

建议：先用 `probe --reload` 抓 20 秒帧，确认格式后再决定是否升级。**一期不把 WS 作为主链路**，避免被协议绑死。

---

## 6. 已实现代码清单

Web 工作台新增「实时接待」Tab（状态、待确认队列、最近消息）：

![实时接待面板](../assets/pdd_live_tab.png)

| 文件 | 作用 |
| --- | --- |
| `app/pdd/settings.py` | 全部环境变量、选择器合并（默认 + 用户 JSON） |
| `app/pdd/browser.py` | CDP 检测/拉起 Edge/附着/等待登录/健康检查 |
| `app/pdd/watcher.js` | 页面内监听器：定位消息列表、解析行、方向、会话、增量队列 |
| `app/pdd/watcher.py` | Python 封装：注入、`scan+drain`、发送确认查询 |
| `app/pdd/sender.py` | 可信输入、坐标点击发送、同文气泡确认、Enter 兜底 |
| `app/pdd/policy.py` | 自动发送闸门、回复清洗（去 Markdown/内部备注）、非文本识别 |
| `app/pdd/store.py` | `pdd_events / pdd_outbox / pdd_conv_state / pdd_commands` |
| `app/pdd/bridge.py` | 主循环、基线、去重、生成、发送、命令消费、心跳 |
| `app/pdd/probe.py` | DOM/选择器/WebSocket 探针，输出 JSON + HTML 快照 |
| `scripts/start_pdd_edge.ps1` | 拉起专用 Edge（CDP + 独立 profile + 关节流） |
| `scripts/check_pdd_env.py` | 离线自检：CDP 附着 → 采集 → 发送（不登录拼多多） |
| `web/index.html` + `app.js` + `styles.css` | 新增「实时接待」Tab：状态、待确认队列、最近消息 |
| `tests/test_pdd_bridge.py` | 18 个用例，其中 5 个真实 Edge + mock 页面 E2E |

命令速查：

```powershell
# 环境自检（不需要拼多多账号）
.\.venv\Scripts\python.exe scripts/check_pdd_env.py

# 启动专用 Edge
powershell -ExecutionPolicy Bypass -File scripts/start_pdd_edge.ps1

# 探针：导出页面结构 + WebSocket 帧
.\.venv\Scripts\python.exe -m app.pdd.bridge probe --seconds 20 --reload

# 只监听、打印消息（验证采集是否正常）
.\.venv\Scripts\python.exe -m app.pdd.bridge watch

# 审批模式（默认，不自动发）
.\.venv\Scripts\python.exe -m app.pdd.bridge run

# 查看状态
.\.venv\Scripts\python.exe -m app.pdd.bridge status

# 全量测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## 7. 从 0 到 1 落地步骤

### 第 1 步：装依赖 + 自检

```powershell
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\python.exe scripts/check_pdd_env.py
```

期望输出：`[PASS] CDP + DOM 采集/发送链路可用。`

### 第 2 步：启动专用 Edge 并登录

```powershell
powershell -ExecutionPolicy Bypass -File scripts/start_pdd_edge.ps1
```

- 扫码登录商家后台；
- 进入「客服工作台」，**保持这个窗口打开**（可最小化，但不要关闭）；
- 确认 `http://127.0.0.1:9222/json/version` 可访问。

### 第 3 步：探针校准选择器

```powershell
.\.venv\Scripts\python.exe -m app.pdd.bridge probe --seconds 20 --reload
```

查看 `data/pdd/probe_report.json`：

- `lists[0].cls / rowClasses` → 消息列表与消息行的真实 class；
- `composers` → 输入框；
- `sendButtons` → 发送按钮；
- `activeItems.dataAttrs` → 会话项的 `data-uid`（有的话，多会话去重最稳）。

写入 `data/pdd/selectors.json`（可只写需要覆盖的键）：

```json
{
  "messageListSelectors": [".chat-message-list"],
  "rowSelectors": [".message-item"],
  "convHeaderSelectors": [".chat-header .buyer-name"],
  "conversationListSelectors": [".conversation-list"],
  "composerSelectors": [".chat-input [contenteditable='true']"]
}
```

### 第 4 步：验证采集

```powershell
.\.venv\Scripts\python.exe -m app.pdd.bridge watch
```

用另一个号（或让同事）给店铺发一句「165cm 55kg 穿什么码」，终端应出现：

```
买家消息 [买家昵称]：165cm 55kg 穿什么码
```

> 收不到就回到第 3 步，重点看 `probe_report.json` 里的 `lists` 与 `rowClasses`。

### 第 5 步：审批模式跑 1~2 天

```powershell
.\.venv\Scripts\python.exe -m app.pdd.bridge run
```

同时启动 Copilot Web（另一个终端）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

打开 `http://127.0.0.1:8000` → 「实时接待」：

- 左侧买家消息自动出现；
- 生成结果进入「待人工确认」；
- 点「发送」→ 命令表 → bridge 执行 → 拼多多窗口真正发出；
- 点「忽略」→ 标记 skipped。

### 第 6 步：灰度自动发送

先只放最安全的意图：

```powershell
$env:PDD_AUTO_SEND = "1"
$env:PDD_AUTO_SEND_INTENTS = "chitchat,size_advice"
$env:PDD_MIN_CONFIDENCE = "0.8"
$env:PDD_CONV_COOLDOWN_SEC = "15"
$env:PDD_RATE_PER_MIN = "4"
.\.venv\Scripts\python.exe -m app.pdd.bridge run
```

观察 `pdd_outbox` 的 `sent/failed/pending` 比例与失败截图，再逐步放宽。

### 第 7 步：常态化

- 用任务计划/守护进程保证 bridge 常驻；
- 每天看一眼 `outbox status=failed` 与 `data/pdd/bridge.log`；
- 页面改版后先跑 probe，再更新 `selectors.json`；
- 大促前压测：限速、人工接管、故障 kill switch（`PDD_AUTO_SEND=0` 或 Ctrl+C）。

---

## 8. 风险与合规边界（必须看）

1. **平台规则风险**：拼多多商家后台的用户协议通常禁止第三方外挂/自动化工具操作客服账号。浏览器自动化在技术上可行，但**可能触发风控（行为检测、设备指纹、频率异常），导致限权甚至封店**。本方案不承诺规避风控，只做“低频、真人节奏、可随时接管”的工程约束。
2. **只用于自己的店铺、自己的账号**；不要做多店铺批量、代运营群控、营销骚扰。
3. **不自动登录**：扫码由人完成，脚本不接触账号密码、不保存验证码。
4. **数据最小化**：只落库买家消息文本与回复，不抓订单、手机号、地址；日志可定期清理；`page_snapshot.html` 仅本地调试用，含买家信息，用完删除。
5. **合规话术**：现有 `check_guardrails` 已覆盖站外导流（微信/QQ/手机号）与过度承诺；自动发送前再经过 `sanitize_reply`，去掉 Markdown 与内部备注。
6. **“3 分钟人工回复率”口径**：平台是否把机器人回复计入“人工”，以平台规则为准；不要为了指标刷回复。
7. **建议先在副账号/测试店铺灰度**，确认稳定后再上主店；保留一键停用能力。

---

## 9. 验收指标与迭代

| 指标 | 目标 | 数据来源 |
| --- | --- | --- |
| 采集延迟（买家发出 → bridge 入库） | P95 < 2s | `pdd_events.created_at` vs 页面时间 |
| 发送成功率 | > 99% | `pdd_outbox.status=sent / (sent+failed)` |
| 重复回复率 | 0 | `event_id` 唯一 + 45s 文本窗口 |
| 错发会话率 | 0 | 发送前校验 `conv_key` |
| 首响延迟 | P95 < 30s | `latency_ms` |
| 人工接管率 | 观测项 | `pdd_conv_state.human_takeover_until` |

**Roadmap**

1. WS 直采：覆盖非当前会话，降低 DOM 依赖；
2. 未读会话自动切换（需要 `conversationListSelectors` + 角标选择器）；
3. 商品自动识别：从右侧订单卡/商品卡读 `product_id`；
4. 失败幂等重试：发送失败进入重试队列，带最大次数与人工确认；
5. 多店铺/多客服号：profile 与 bridge 实例隔离；
6. 移动端/千牛类客户端：UIA + OCR 兜底（仅当 Web 不可用时）。

---

## 附录 A：环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PDD_CDP_URL` | `http://127.0.0.1:9222` | CDP 地址 |
| `PDD_CHAT_URL` | 商家客服工作台 | 目标页面 |
| `PDD_PROFILE_DIR` | `data/pdd/edge-profile` | 专用浏览器配置目录 |
| `PDD_AUTO_LAUNCH` | `1` | CDP 不在时是否自动拉起 Edge |
| `PDD_POLL_MS` | `700` | 扫描间隔 |
| `PDD_AUTO_SEND` | `0` | 是否自动发送（默认人工确认） |
| `PDD_AUTO_SEND_INTENTS` | 见上 | 自动发送意图白名单 |
| `PDD_MIN_CONFIDENCE` | `0.7` | 自动发送最低置信度 |
| `PDD_CONV_COOLDOWN_SEC` | `8` | 单会话发送冷却 |
| `PDD_RATE_PER_MIN` | `6` | 全局限速 |
| `PDD_DAILY_LIMIT` | `500` | 每日自动发送上限 |
| `PDD_HUMAN_TAKEOVER_MIN` | `10` | 人工发言后暂停分钟数 |
| `PDD_PRODUCT_ID` | 空 | 强制绑定商品 |
| `PDD_PRODUCT_AUTOPICK` | `single` | 单商品自动绑定 |
| `PDD_MAX_REPLY_CHARS` | `480` | 回复长度上限 |
| `PDD_SEND_CONFIRM_TIMEOUT` | `8` | 发送确认超时（秒） |
| `PDD_SELECTORS_PATH` | `data/pdd/selectors.json` | 选择器覆盖文件 |

## 附录 B：故障排查

| 现象 | 优先排查 |
| --- | --- |
| `CDP 未就绪` | 是否运行了 `start_pdd_edge.ps1`；9222 是否被占用；是否已有同 profile 的 Edge 在跑 |
| `等待登录超时` | 专用 Edge 里是否完成扫码；是否停在客服工作台（不是商家首页） |
| `未找到聊天输入框` | `probe` 看 `composers`，覆盖 `composerSelectors`；输入框是否在视口下半部分 |
| `send_unconfirmed` | 看 `data/pdd/failures/*.png`；是否被弹窗/遮罩挡住；发送按钮文字是否为“发送” |
| 收不到新消息 | `probe` 看 `lists` 与 `rowClasses`；行是否被 `skipRow` 误判（时间/系统提示） |
| `probe` 看不到聊天 DOM | 聊天区可能在 iframe 内：需要改为对 `page.frames` 中的聊天 frame 注入监听器（一期假设同页） |
| 回复到错误会话 | 是否在 bridge 发送前切换了会话；开启审批模式、发送前校验 `conv_key` |
| 重复回复 | 检查 `event_key`、45s 文本窗口；页面是否整体重渲染导致新 `mid` |
| 最小化后延迟变大 | 确认启动参数含 `--disable-background-timer-throttling`；不要用页面 `setInterval` |
