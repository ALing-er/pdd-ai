# 拼多多智能客服自动回复 & 人机协同 Copilot 系统

基于 `FastAPI` + `SQLite` + `Playwright (CDP)` + 大模型 + 混合 RAG 构建的拼多多女装客服自动回复与人机协同系统。无需拼多多官方客服消息接口，通过本地 Edge 附着已登录的商家工作台，实现实时抓取买家消息、自动识别商品、合规生成回复、自动/人工发送，以及知识库的批量导入与在线管理。

---

## 功能特性

- **无官方接口实时收发**：复用专用 Edge 的登录态，通过 CDP + DOM 监听抓取消息，支持多会话轮询、买家连发防抖、商品/订单卡片解析。默认最多并行生成 4 条，可通过 `PDD_REPLY_WORKERS` 调整。同一会话按顺序生成和发送。
- **人机协同托管**：AI 首条回复自动声明身份；买家要求转人工或触发高危售后时，Copilot 小窗弹窗提醒并暂停自动回复，人工处理后可一键交回 AI。
- **混合 RAG 与尺码推荐**：商品参数、尺码表、优惠活动、政策话术统一检索；支持 `165，120穿多大码` 等口语化尺码计算。
- **合规护栏**：拦截微信/手机号/QQ/二维码等站外导流词，以及绝对化承诺、越界赔付等高风险话术；高危场景强制转人工。
- **文件批量导入**：支持 `.xlsx` / `.csv` / `.json` 商品与活动表，`.md` / `.txt` 政策规则。商品文件上传后直接导入有效行，并显示错误行。活动和规则先预览后确认。
- **商品库在线管理**：可搜索、新增、编辑、删除商品及尺码表，保存后立即参与检索。
- **商品自动识别**：买家消息提到商品名称、型号或商品 ID 时自动绑定；多个商品得分接近时判定歧义，交人工选择。

---

## 技术选型

| 模块 | 技术 | 选型理由 |
|---|---|---|
| 后端服务 | FastAPI + Uvicorn | 轻量、异步、自带 OpenAPI，适合本地单机服务 |
| 数据存储 | SQLite（WAL） | 单机零运维，支持 FastAPI 与 bridge 双进程并发读写 |
| 浏览器接入 | Playwright + Edge CDP | 无官方客服接口时，复用真实登录态的低门槛方案 |
| 大模型调用 | httpx + OpenAI 兼容接口 | 可接任意兼容网关；未配置时自动降级为模板话术 |
| 知识检索 | BM25 + TF-IDF 混合 | 无需向量库和 embedding 服务，启动快、结果可解释 |
| 文件解析 | openpyxl + csv / json | 覆盖 Excel、CSV、JSON；配合 python-multipart 接收上传 |
| 前端 | 原生 HTML / CSS / JavaScript | 无构建步骤，440px 伴侣小窗直接加载，修改即生效 |
| 启动与运维 | PowerShell | Windows 一键启动、Edge 拉起、依赖自检与进程管理 |
| 测试 | unittest + FastAPI TestClient | 覆盖 Agent、检索、护栏、桥接与 API |

---

## 系统架构

```mermaid
flowchart LR
  PDD["拼多多商家工作台<br/>专用 Edge · CDP 9222"]
  BR["app/pdd<br/>采集 / 防抖 / 发送"]
  AG["app/agent.py<br/>意图 / RAG / 尺码 / 护栏"]
  DB[("SQLite<br/>data/app.db")]
  API["FastAPI<br/>app/main.py"]
  UI["Copilot 小窗<br/>web/"]
  UP["文件上传<br/>xlsx/csv/json/md"]

  PDD -->|"DOM 消息 / 卡片"| BR
  BR -->|"发送回复"| PDD
  BR -->|"生成草稿"| AG
  AG -->|"引用 / 会话"| DB
  BR -->|"写入队列 / 状态"| DB
  DB -->|"读取队列 / 状态"| BR
  UP --> API
  API <--> DB
  UI <--> API
```

- **双进程**：FastAPI 负责页面与接口，bridge 负责浏览器自动化，两边通过 SQLite 通信，互不阻塞。
- **单机部署**：业务数据、知识库、登录态全部保存在本机 `data/` 目录。
- **可降级**：未配置大模型时自动使用模板话术，系统仍可运行。

---

## 快速开始

### 环境要求

- Windows 10/11
- Python 3.11+
- Microsoft Edge

### 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

配置环境变量（不填 `LLM_API_KEY` 时自动降级为模板模式）：

```powershell
Copy-Item .env.example .env
# 编辑 .env 填入 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY
```

### 一键启动（推荐）

直接双击项目根目录的 **[一键启动.bat](一键启动.bat)**。首次运行会自动创建 `.venv` 并安装依赖，随后启动后端、专用 Edge、右侧置顶 Copilot 小窗和实时桥接。

```powershell
# 自动发送模式（默认）
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1

# 半自动模式：只生成草稿，人工点发送
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1 -AutoSend:$false

# 清理残留的专用 Edge 窗口后启动
powershell -ExecutionPolicy Bypass -File scripts/start_all.ps1 -ResetEdge
```

> 请勿在其他普通浏览器里同时打开拼多多客服聊天页，以免顶掉登录态。长期运营建议使用专用客服子账号登录本工具的 Edge。

### 常用调试命令

如店铺工作台可保持多个聊天标签页在线，可在 `.env` 设置 `PDD_SEND_WORKERS=2` 后重启桥接，启用不同买家并行发送。默认 `1` 使用主聊天页。并行模式使用同一 Edge 登录环境里的独立发送页，页面离线时待发回复进入人工确认，桥接恢复在线后使用主聊天页处理后续回复。

```powershell
# 离线端到端自检（本地 mock 页面，无需拼多多账号）
.\.venv\Scripts\python.exe scripts/check_pdd_env.py

# 页面探针：拼多多改版时导出 DOM / 选择器，用于更新 data/pdd/selectors.json
.\.venv\Scripts\python.exe -m app.pdd.bridge probe --seconds 20 --reload

# 只生成不发送
.\.venv\Scripts\python.exe -m app.pdd.bridge run --dry-run

# 查看桥接状态与队列
.\.venv\Scripts\python.exe -m app.pdd.bridge status
```

---

## 项目结构

```text
dianshang_agent/
├── 一键启动.bat                 # Windows 双击启动入口
├── requirements.txt             # Python 依赖
├── app/
│   ├── main.py                  # FastAPI 接口与页面服务
│   ├── agent.py                 # 对话编排：意图 / RAG / 生成 / 护栏
│   ├── retriever.py             # BM25 + TF-IDF 混合检索
│   ├── tools.py                 # 尺码计算、违禁词、高危词
│   ├── kb_loader.py             # 加载 data/kb 知识库
│   ├── importers.py             # 文件导入：解析 / 预览 / 写入
│   ├── product_matcher.py       # 商品自动识别
│   ├── db.py                    # SQLite 数据访问
│   ├── config.py                # 基础配置
│   └── pdd/                     # 拼多多实时桥接
│       ├── bridge.py            # 主循环、防抖、发送、转人工
│       ├── browser.py           # Edge 拉起与 CDP 附着
│       ├── watcher.js / .py     # 页面 DOM 监听
│       ├── sender.py            # 模拟输入与发送确认
│       ├── policy.py            # 自动发送策略
│       ├── store.py             # 桥接状态与队列
│       └── probe.py             # 页面探针
├── web/                         # Copilot 前端（原生 HTML/CSS/JS）
├── data/
│   ├── app.db                   # 运行时 SQLite（自动生成）
│   ├── kb/                      # 商品、活动、政策、违禁词源文件
│   └── pdd/                     # 选择器配置、日志、浏览器登录态
├── scripts/                     # 启动、自检、导入脚本
├── tests/                       # 单元与浏览器集成测试
├── eval/                        # 离线评测脚本
└── docs/                        # 方案、调研与评测报告
```

---

## 数据导入与商品管理

### 网页上传（推荐）

在「知识库管理」选择或拖入商品文件，系统会解析并导入有效行，显示新增、更新和未通过检查的行号。文件内同一商品 ID 只导入第一条有效记录。优惠活动和规则文件上传后会展示预览，点击「确认导入」后写入。

| 内容 | 格式 | 必填字段 |
|---|---|---|
| 商品 | `.xlsx` / `.csv` / `.json` | `product_id`、`name` |
| 优惠活动 | `.xlsx` / `.csv` / `.json` | `promo_id`、`title` |
| 政策 / 规则 / 话术 | `.md` / `.txt` / `.json` | 标题、正文 |

- 表头支持中英文，例如 `商品ID` / `product_id`、`日常价` / `price`、`规格` / `skus`。
- 商品以 `product_id` 为唯一键，已存在则更新；只覆盖文件中实际提供的列。
- Markdown 按 `## 标题` 拆分为知识切片，同一文件重复上传会清理旧切片。
- 尺码表可用 `size_charts` 列（JSON 数组）导入，也可在商品库中直接编辑。

### 命令行导入（备用）

```powershell
.\.venv\Scripts\python.exe scripts/import_dataset.py --csv your_products.csv
.\.venv\Scripts\python.exe scripts/import_dataset.py --json your_products.json
```

字段格式详见 [data/kb/README.md](data/kb/README.md)。

### 自定义回复

编辑 [data/kb/custom_replies.json](data/kb/custom_replies.json) 后，在网页端点击「重载磁盘 data/kb」或重启服务；也可在「知识库管理」页面在线新增/删除。

---

## 运行测试与评测

```powershell
# 单元与浏览器集成测试
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 离线端到端自检
.\.venv\Scripts\python.exe scripts/check_pdd_env.py

# 离线评测并生成报告
.\.venv\Scripts\python.exe eval/run_eval.py --dataset data/eval/eval_set.jsonl --out docs/eval_report.md
```

---

## 注意事项

- 本项目通过本地浏览器的辅助自动化实现消息收发，不绕过平台认证、不逆向签名接口。
- 建议保持保守发送频率（默认每分钟 6 条、单日 500 条），并使用专用客服子账号。
- 拼多多页面改版后，可能需要通过 `probe` 重新校准 `data/pdd/selectors.json`。
- `.env`、`data/app.db`、浏览器登录态目录均已加入 `.gitignore`，请勿提交到代码仓库。
- 长期大规模商用建议同步申请拼多多开放平台正规服务商 / 商家自研接口权限。
