# 拼多多智能客服自动回复 & 人机协同 Copilot 系统

基于 `FastAPI` + `SQLite` + `Playwright (CDP)` + 大模型 + 混合 RAG 构建的拼多多女装客服自动回复与人机协同系统。**无需拼多多官方开放平台消息接口**，通过本地浏览器 CDP 附着已登录的拼多多商家工作台，实现实时抓取买家消息、自动绑定咨询商品、合规生成并自动发送回复，以及完善的人工接管 / 一键交回 AI 托管闭环。

---

## 核心特性

### 1. 无官方接口实时收发（CDP + DOM 桥接）
- **复用真实登录态**：使用独立 Edge 用户目录（`data/pdd/edge-profile`）扫码登录一次即可长期复用，关闭后台渲染节流。
- **多会话自动轮询**：自动识别左侧「待回复」列表（`ul.five-minute`），在人工未打字且未人工接管时自动点开处理。
- **全类型卡片解析与商品自动绑定**：支持 `.lego-card`（咨询商品规格）、`.good-card`（商品链接卡片）、`.commonCard`（当前用户来自商品详情页）、`.order-card`（订单卡片），自动匹配知识库商品并按会话持久化；切换商品时自动截断旧商品上下文，避免跨商品串味。
- **买家连发聚合防抖**：默认 `2.5s` 短防抖，将买家连续发出的多条短消息（如 `在吗` → `165，120` → `穿多大码`）合并为一轮一次性回复。
- **平台异常与防误判保护**：
  - 自动识别拼多多官方「`-自动回复` / 机器人」发言，不误触发人工接管；
  - 实时检测「账户在别处登录」与「网络出现问题」弹窗，断网自动刷新恢复，顶号实时告警。

### 2. 人机协同托管闭环（Copilot 置顶小窗）
- **AI 首次身份声明**：每个买家会话的首条 AI 回复自动附带声明，告知买家如需真人服务可直接回复「转人工」。
- **转人工强提醒**：买家发送「转人工 / 人工客服」、发送图片或触发高危投诉时，AI 先发一句礼貌过渡话术保住 3 分钟回复率，随后静默锁定该会话，Copilot 小窗立即弹出**顶部红框提醒 + 提示音 + 桌面通知**。
- **一键「🤖 交回 AI 托管」**：人工处理完毕后，点击 Copilot 中的「交回 AI 托管」，AI 立即恢复自动回复；工作台待确认列表点「发送」时支持自动切回目标买家会话。
- **默认小窗 + 原生窗口置顶**：一键启动自动在屏幕右侧打开 `440×860` 伴侣小窗，并通过 Windows 原生 `SetWindowPos` 后台保活固定在屏幕最上方（可随时点击顶部「📌 已置顶」切换）。

### 3. 混合 RAG、确定性尺码计算与合规护栏
- **多源服装知识库**：商品参数、结构化尺码表、时效活动券、售后物流政策、违禁词规则、自定义默认话术（如 `data/kb/custom_replies.json` 中的退换货标准回复）。
- **确定性尺码推荐**：支持 `165，120穿多大码`、`165cm/55kg` 等口语体型解析，自动剥离商品卡片标题与价格噪声。
- **拼多多合规护栏**：严防站外导流（微信/手机号/QQ/私下转账）与绝对化承诺词；高危售后（仅退款、破损、吊牌剪了、12315 等）强制转人工并提供处置 SOP。

---

## 系统架构

```mermaid
flowchart LR
  PDD["拼多多商家工作台 (专用 Edge · CDP 9222)"]
  PDD -->|"DOM 增量扫描 / 卡片识别 / 待回复切换"| BR["app/pdd/bridge.py 实时桥接"]
  BR -->|"消息防抖 + 商品自动绑定"| AG["app/agent.py RAG + 尺码工具 + 护栏"]
  AG --> POL["app/pdd/policy.py 白名单 / 置信度 / 限速 / 托管策略"]
  POL -->|"允许自动发送"| SND["app/pdd/sender.py 模拟输入 + 发送确认"]
  SND --> PDD
  POL -->|"转人工 / 待确认"| DB["SQLite (data/app.db · WAL)"]
  DB <--> API["app/main.py FastAPI :8000"]
  API <--> UI["Copilot 置顶伴侣小窗 (web/)"]
  UI -->|"一键发送 / 交回 AI 托管"| DB
```

---

## 快速开始

### 环境准备
- Windows 10/11 + Python 3.11+ + Microsoft Edge
- 安装依赖：
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\pip.exe install -r requirements.txt
  ```
- 配置环境变量（不填 `LLM_API_KEY` 时自动降级为模板模式）：
  ```powershell
  Copy-Item .env.example .env
  # 编辑 .env 填入 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY
  ```

### 一键启动（推荐）
直接双击项目根目录的 **[一键启动.bat](一键启动.bat)**，或在 PowerShell 运行：

```powershell
# 自动发送模式（默认）：启动后端 + 拼多多专用 Edge + 右侧置顶 Copilot 小窗 + 实时桥接
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1

# 半自动审批模式（仅生成草稿，在 Copilot 小窗人工点发送）
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1 -AutoSend:$false

# 如有残留的旧专用 Edge 窗口，先清理再启动
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1 -ResetEdge
```

> **防顶号提示**：请勿在其他普通浏览器（Edge/Chrome）里同时打开拼多多客服聊天页；长期运营建议在拼多多商家后台新建一个**专用客服子账号**登录到本工具的专用 Edge 中。

### 分步调试命令
```powershell
# 1) 离线环境自检（使用本地 mock 页验证 CDP + 采集 + 发送全链路，无需拼多多账号）
.\.venv\Scripts\python.exe scripts/check_pdd_env.py

# 2) 仅启动专用 Edge（CDP 9222）
powershell -ExecutionPolicy Bypass -File scripts/start_pdd_edge.ps1

# 3) 页面探针（拼多多改版时导出 DOM / 选择器 / WebSocket 报告，用于更新 data/pdd/selectors.json）
.\.venv\Scripts\python.exe -m app.pdd.bridge probe --seconds 20 --reload

# 4) 只监听打印消息（不生成、不发送）
.\.venv\Scripts\python.exe -m app.pdd.bridge watch

# 5) 试跑生成回复但不真正发送
.\.venv\Scripts\python.exe -m app.pdd.bridge run --dry-run

# 6) 查看当前桥接运行状态与队列统计
.\.venv\Scripts\python.exe -m app.pdd.bridge status
```

---

## 项目目录结构

```text
dianshang_agent/
├── 一键启动.bat                 # Windows 双击一键启动入口
├── .env.example                 # 环境变量模板（大模型与 PDD 桥接全部开关）
├── requirements.txt             # Python 依赖（FastAPI / Uvicorn / httpx / Playwright）
├── app/
│   ├── main.py                  # FastAPI 服务（Copilot / KB / PDD 实时接待 / 窗口置顶 API）
│   ├── agent.py                 # 意图识别、上下文改写、自定义回复、RAG、大模型与护栏流水线
│   ├── retriever.py             # BM25 + 向量混合检索（支持 product_id 硬过滤）
│   ├── tools.py                 # 体型解析、确定性尺码计算、违禁词与高危词检测
│   ├── kb_loader.py             # 加载 policies.md / products.json / promotions.json / custom_replies.json
│   ├── db.py                    # 主业务 SQLite 表（商品、尺码、活动、知识库、会话、反馈）
│   ├── config.py                # 应用基础配置
│   └── pdd/                     # 拼多多无官方接口实时桥接模块
│       ├── bridge.py            # 主循环（基线、防抖聚合、商品绑定、自动发送、转人工与命令执行）
│       ├── browser.py           # 专用 Edge 拉起与 CDP 附着、健康恢复
│       ├── watcher.js / .py     # 注入页面的 DOM 监听器（消息、卡片、待回复列表、断线检测）
│       ├── sender.py            # 可信输入、发送按钮点击与气泡回显确认
│       ├── policy.py            # 自动发送策略（白名单、置信度、限速、转人工与 AI 首响声明）
│       ├── store.py             # 桥接状态表（pdd_events / pdd_outbox / pdd_conv_state / pdd_commands）
│       ├── settings.py          # 桥接运行参数与 selectors.json 加载
│       ├── probe.py             # 页面 DOM 与 WebSocket 探针工具
│       └── win_topmost.py       # Windows 原生窗口置顶与失焦保活
├── web/
│   ├── index.html               # Copilot 工作台 / 运营看板 / 知识库管理 / 实时接待界面
│   ├── app.js                   # 前端交互、全局转人工提醒（声音+通知）、置顶与托管控制
│   └── styles.css               # 样式（含 440px 伴侣窄屏布局）
├── data/
│   ├── kb/                      # 知识库源文件（商品、活动、政策、违禁词、自定义默认回复）
│   ├── eval/eval_set.jsonl      # 离线评测集
│   └── pdd/selectors.json       # 已按真实拼多多工作台校准的 DOM 选择器配置
├── scripts/
│   ├── start_all.ps1            # 一键启动核心脚本（后端 + 专用 Edge + 置顶小窗 + 桥接）
│   ├── start_pdd_edge.ps1       # 单独启动专用 Edge 脚本
│   ├── check_pdd_env.py         # 离线端到端链路自检
│   └── import_dataset.py        # 命令行批量导入真实商品 CSV/JSON
├── eval/run_eval.py             # 离线消融对比评测脚本
├── tests/
│   ├── test_agent_pipeline.py   # Agent / RAG / 护栏 / API 单元测试
│   ├── test_pdd_bridge.py       # PDD 桥接 / 防抖 / 置顶 / 托管 / 真实 Edge Mock 集成测试
│   └── fixtures/pdd_mock.html   # 离线模拟聊天工作台页面
└── docs/
    ├── PDD无接口实时接入方案.md   # 无官方接口技术方案、校准指南与风控边界
    ├── 需求分析与市场调研报告.md
    └── eval_report.md
```

---

## 导入真实数据与自定义回复

- **批量导入商品**：
  - 网页端：在「知识库管理」粘贴商品 CSV 导入；
  - 命令行：
    ```powershell
    .\.venv\Scripts\python.exe scripts/import_dataset.py --csv your_products.csv
    .\.venv\Scripts\python.exe scripts/import_dataset.py --json your_products.json
    ```
  - 字段格式详见 [data/kb/README.md](data/kb/README.md)。
- **修改默认回复（如退换货标准话术）**：
  - 编辑 [data/kb/custom_replies.json](data/kb/custom_replies.json) 后在网页端点击「重载磁盘知识库」或重启服务；
  - 也可直接在 Copilot「知识库管理」页面在线新增/删除自定义回复。

---

## 运行测试与离线评测

```powershell
# 运行全套单元与浏览器集成测试（32 项）
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 运行离线端到端链路自检
.\.venv\Scripts\python.exe scripts/check_pdd_env.py

# 运行评测集消融实验并生成报表
.\.venv\Scripts\python.exe eval/run_eval.py --dataset data/eval/eval_set.jsonl --out docs/eval_report.md
```

---

## 风控与合规说明

- 本项目通过本地浏览器的辅助自动化实现消息收发，**不绕过平台认证、不逆向签名接口**。
- 建议始终开启保守频率限制（默认每分钟 6 条、单日 500 条），使用专用客服子账号，并保留高危售后人工审核机制；长期大规模商用建议同步申请拼多多开放平台正规服务商 / 商家自研接口权限。
