# ResearchTrance

ResearchTrance（研迹）是一款基于 LangGraph 编排的多智能体深度研究应用，面向技术调研与文献查阅。 输入研究问题后，系统会检索网页和学术资料，并行阅读来源、提取可核查的主张、交叉比对证据，最终生成带引用的中文研究报告。你可以追溯结论对应的来源，在分歧图谱中对照不同观点及其证据，也可以在同一个研究线程里继续追问。

后端使用 FastAPI 提供研究提交、进度查询和报告读取接口，使用 PostgreSQL 保存研究任务、报告和图谱数据，并通过 pgvector 匹配语义相近的主张。研究任务由持久化队列交给独立 Worker 执行。前端使用 React 渲染研究进度、报告和分歧图谱，使用 Vite 进行开发与构建。

![ResearchTrance 中文首页，展示问题输入框和研究模式](docs/researchtrance-hero.webp)

## 功能与界面

- **发起研究与追问**。在研究线程中提交问题，按需进行深度研究、快速研究或对话追问，并在历史记录中查看已有报告。
- **跟踪研究进度**。查看检索、分析与报告生成过程中的 Agent 日志。使用服务端凭据的深度研究任务支持刷新页面后按原报告继续查看已保存的进度。
- **阅读证据与引用**。研究报告集中展示研究结论、资料来源、证据分歧与仍待回答的问题，支持导出引用。
- **浏览分歧图谱**。配置向量嵌入服务后，深度研究可以把规范化主张及其证据关系写入共享图谱，供后续查询和比较。

![ResearchTrance 中文研究报告，展示研究结论和引用导出入口](docs/researchtrance-report.webp)

![ResearchTrance 分歧图谱，展示长上下文模型与 RAG 的观点分歧和证据来源](docs/researchtrance-disagreement-graph.webp)

## 系统架构

React 前端通过 FastAPI 提交研究请求和读取结果。下面的架构图展示服务端凭据模式下的深度研究路径。API 与独立 Worker 使用同一个 PostgreSQL 数据库，浏览器通过报告 ID 查询任务状态、日志和研究结果。

```mermaid
flowchart TD
    UI["React 浏览器界面"] -->|"提交问题 · 查询报告与进度"| API["FastAPI"]
    API -->|"写入报告和任务 · 读取结果"| DB[("PostgreSQL + pgvector")]
    DB -->|"提供待认领任务"| W["独立 Worker"]
    W -->|"执行研究"| G["LangGraph 工作流"]
    W -->|"续租与更新任务状态"| DB
    G -->|"保存日志、证据与报告"| DB
```

### 深度研究流程

LangGraph 编排研究阶段。系统先尝试从已有图谱回忆相关资料，再搜索网页或学术来源。逐来源的阅读与主张提取可以并行执行，汇总后的证据交给后续节点比较、分析分歧和生成报告。

```mermaid
flowchart TD
    Recall["回忆已有图谱证据"] --> Search["检索网页与学术资料"]
    Search --> Read["并行阅读来源并提取主张"]
    Read --> Compare["归并主张并交叉核对证据"]
    Compare --> Conflict["识别分歧与研究缺口"]
    Conflict --> Graph["归并图谱证据"]
    Graph --> Report["综合证据并生成带引用的报告"]
    Graph -.->|"启用向量嵌入时写入"| Knowledge[("共享知识图谱")]
```

### 持久化任务执行

使用服务端凭据的深度研究请求会在同一个 PostgreSQL 事务内创建 `Report` 和 `Task`。独立 Worker 认领任务并在运行期间通过心跳续租。待认领任务保存在数据库中，Worker 启动后可继续认领。运行中失去租约的任务会被回收并标记为失败。浏览器刷新后可按原报告 ID 恢复进度查询。快速研究、自带凭据的深度研究（BYOK）和对话沿用 API 进程内的执行方式。

## 技术栈

| 层级 | 技术 | 应用中的职责 |
| --- | --- | --- |
| 前端 | React、Vite、Tailwind CSS | 输入问题、展示研究进度、报告、引用和图谱 |
| 后端 | Python、FastAPI、Pydantic、SQLAlchemy | 提供 HTTP 与 WebSocket 接口，校验请求并读写数据库 |
| Agent 编排 | LangGraph | 组织检索、阅读、证据分析、图谱归并和报告生成 |
| 模型与检索 | Anthropic Claude、Tavily、arXiv、Semantic Scholar、PubMed | 生成与分析文本，检索网页和学术资料 |
| 数据与任务 | PostgreSQL、pgvector、独立 Python Worker | 保存研究数据与任务，支持向量查找和异步执行 |
| 向量嵌入 | Voyage AI | 为主张匹配和图谱归并提供向量表示 |
| 运行与测试 | Docker Compose、pytest、Playwright | 启动本地应用，验证 API、任务执行和浏览器交互 |

## 快速开始

准备 Docker 和 Docker Compose，进入仓库根目录。

### 1. 配置环境变量

首次启动前，将 `.env.example` 复制为 `.env`。在 Bash 中执行 `cp .env.example .env`，在 PowerShell 中执行 `Copy-Item .env.example .env`。已有 `.env` 时直接编辑对应配置。

| 变量 | 用途 |
| --- | --- |
| `ANTHROPIC_API_KEY` | 服务端深度研究使用的模型凭据 |
| `TAVILY_API_KEY` | 服务端深度研究使用的网页检索凭据 |
| `VOYAGE_API_KEY` | 可选，启用向量嵌入和图谱相关能力 |
| `JWT_SECRET` | 签发登录令牌。建议使用固定值，便于应用重启后保留登录状态 |

### 2. 启动应用和 Worker

先启动 PostgreSQL、API 和前端。

```sh
docker compose up -d --build
```

确认 [API 健康检查](http://localhost:8000/health) 能访问后，在另一个终端启动独立 Worker。

```sh
docker compose run --rm --no-deps backend python -m worker
```

### 3. 发起一次研究

打开 [应用首页](http://localhost:5173)，注册或登录后输入一个问题并选择深度研究。保持 Worker 运行，即可在页面跟踪任务进度，并在研究完成后打开报告查看来源与引用。

## 主要接口

完整请求结构可查阅 [交互式 API 文档](http://localhost:8000/docs)。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/auth/signup`、`/auth/login` | 注册、登录 |
| `POST` | `/reports` | 提交研究请求并获取报告 ID |
| `GET` | `/reports/{id}` | 读取报告、来源、分歧与研究缺口 |
| `GET` | `/reports/{id}/progress` | 查询队列报告的状态与增量 Agent 日志 |
| `GET` | `/reports/{id}/citations` | 导出报告引用 |
| `GET` | `/usage` | 查询深度研究剩余额度 |
| `GET` | `/graph/disagreements` | 获取共享图谱中的分歧主张 |
| `GET` | `/graph/claims/{id}` | 查看主张及其关联证据 |
| `WS` | `/ws/reports/{id}` | 接收进程内执行路径的实时进度消息 |

## 项目结构

```text
.
├── backend/
│   ├── agents/                # 研究节点、检索连接器、嵌入与图谱写入
│   ├── api/                   # 路由、认证与 WebSocket
│   ├── db/                    # 数据模型、连接与任务队列
│   │   └── task_queue.py      # 任务认领、续租、回收和状态提交
│   ├── pipeline/              # LangGraph 编排与研究模式入口
│   ├── tests/                 # 后端与任务执行测试
│   ├── main.py                # FastAPI 应用入口
│   └── worker.py              # 独立任务消费者入口
├── frontend/
│   ├── src/
│   │   ├── components/        # 研究界面、报告与图谱组件
│   │   └── hooks/             # 登录状态与研究进度
│   └── tests/                 # 浏览器端验收
├── docs/
│   └── durable-queue-runbook.md
├── .env.example               # 环境变量模板
├── docker-compose.yml         # 本地服务编排
├── DEPLOY.md                  # 部署说明
└── LICENSE
```

## 测试与部署

在仓库根目录执行以下命令运行后端测试。

```sh
cd backend
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

涉及 PostgreSQL 行锁与跨进程行为的用例使用专用测试库。配置 `DEEPFIELD_TEST_POSTGRES_URL` 后再运行相关用例。数据库准备、浏览器验收和任务故障排查见[队列运行手册](docs/durable-queue-runbook.md)。

自托管时，为 API 与 Worker 配置同一个 PostgreSQL 实例，并将 Worker 作为独立的常驻进程运行。生产环境变量和各组件的部署步骤见[部署说明](DEPLOY.md)。

