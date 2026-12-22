# Deepfield Phase 1.2 · Durable Task Queue

状态：Phase A–E 已通过导师验收，Phase F 完成交付审计。Phase F.1 整理部署与复现说明。

[开源 Deepfield 源码基线](https://github.com/shrish186/deepfield/tree/2015debb252e4000efdb95e85a8c0c61fb3af1b0) 固定在 `2015debb252e4000efdb95e85a8c0c61fb3af1b0`。本文记录 `feature/durable-task-queue` 在该提交之上的 A–E 改造。

验证范围：原架构结论来自固定提交及 Phase 1.1 运行证据。A–E 的验收与 Phase F 的最终复验见 §11.1–11.6。D 和 E 使用实际编译后的 LangGraph 与替代外部服务。

## 1. Problem Statement

开源基线的 API 先提交 `Report(pending)`，再登记当前进程的后台回调。进程在响应后、回调执行前退出时，数据库里只剩报告，重启后的启动清理会把它改成 `failed`。Phase 1.1 已用真实 HTTP、两个 Uvicorn 进程、PostgreSQL 和 Fake Pipeline 复现。原镜像的验收日志中，同一个报告 ID 在 `201` 后从 `pending` 变为 `failed`，替身调用数始终为 0。

## 2. Goals / Non-goals

- **目标**：让已受理的待执行研究跨 API 重启存活。支持独立 Worker 并发认领，明确失联处理和终态写入权，浏览器能通过现有报告查询结束等待。
- **首版范围**：使用服务端凭据的 `deep` 请求。以当前归一化后的 `mode == "deep"` 且现有 BYOK 判断为假为准。现有 BYOK deep、basic、chat 继续走兼容的进程内执行路径。
- **非目标**：引入 Redis、Celery、RabbitMQ，整单自动重试，LangGraph 节点续跑，保证外部调用恰好一次，跨进程实时日志，以及调整搜索、提示词或七节点顺序。客户端重复 POST 的请求级幂等另行处理。

## 3. Existing Architecture

本节架构表链接到 Phase 1.1 验证的固定开源提交。改造后的 API、Worker 与 Pipeline 见 §7。

| 源码 | 已核实的行为 |
|---|---|
| [创建报告](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/api/routes.py#L247) | 校验问题、模式、额度和会话。新会话先独立提交。随后提交并刷新 `Report(pending)`，调用 `background_tasks.add_task(run_pipeline, ...)`，返回 `ReportSummary` 和 HTTP 201。BYOK 凭据通过内存参数传入。 |
| [启动清理](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/main.py#L34) | lifespan 先调用 `init_db()`，再批量将全部 `pending/running` 报告改为 `failed`，最后做图谱快照回填。 |
| [Pipeline 入口](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/pipeline/graph.py#L98) | `run_pipeline()` 返回 `None`。启动时和结束时通过独立 Session 写 Report 状态。执行有 600 秒超时。超时和部分异常被捕获、写失败并可能正常返回。初始 SQL 写入和启动日志在主要 `try` 外，仍可抛出。最后调用本地 `mark_complete`。 |
| [节点实现](https://github.com/shrish186/deepfield/tree/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents) | deep 顺序为 `0 → 1 → 2 → 3 → 4 → 6 → 5`。图未配置 checkpointer。节点有自己的数据库会话，见 §9。 |
| [日志](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/base.py#L213) · [WebSocket](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/api/websocket.py#L21) | `emit` 提交 AgentLog 后广播。连接、回放缓冲和完成标记在各自进程内。 |
| [模型](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/db/models.py#L32) · [数据库](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/db/database.py#L70) · [测试夹具](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/tests/conftest.py) | SQLAlchemy 2 使用异步 Session、`expire_on_commit=False`、`Mapped` 和 `mapped_column`。时间字段使用带时区时间戳。启动用 `create_all` 加幂等 DDL，仓库无 Alembic。现有路由测试使用内存 SQLite、HTTPX ASGITransport、替身 Pipeline，并跳过主 app lifespan。 |

### 3.1 Report 删除

**源码已验证。** 路由、前端 API 封装和仓库现有业务代码中未找到删除 Report、Thread 或 User 的入口，也未找到应用主动发出的 Report 删除语句。数据库仍有删除链。`threads.user_id` 和 `reports.thread_id` 都是 `ON DELETE CASCADE`，ORM 的 `Thread.reports` 也配置了 `delete-orphan`。因此删除关联用户或其 Thread 可以间接删除报告。直接通过 `Report.user_id` 的外键删除用户则只将该列清空。 [鉴权路由](../../backend/api/auth.py) · [报告路由](../../backend/api/routes.py) · [ORM 关系及外键](../../backend/db/models.py)

**设计建议，尚未实现。** 保留拟议的 Task → Report 级联外键，首版不新增删除接口，并禁止运维或清理脚本删除带 pending/running Task 的 Report 或能级联到它的 Thread/User。禁止删除属于当前应用与运维约束，普通级联外键不会按 Task 状态阻止直接 SQL。若未来开放删除，同一事务须按现有队列锁顺序锁定并重查相关 Task，遇到活跃任务返回冲突（HTTP 409）。父级删除也必须检查全部受影响报告，直接 SQL 若需同等保证则另行设计数据库级保护。

**已验证范围见 §11 的 T10。** A 在 SQLite 与 PostgreSQL 上验证删除 Report、Thread 或 User 会级联移除 pending、running 和 completed Task。C 验证删除 Report 后，Fake Worker 的心跳查无 Task，取消执行且两行均未重建。D 验证删除 Task 行后，AgentContext 拒绝受保护的 AgentLog 写入。真实 Worker 在 Thread/User 级联删除后的完整取消、拒写与不重建流程尚未验证。活跃任务删除保护尚未实现。被删的 pending Task 无法认领。running Worker 不会自动收到数据库删除通知。已发出的外部请求也不会被撤销。报告 GET 按现有语义返回 404。已提交的共享图谱数据也不会随报告完整清除，例如 `ClaimEvidence.report_id` 和 `ClaimSnapshot.report_id` 当前只是可空整数。 [共享图谱模型](../../backend/db/models.py) · [报告 404](../../backend/api/routes.py#L441)

### 3.2 Report 输入不可变性

**源码已验证。** `query`、`context`、`mode`、`source_scope`、`year_min`、`include_domains`、`exclude_domains` 在创建时写入。现有应用没有修改这些字段的 API 或写入路径。Pipeline 和启动清理更新 `Report.status`。评论和上传 PDF 的路由写其他表，上传会另写 Source、Claim，但不改这七个字段。Layer 5 查询报告下的来源，因此队列输入字段固定也不代表关联材料或外部搜索结果固定。 [创建报告](../../backend/api/routes.py#L272) · [上传写入](../../backend/api/routes.py) · [合成读取](../../backend/agents/layer5_synthesis.py)

**D 已实施读取。** Report 是唯一输入来源，现有产品路径中这七个字段创建后只读。Worker 在单独读事务中加载参数，关闭 Session 后再执行。外部 SQL/导入脚本同样不得改活跃任务的输入，此约束未在数据库层强制。如果以后新增修改入口且只需允许终态报告编辑，可在同一事务锁 Task、拒绝 pending/running 的修改。如果需求允许在排队或执行期间编辑，或存在无法约束的外部写入，则可在接单时原子保存版本化输入快照，代价是字段复制、兼容旧任务和版本迁移。

## 4. Proposed Architecture

```mermaid
flowchart LR
    A["FastAPI POST /reports"] --> B["PostgreSQL 同一事务写 Report + Task"]
    B --> C["提交后返回 201 + 原报告 ID"]
    B --> D["独立 Worker 原子认领并提交"]
    D --> E["run_pipeline 执行原有七节点"]
    E --> F["结构化执行结果"]
    F --> G["Worker 在同一事务内更新两张表的终态"]
    D --> H["续租与过期回收"]
    H --> G
    G --> I["浏览器读取报告与持久化进度"]
```

队列使用 PostgreSQL，原因是受理事务可以原子写入 Report 和 Task，Worker 也可以直接从同一数据库认领。Task 记录执行状态与归属，Report 原有字段提供执行输入与面向用户的状态。独立 Worker 进程不会依赖 API 进程的内存或回调。

## 5. Data Model

建议 ORM 类 `Task` 对应 `research_tasks`。采用与现有模型一致的 `id` 命名，文中以 task ID 指该主键。

| 字段 | 类型与约束 |
|---|---|
| `id` | `Integer` 主键，数据库生成。 |
| `report_id` | `Integer NOT NULL UNIQUE`，外键 `reports.id ON DELETE CASCADE`。唯一约束兼作按报告查询的索引。`Report.task` 为可选的单值 ORM 关系，兼容无任务行的旧报告。 |
| `status` | `String(16) NOT NULL`，数据库默认 `pending`，CHECK 限定四个状态。 |
| `created_at` | `DateTime(timezone=True) NOT NULL`，服务端时间默认值。 |
| `started_at`、`completed_at` | 可空的带时区时间戳，分别记认领和进入任一终态的时间。 |
| `lease_owner` | 可空 `String(128)`，包含进程实例 ID，供排障和所有权检查。 |
| `lease_token` | 可空 SQLAlchemy `Uuid(as_uuid=True)`，每次认领生成随机 UUID。为内部执行凭据，不出现在 API 或日志。 |
| `lease_until`、`heartbeat_at` | 可空的带时区时间戳，分别记租约截止和最近一次认领或续租。 |
| `error_code`、`error_message` | 可空 `String(32)` 和 `String(240)`。失败时记允许列表中的代码及固定安全文案，例如 `lease_expired`，不存原始异常、请求头或密钥。 |

- 用具名 CHECK 强制时间和租约字段对应状态。pending 无开始、结束或租约，running 有开始和全部租约字段且无结束，终态有开始与结束、清空活跃租约。可保留终态的最后一次 `heartbeat_at` 供诊断。只有 failed 保存失败代码和文案。
- PostgreSQL 部分索引 `(created_at, id) WHERE status = 'pending'` 对应认领，`(lease_until, id) WHERE status = 'running'` 对应回收。若索引由 ORM 声明，为 SQLite 测试提供等价的部分索引定义。并发与锁测试仍用 PostgreSQL。
- 迁移为新增表和索引，沿用 SQLAlchemy metadata 与 `init_db()`。发布顺序为排空或停掉旧 API → 单进程执行可重复的 schema 初始化 → 启动新版 API 与 Worker。Worker 启动时检查表和必要结构，缺失则退出。旧数据库中的 Report 不补造 Task，不删除业务数据。回滚到旧 API 前先排空现存持久化任务，或用新版工具将其明确结束，避免旧清理逻辑误标。
- Worker 从已提交的 Report 读取 `query/context/mode/source_scope/year_min/include_domains/exclude_domains`，并以独立 Session 物化输入。队列支持期间这些输入字段视为不可修改。Task 无重复 payload 或凭据，服务端模型配置由 Worker 运行时读取。

## 6. Task State Machine

| 操作 | Task | Report | 权限 |
|---|---|---|---|
| API 受理 | 创建 `pending` | 创建 `pending` | 同一事务提交。 |
| Worker 认领 | `pending → running` | `pending → running` | 锁住 Task 行后同一事务更新。 |
| 当前执行完成 | `running → completed/failed` | 同步到同一终态 | Worker 在持有有效租约时写入。 |
| 过期回收 | `running → failed` | `running → failed` | 回收逻辑持有行锁且确认已过期。 |

对有 Task 的报告，提交后的状态只由队列操作写入，两表状态在每次提交后相同。任意一表未命中预期状态时整笔回滚并记录不变量错误。终态没有出边，pending 无等待过期规则。手动重新提问会创建新的 Report；同一个 Task 的状态不会重置。

## 7. API / Worker / Pipeline Responsibilities

- **API，B 已实现**：保留鉴权、额度检查、会话归属、响应字段和 201。使用服务端凭据的 deep 请求，在现有请求 Session 中组装新 Thread（如需）、Report 和 Task。一次 ORM flush 按外键依赖顺序写入，再构造 `ReportSummary`，提交成功后才返回。认证依赖和读查询可能已触发 SQLAlchemy autobegin，使用明确的 commit/rollback 边界。一旦写入或提交失败，本次写入全部回滚。成功的两条记录都为 pending，API 不注册后台回调。D 接入后，basic、BYOK deep 和 chat 继续由 FastAPI `BackgroundTasks` 调用同进程中的兼容适配器。 [实现](../../backend/api/routes.py#L272)
- **启动清理，B 已实现**：在 `init_db()` 后使用 `~Report.task.has()` 生成相关 `NOT EXISTS`。仅将无 Task 的 `pending/running` 报告改成 `failed`，保护所有已有 Task 的报告，并保留旧报告终态。API 不改 Task 状态。 [实现](../../backend/main.py#L34)
- **Worker，D 已接入真实图**：在 `backend` 中运行 `python -m worker` 会从 `DATABASE_URL` 消费服务端 deep 任务，要求配置 `ANTHROPIC_API_KEY` 和 `TAVILY_API_KEY`，Voyage 可选。Phase E 和 F 在隔离环境中验收。托管平台部署未验证。原 `python -m worker --fake` 仍使用 `DEEPFIELD_TEST_POSTGRES_URL`，无需模型凭据，Fake 会消费专用库待办。每进程一次执行一个任务。支持 `TASK_POLL_SECONDS=1`、`TASK_SWEEP_SECONDS=5`、`TASK_LEASE_SECONDS=60`、`TASK_HEARTBEAT_SECONDS=15`、`TASK_SHUTDOWN_GRACE_SECONDS=30`、`TASK_PIPELINE_TIMEOUT_SECONDS=600`。启动检查 PostgreSQL 和必要字段，心跳间隔必须小于租约时长的一半。 [Worker 入口](../../backend/worker.py) · [队列事务](../../backend/db/task_queue.py)
- **关闭，C 已实施**：收到 SIGINT/SIGTERM 后停止发起新认领。已启动的执行可在 30 秒默认宽限内继续续租并写终态，期满取消并等待关联协程。如果信号到达时认领已在进行，认领可能先提交，本进程不会再启动它。未写终态的任务由存活或重启的 Worker 在租约过期后回收。外部进程监督器的终止宽限应覆盖正常清理。
- **Pipeline 契约，D 已实施**：`execute_claim()` 载入 Report 参数，封装带 `task_id/report_id/lease_owner/lease_token` 的 `AgentContext`，再调用 `run_pipeline()`。真实图顺序仍为 `L0 → L1 → L2 → L3 → L4 → L6 → L5`。正常结果由 `PipelineResult(status, error_code)` 表示，固定映射派生错误文案；意外异常、超时、非法结果分别为 `execution_error`、`timeout`、`invalid_result`。`LeaseLost` 和 `CancelledError` 沿调用链传播。Worker 独占两表的终态，连接异常时只可用新短事务重查租约并尝试终结，原执行不会重跑。basic、BYOK deep、chat 由兼容适配器管理 Report 和原有 WebSocket。 [Pipeline 入口](../../backend/pipeline/graph.py)
- **写入权**：`run_pipeline()` 不直接改 Task 或 Report 状态。独立 Worker 依据结构化结果更新两表。兼容适配器只负责无 Task 的旧路径，写 Report 的状态并在提交终态后发本进程 `complete`。排队路径的阶段日志通过 §9 的受保护写入提交，结束后浏览器读取 Report 终态。

## 8. Failure Handling

| 场景 | 处理 |
|---|---|
| 入队事务失败 | 回滚新 Thread、Report、Task，返回数据库错误响应。若提交已成功但响应丢失，任务仍可执行。重复 POST 可能产生新报告。 |
| API 在认领前退出 | 保留两张表的 pending。Worker 可在 API 恢复前后认领。 |
| Worker 认领事务报错或提交结果不明 | 未确认认领成功时不启动 Pipeline。若数据库实际已认领，等待租约回收。 |
| 认领提交后、Pipeline 首次执行前崩溃 | 按已开工处理。过期后两表 failed，替身调用次数可能为 0。 |
| Pipeline 超时或返回失败 | 有效租约下提交两表 failed，记稳定错误码。已提交的阶段结果保留。 |
| Worker 崩溃、续租失败或库暂不可用 | 已确认失去归属则取消执行。续租的数据库异常只允许在已知剩余租期内短暂重试，仍无法确认则保守取消。数据库恢复且有 Worker 时运行过期回收。 |
| 终态事务写入失败 | 回滚两表。连接断开导致提交未知时从新 Session 查询已提交状态，仅可依据有效租约重发终态写入，无需重跑 Pipeline。过期后交回收处理。 |

## 9. Concurrency and Lease Design

1. **认领**：在 PostgreSQL 默认 READ COMMITTED 下，按 `created_at, id` 取一条 pending，用 `FOR UPDATE SKIP LOCKED` 锁住 Task 行。生成新 token、设置 owner 和数据库时间，写 Task 和 Report 的 running 并提交。提交成功后才可发出研究调用。锁只覆盖这笔数据库操作。
2. **续租**：独立协程在短事务内按 task ID 锁行，获得锁后取数据库 `clock_timestamp()`，验证 `status = running`、owner 和 token 匹配且 `lease_until > 当前数据库时间`。设置 `heartbeat_at` 和新截止时间。受影响行数为 0 则视为失去归属，触发协作取消。
3. **终结和回收**：按相同锁顺序操作 Task 后再写 Report。终结必须通过与续租相同的校验。回收按 `lease_until, id` 以 `SKIP LOCKED` 寻找候选并在锁内重新检查 `lease_until <= 当前数据库时间`。确认过期才同步写失败和 `lease_expired`，再清除活跃租约字段。终结和回收对同一行互斥。固定以数据库时间计算，避免 Worker 时钟差异或长事务的静态 `now()`。
4. **阶段写入，D 已实施**：`AgentContext.write_session()` 在同一连接锁定 Task，检查 running、owner/token、数据库过期时间和本进程停止信号，再执行节点 SQL。统一 flush 后重查时间与停止信号，失效则整批回滚并抛 `LeaseLost`。锁直到该事务结束。模型、搜索、向量和可前置的只读查询都在该事务以外。队列事务的 lock timeout 为 2 秒，statement timeout 为 5 秒，保护事务另有 6 秒应用级时限。每个并发来源使用独立 Session。

C 的前三项已实现。Worker 使用事务内 PostgreSQL 时钟判定租约。续租连接异常时，仅在本地已确认期限内短暂尝试。期限按发送事务前的单调时钟保守估计，因此本地停止可能略早于数据库允许回收的时间。回收与终态写入仍以数据库条件为准。

### 9.1 数据库写入清单

前四列是 **D 开工前的只读盘点**，源码链接指向固定开源基线。最后一列是 **D 已实施的事务映射**。旧「直连」指节点自行从全局 Session 工厂取会话。D 的执行上下文统一选择队列保护事务或兼容的独立事务。

| 开源基线源码 | 写入对象 | 原 Session 来源 | 原实现自行 commit | 队列化后 |
|---|---|---|---|---|
| [L0 召回](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer0_recall.py#L24) | 图谱只读，日志见 emitter | 自取 `AsyncSessionLocal` | 否 | 保留只读路径。 |
| [L1 搜索](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer1_search.py#L232) | 新增 Source | 节点直连 | 是 | 外部搜索结束后用保护事务批量写。 |
| [L2 提取](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer2_summariser.py#L150) | 更新 Source 摘要、缺失的作者/年份/venue，新增 Claim | 每个来源协程各自直连 | 是，每来源一次 | 每来源保留独立保护事务。不得共享同一 AsyncSession。 |
| [L3 归并](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer3_crossref.py#L114) | 更新 Claim 的置信度、支持数、来源层标记 | 节点直连 | 是 | 使用保护事务写本阶段更新。 |
| [L4 分歧](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer4_conflict.py#L168) | 新增 Conflict，以及 gap、open_question 两类 Gap | 节点直连 | 是 | 使用同一保护事务写两类结果。 |
| [L5 合成](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer5_synthesis.py#L151) | 新增 ReportSection | 节点直连 | 是 | 模型调用和可前置的读在锁外，章节入库在保护事务内。 |
| [L6 写图](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/layer6_graph.py#L40) | CanonicalSource、CanonicalClaim、ClaimEvidence、ClaimLink、ClaimSnapshot | 节点直连，向下传给所有写 helper | 是，节点统一提交 | 先完成 embeddings，再进入同一保护事务调用 helpers。提交后的计数查询留在事务外。 |
| [Agent Base 的 emitter](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/base.py#L213) | 每次发进度插入一条 AgentLog，各阶段和编排器都会调用 | `ctx.emit` 闭包内部直连 | 是，每条日志一次 | 注入队列专用 emitter，日志事务也校验租约。禁止队列路径退回默认 emitter。 |
| [编排器 `_set_status`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/pipeline/graph.py#L90) | 更新 Report.status | 编排器直连 | 是 | 队列路径移除此写入权，由 Worker 管理两表。兼容适配器继续单独处理无 Task 的报告。 |

**L6 helpers 已逐项核对。** 它们都接收 Layer 6 传入的 Session。现有助手函数没有调用 commit 或开启独立 Session，`flush()` 及后续查询触发的 autoflush 都在调用方事务中。进入写事务前必须先锁 Task，避免校验前的 autoflush 写入。

| helper | 当前写入与并发特征 |
|---|---|
| [`upsert_canonical_source`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/graph_store.py#L140) | 按 URL 先查再插。命中后 ORM 执行 `times_cited += 1`，可更新标题与可信度。新行 flush。 |
| [`upsert_canonical_claim`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/graph_store.py#L190) | 选近似观点后 `report_count += 1`、刷新时间，或新增行并 flush。这里的计数是现有合并调用的累加，不能直接解释为严格去重后的报告数。 |
| [`link_evidence`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/graph_store.py#L220) | 先查组合键，新增证据边时递增 `support_count`、重算 confidence，再 flush。已存在时直接返回。 |
| [`upsert_disagreement`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/graph_store.py#L252) | 按有序观点对和关系查找。命中后 `observed_count += 1`、改时间和描述，否则插入并 flush。 |
| [`record_snapshot`](https://github.com/shrish186/deepfield/blob/2015debb252e4000efdb95e85a8c0c61fb3af1b0/backend/agents/graph_store.py#L593) | 保存当时的计数与置信度并 flush。由 L6 在该报告的证据附加后调用。 |

**共享图谱串行化已实施。** Task 行锁仅验证本次执行权。D 为 L6 的队列与 BYOK 路径，以及启动回填，共用一个 PostgreSQL 事务级 advisory lock。此锁在 embeddings 与来源读取之后、图谱第一条查询之前取得，覆盖近邻匹配、首次插入、计数、证据边和快照。PostgreSQL 测试让两个写入者交错，`times_cited`、`report_count`、`observed_count` 都保留两次贡献，重复证据边只计算一次。锁竞争下吞吐和超时降级频率未压测。原 fail-soft 规则可跳过图谱贡献，数据库之外的直接写入者也不受这个约定约束。 [图谱锁](../../backend/agents/graph_store.py)

**其他绕过上下文的写入已定位。** API 启动的 `_backfill_claim_history()` 新开全局 Session，调用 `backfill_claim_snapshots()` 的 flush 后由 API 自行提交。Worker 不运行该初始化回填，发布初始化须先于消费。basic/chat 的独立 Session、PDF 上传、评论及 DDL 都位于队列 deep 执行之外。学术连接器、嵌入、检索辅助和 WebSocket 管理器没有自己的业务写库提交。 [回填提交](../../backend/main.py#L19) · [回填 helper](../../backend/agents/graph_store.py) · [basic](../../backend/pipeline/basic.py#L212) · [chat](../../backend/pipeline/chat.py#L147) · [初始化 DDL](../../backend/db/database.py#L70)

保护仅覆盖实际执行校验的数据库写入。事务在持锁期间可能延后回收。提交前检查与提交之间仍有很短的时间窗口，因此保证按数据库的锁顺序提交，不能保证每笔事务都早于现实时间上的租约截止。先前合法提交的阶段数据不回滚，已发出的模型、搜索和向量请求也可能继续或计费。续租失败后的协作取消无法提供完整执行隔离。该设计保证旧 token 无法覆盖终态，并保护上表列出的阶段写入，避免将它描述为外部效果恰好一次。 [PostgreSQL SELECT 锁语义](https://www.postgresql.org/docs/16/sql-select.html#SQL-FOR-UPDATE-SHARE) · [行锁](https://www.postgresql.org/docs/16/explicit-locking.html#LOCKING-ROWS) · [数据库时间](https://www.postgresql.org/docs/16/functions-datetime.html#FUNCTIONS-DATETIME-CURRENT)

### 9.2 LeaseLost 与取消传播

**开工前源码核查。** 编排器、L0/L6 的降级以及 L1–L5 的搜索、解析或模型降级使用宽泛异常捕获。搜索改写、学术连接器和 embeddings 也有容错分支。L2 原有普通 `gather()` 在首个异常后可能留下活跃兄弟任务。学术层原有 `gather(return_exceptions=True)` 可能把单个连接器的取消对象送入结果解析，接着被 L1 当作普通故障覆盖。URL 等纯解析的宽泛捕获不会接收异步控制信号。basic/chat 的降级保留在无 Task 的兼容入口。 [Python gather](https://docs.python.org/3.12/library/asyncio-task.html#asyncio.gather) · [CancelledError](https://docs.python.org/3.12/library/asyncio-exceptions.html#asyncio.CancelledError)

**D 已实施。**

1. 心跳和数据库写保护共享执行取消信号。确认租约失效、Task 消失或续租在预算内无法确认时，先置停止信号，再取消并等待正在执行的 Pipeline 协程。每个节点入口检查信号及有效租约。L2 子任务取到信号量后、发外部请求前也检查本地信号，阻止等待中的来源继续启动。节点入口校验和后续执行有时间差，写入仍必须重新在数据库事务内校验。
2. 在普通 `except Exception` 前显式重抛 `LeaseLost`，避免 L0/L6 等降级分支把租约丢失改写为「跳过」。`asyncio.CancelledError` 按 asyncio 的取消机制传播，普通 `except Exception` 不会捕获它。学术连接器保留普通故障降级，聚合层收到取消或 `LeaseLost` 时取消并等待其余子任务退出。Pipeline 内部使用 `PIPELINE_TIMEOUT_SECONDS`，Worker 使用 `TASK_PIPELINE_TIMEOUT_SECONDS` 限制整个执行器调用。两层超时均可产生 `timeout` 失败结果。Worker 写入 Task 和 Report 的终态前必须在事务内验证当前租约仍有效。租约丢失及外部取消均不得产生成功或覆盖终态。
3. L2 保有每个来源协程的 task handle。任一子任务因租约失效、意外错误退出，或父任务被取消时，取消所有未完成任务，再用 `gather(..., return_exceptions=True)` 等待全部退出。这次 gather 只用于清理，结束后重抛原控制信号或原异常。不得只对已抛错结束的 gather 调用 cancel。清理阶段保持父级持有所有子任务，反复取消时也不得提前释放控制或启动下一节点。对仍未结束的任务由进程关闭宽限与强制终止兜底。
4. 最后一层防线在数据库。写事务先锁 Task，要求 running、owner/token 匹配且租约未过期，缺行也拒绝。已开的写事务执行前述 flush 和复查，并在取消或失效时回滚。清理阶段不能发出共享状态终态写入，除非仍持有有效租约并符合终结契约。

**已验证和剩余边界。** 真实图测试确认失效后后继节点不进入。L2 在部分失败、父任务及重复取消时等所有子任务退出。模拟学术连接器单独取消也会传给调用方。外部真实 SDK 的取消与计费未测试。对已发出的请求或合法提交的数据不承诺撤销。 [取消与等待实现](../../backend/pipeline/control.py)

## 10. WebSocket Limitations

E 新增 `GET /reports/{id}/progress`。状态与按 AgentLog ID 排序的增量记录由 PostgreSQL 提供，接口使用 `after_id` 游标与 `has_more`，每页最多 100 条。队列日志写入持 Task 行锁，兼容日志写入持 Report 行锁，使同一报告的日志 ID 与提交顺序一致。响应仅包含报告摘要、状态、是否队列化、公开日志字段和下一页游标。

前端在提交或选择会话后保存 `#/report/{id}`，登录后可用该 ID 恢复所属会话与日志。每个 Turn 独立轮询，正常间隔 2 秒，错误退避最多 15 秒，单次请求 10 秒超时。切换报告或卸载终止计时器和请求。终态到达后排空滞后的日志页，再停止轮询。报告正文由原 `GET /reports/{id}` 加载，失败状态单独展示。

兼容 basic、BYOK deep、chat 保持 API 进程中的 WebSocket 日志和 `complete`。浏览器通过子协议传递 JWT，API 检查报告所有权后仅协商 `deepfield`。HTTP 状态是终态依据，WebSocket 完成信号可提前唤醒查询。队列路径直接轮询数据库日志。

报告及关联读取和写入使用相同的 Bearer 鉴权与所有权约束。对未登录返回 401，对非所有者返回 404。历史报告仅在存在可归属的会话所有者时回退到该所有者。公共聚合图谱仍按既有规则发布。 [轮询](../../frontend/src/hooks/useReportProgress.js) · [权限](../../backend/api/auth.py) · [运行手册](../durable-queue-runbook.md)

## 11. Acceptance Criteria

| ID | 验收行为 |
|---|---|
| **T1** | 故意令 Task 插入失败。请求不返回 201，独立连接确认 Report、Task 和本次新 Thread 均无残留。成功路径收到 201 后从另一个连接立即可读到 Report 与 Task，状态均为 pending。 |
| **T2** | 暂停 Worker，真实 HTTP POST 得到 201，强制终止并重启 API。读取同一个 Report ID 和 Task ID，仍为 pending。启动 Worker，Fake Pipeline 恰好调用一次，Task 与 Report 都 completed，GET 返回 completed。 |
| **T3** | 两个独立 Worker 和数据库 Session 同时争抢同一 pending Task，仅一个成功认领并启动 Fake，另一方无任务，最终执行记录恰好一条。 |
| **T4** | Worker 认领并进入 Fake 后强制退出，过期回收同步置两表 failed，代码为 `lease_expired`，GET 返回 failed。后续扫描与轮询均无再次调用。补测认领后、Fake 进入前退出的调用数为 0。 |
| **T5** | 分别用不匹配的 token、已过期但尚未回收的旧 token 和回收后的 token 尝试终结，均被拒绝，两表和失败原因不被覆盖。失效 token 也不能续租。 |
| **T6** | 注入一个在 Pipeline 内部捕获异常并正常返回结构化 failed 的执行，验证 Worker 同步写 failed，保存稳定错误代码。补测普通未捕获异常和超时。 |
| **T7** | 启动清理跳过有 Task 的 pending/running 报告，只使无 Task 的遗留 pending/running 失败，旧终态不变。兼容模式继续走原本地路径。迁移空库、有旧报告的库及重复启动均成功。 |
| **T8** | 让队列化 Fake 尝试受保护的阶段写入和日志。过期后写入被拒绝，正在执行的受保护事务若在提交前确认过期则回滚，先前提交数据保留。覆盖重复 heartbeat、续租与回收竞争、终结与回收竞争。 |
| **T9** | **已验证。** 浏览器阻断报告 WebSocket 连接后，HTTP 轮询仍可读取持久化日志及状态，并在 completed 后停止轮询。API 重启造成的瞬时 HTTP 错误和刷新后恢复同一报告均已验证，也验证了 failed 展示和兼容路径的 WebSocket 回放。**尚未独立验证。** WebSocket 持续连接但无消息，以及切换报告后丢弃旧请求响应。 |
| **T10** | **已验证。** A 验证数据约束，以及直接删除 Report、Thread 或 User 时 Report 和 Task 的数据库级联。B 验证删除与编辑请求被拒绝后，活跃任务和七个输入字段保持原值。C 验证删除 Report 后 Fake Worker 取消且不重建。D 验证删除 Task 行后 AgentContext 拒绝受保护的 AgentLog 写入。**尚未验证。** 在真实 Worker 执行期间通过 Thread 或 User 级联删除，观察从租约失效到取消、拒写及不重建的完整流程。 |
| **T11** | 用显式事件屏障覆盖 L2 子任务抛出 LeaseLost、父协程取消和单个学术连接器取消。确认兄弟协程的退出事件均已观察到，等待信号量的协程不发新请求，后继节点不进入，受保护写入无新增。覆盖 L0/L6 的降级处理并确认控制异常未成功返回。 |

阶段记录依次为 A（§11.1）、B（§11.2）、C（§11.3）、D（§11.4）、E（§11.5）和 F（§11.6）。

### 11.1 阶段 A 实际验收

[阶段 A 测试](../../backend/tests/test_task_model.py) 覆盖 SQLite 内存库（启用外键）和启用 pgvector 的隔离 PostgreSQL。阶段 C 的历史全量记录（§11.3）包含 A 的 **16 项通过**。其中 7 个模型用例在两种数据库各执行一次，另有 2 个 PostgreSQL 初始化用例。

| 范围 | 已验证结果 |
|---|---|
| Task 与 Report 关系 | 旧 Report 可无 Task。新 Task 可双向加载所属 Report，默认状态为 `pending` 且自动生成创建时间。数据库拒绝空、不存在或已被占用的 `report_id`。 |
| 状态与租约约束 | 拒绝未知状态，以及与状态不符的时间戳、租约和失败详情字段。接受合法的 running、completed 和 failed 记录，并校验租约 UUID、保留的心跳和失败码。 |
| 数据库级联 | 在两种数据库分别直接删除 Report、Thread 或 User，关联的 Report 及 pending、running、completed Task 一起删除。该用例验证数据库外键行为，执行中 Worker 的响应见 T10 分阶段记录。 |
| 索引与 PostgreSQL 初始化 | 两种数据库均检查待认领和待回收的部分索引及其谓词。PostgreSQL 单独覆盖空 schema 与已有 Report、无 Task 表的兼容 schema。重复调用 `init_db()` 保留旧 Report 和已有 Task，并补回手工移除的 pending 索引。 |

### 11.2 阶段 B 实际验收

本轮在隔离 PostgreSQL 和 SQLite 上运行 [阶段 B 测试](../../backend/tests/test_task_api.py)。Pipeline 调用点使用替身。

| ID | 已验证结果 |
|---|---|
| **B1** | PostgreSQL 拒绝 pending Task 的插入，HTTP 返回 500。独立连接看到 Task、Report 都未写入，新建 Thread 一起回滚。沿用的旧 Thread 保留。 |
| **B2** | API 返回 201 后，一条在请求期间独立租用的 PostgreSQL 连接立即读到同一个 Report 和 Task，两者均为 pending。GET 保持原有报告结构，替身未执行。 |
| **B3** | 强制终止第一个 Uvicorn 进程，在同一 PostgreSQL 启动第二个进程。Task 和关联 Report 的 pending/running 状态保留，无 Task 的遗留 pending/running 报告变为 failed。遗留终态保留，替身未执行。该测试只覆盖 API 侧。 |
| **B4** | basic、BYOK deep、chat 各调用替身一次，参数包括原有 BYOK 内存凭据，不创建 Task。 |
| **B5** | 源码中没有 Report、Thread 或 User 删除入口，也没有 Report 输入修改入口。测试中对应 DELETE 返回 404/405，PATCH/PUT 返回 405，Report 七个输入字段及活跃 Task 保持原值。直接 SQL 的级联限制继续按 T10 验收。 |

### 11.3 阶段 C 实际验收

在隔离 PostgreSQL 16 上执行 [阶段 C 测试](../../backend/tests/test_task_worker.py)，使用真实 API 或 Worker 子进程和离线替身。测试命令为 `python -m pytest -q -s -p no:cacheprovider tests/test_task_worker.py`，环境变量 `DEEPFIELD_TEST_POSTGRES_URL` 指向安装有 pgvector 的专用测试库。

| 场景 | 证据 |
|---|---|
| **T2 重启后执行** | 真实 POST 获得 201，强制重启 API 后保留原 Report 和 Task ID。启动独立 Worker，Fake 调用一次，两表均 completed，GET 返回 completed。 |
| **T3 并发与锁** | 两个 Worker 进程同时争抢，只有一次 Fake 调用。Fake 暂停时，独立连接以 NOWAIT 取得 Task 行锁，之后仍观察到心跳。另锁住最早待办，认领立即跳到下一条。 |
| **T4 崩溃回收** | 分别在认领提交后、Fake 进入前，以及进入 Fake 后强杀 Worker。由另一进程在到期后将两表置为 failed，保存 lease_expired，两种故障的 Fake 调用数分别为 0、1，GET 可查失败。 |
| **T5 旧租约拒绝** | 错误 owner、错误 token、已到期尚未回收和已回收的 token 均不能续租或覆盖终态。 |
| **T6 结果与失败** | 显式失败、异常、超时和无效结果均同步两表失败。模拟终态写入前后连接异常，执行器仍只调用一次。 |
| **T8 的 C 部分、关闭与任务丢失** | 验证续租、结束与回收竞争。替换 token、删除 Task 所属 Report 或续租持续失败时取消 Fake，迟到成功不会写入。验证 SIGTERM、宽限内完成、宽限用尽由后续 Worker 回收，均不会继续认领下一项。真实节点与日志写入保护留到 D。 |

另用全新专用数据库烟测 `python -m worker --fake`。一条待办落为 completed/completed，SIGTERM 后进程退出码为 0。全量 `python -m pytest -q -s -p no:cacheprovider` 为 **107 passed**，包含原有 64 项、A 的 16 项、B 的 8 项与 C 的 19 项。测试中的数据库连接故障为注入异常，未实测真实断网。阶段 C 暂不支持对外启用。

### 11.4 阶段 D 实际验收

[阶段 D 测试](../../backend/tests/test_task_pipeline.py) 在 Docker 内用 PostgreSQL 16.16 和 pgvector 0.8.7 的专用库执行。LLM、搜索、学术连接器和 embeddings 都由替身接管，LangGraph、Worker、锁、SQL 和提交使用真实实现。D 的 23 项均通过。全量 `python -m pytest -q -s -p no:cacheprovider` 为 **130 passed**，包含此前 107 项和 D 的 23 项。10 条 Pydantic/LangGraph 弃用警告与此前一致。

| 范围 | 个数 | PostgreSQL 实测结果 |
|---|---:|---|
| Worker 执行、真实 CLI 和失败契约 | 3 | 七节点产出来源、观点、冲突、缺口、章节、图谱和日志。独立 CLI 子进程也完成同一真实图并以 SIGTERM 正常退出。Pipeline 返回成功或失败前，两表仍 running；Worker 才写双表终态。模型、搜索和嵌入替身中的 10 次 NOWAIT 探针都能在外部调用阶段取得 Task 行锁。 |
| AgentLog 和失效回滚 | 5 | 错误 token、过期、Task 被删除、本地停止信号均拒绝 AgentLog。另在批内 flush 已执行后等待数据库租约实际过期，验证该批回滚而之前的日志保留。 |
| 节点写入 | 6 | 对 L1–L6 分别在开始写事务前使租约过期。每项均到达真实保护入口、抛出 LeaseLost，未留下任何该节点写入。L0 图谱只读，其可选进度复用已验证的 emitter。 |
| 往后节点和取消传播 | 5 | L0 结束后使租约过期，L1 主体未进入。L0 外部调用抛 LeaseLost 未触发降级并返回。L2 的 LeaseLost 和父/重复取消均等待兄弟退出，排队来源不发新请求。学术连接器单独取消时兄弟退出且取消向上传播。 |
| 共享图谱 | 1 | 队列 L6 和无 Task 的兼容 L6 并发处理共同来源。两个 sources 的 `times_cited`、两个 canonical claims 的 `report_count` 都为 2，唯一冲突的 `observed_count` 为 2，重复证据边的支持数保持 1。 |
| 兼容路径 | 3 | basic、BYOK deep、chat 各跑真实模式和替身服务，均生成章节与日志，无 Task，最终 WS 完成通知发生在 Report 状态提交后。BYOK deep 读取原请求内凭据。 |

未做外部 SDK 取消、费用影响、真实断网/数据库故障转移、多 Worker 高负载压测或浏览器端交付验收。直接 SQL 仍可级联删除活跃任务。真实 Worker 遇到 Thread/User 级联删除后的完整取消与拒写场景未验证。

### 11.5 阶段 E 验收

使用 Playwright 驱动 Edge、Vite 前端，以及 PostgreSQL 16.16 上的独立 Uvicorn 和 Worker 子进程。LLM、搜索与向量调用保持替代。 [浏览器用例](../../frontend/tests/queue.browser.mjs) · [进程驱动](../../backend/tests/stage_e_browser_harness.py)

| 验收 | 实测 |
|---|---|
| 受理与执行 | HTTP 201 返回 Report #1，数据库 Task #1 同批创建。页面依次显示 Pending、Running 和 Completed。终态两表一致，PostgreSQL 保存 20 条 AgentLog 和 6 个 ReportSection，正文在浏览器可见。 |
| 重启和刷新 | API 进程 15 被强杀后以 36 重新启动，Worker 27 保持运行。页面经历 HTTP 失败和恢复，刷新后从同一 URL 加载原报告，并恢复已提交日志。 |
| WebSocket 不可用与停止轮询 | 浏览器拦截并关闭报告 WebSocket，持久化日志与报告状态仍可通过 HTTP 查询。Completed 后在超过一个正常轮询间隔的观察窗内没有新的进度请求。 |
| T9 尚未独立验证 | WebSocket 持续连接但没有消息，以及切换报告后丢弃旧请求响应。 |
| 执行失败 | 模拟真实图的搜索初始化错误。页面显示 Failed，Report #2 与 Task #2 同步为 failed。 |
| 权限与兼容 | 其他账号的报告、日志与 WebSocket 请求被拒绝，匿名 HTTP 被拒绝。basic、BYOK deep 与 chat 继续完成，浏览器可查看报告，所属账号的 WebSocket 可收到回放日志与完成通知。 |
| 接口回归 | 增加游标与响应字段白名单、所有者及关联资源越权、历史记录归属回退共四个 PostgreSQL 用例。此前重启测试使用有归属的记录和稳定 JWT 继续验证原时序。 |

全量后端回归为 **134 passed**（原有 130 项与新增 4 项），10 条既有依赖弃用警告。前端构建成功，`npm run test:browser` 退出码为 0。

<a name="115-phase-f-project-closeout"></a>

### 11.6 Phase F Project Closeout

Phase F 对 A–E 的交付工作区做只读复验。后端在 Linux Python 3.12.15 容器、PostgreSQL 16.16 和 pgvector 0.8.7 上运行 `python -m pytest -q -p no:cacheprovider`，结果为 **134 passed，10 warnings，96.30 秒**，无失败、无跳过。前端使用 Node 24.18.0 和 Vite 6.4.2 执行 `npm run build -- --outDir <仓库外临时目录>`，构建成功。Edge 158.0.4370.45 与 Playwright 1.65.2 执行 `npm run test:browser`，退出码为 0。

浏览器复验中 API PID 从 15 变为 42，Worker PID 33 保持不变。相同 Report 和 Task 在 API 重启后继续执行并完成，数据库保存了 20 条 AgentLog 和 6 个 ReportSection。也复验了失败状态、刷新恢复、WebSocket 不可用时的 HTTP 查询、终态停止轮询、跨账号访问拒绝和三个旧模式。模型、搜索和向量服务均使用替身。Phase F.1 保留该执行记录，用于文档核验。

## 12. Test Plan

- 维持 Phase 1.1 的原有离线后端测试基线（64 项通过）。继续用 SQLite 做轻量 API 和兼容路径单测，用 PostgreSQL 16 + pgvector 的独立库验证事务、部分索引、真实锁行为与 schema 初始化。新增 PostgreSQL fixture 采用独立 Session，并在每例前后清理本例数据。
- T2 复用 Phase 1.1 的双进程与真实 HTTP 思路。使用 PID、事件屏障和数据库检查确认时序。T3 至 T5 用独立会话和屏障，租约测试可在专用库设置明确的数据库时间戳，避免只靠固定 sleep。T4 的真实进程退出可用短测试租期和有界等待。
- Fake Pipeline 以跨进程可见的计数器记录启动，一次计数对应一次进入执行。成功/失败用例直接断言 Task、Report 和 GET。至少一个 T6 用例经过实际 `run_pipeline` 执行包装，将图执行替换为会抛出受控异常的替身，验证结构化转换和调用方处理。T8 再选取真实写入节点和 emitter，用离线输入覆盖租约失效时的回滚和错误传播，并在审查中逐一核对 §9 的写入点。
- T10 分开验证应用约束和数据库旁路的后果，不将级联外键误测为删除保护。T11 用事件确认子任务正在执行或尚在等待，并验证所有退出后再读取数据库。D 另记录跨报告图谱并发测试结果，区分共享对象的竞争风险与失效租约拒写。
- 所有验收在隔离网络中运行，凭据变量不设真实值，观察 HTTP、数据库行和 Fake 调用计数。加一项断言 Task、用户响应和失败日志不包含注入的测试凭据标记。T9 已完成的隔离浏览器验收见 §11.5。WebSocket 持续连接但无消息，以及切换报告后旧请求才返回的两个场景，留待用受控的 HTTP 和 WebSocket 响应独立验证。

## 13. Risks and Trade-offs

- 已返回 201 的 pending 可跨重启执行。故障落在认领提交后到实际执行前时会失败，租约到期回收需要数据库恢复且至少一个 Worker 在线。
- 阶段写入保护增加 Task 行锁竞争，尤其是并行提取和图谱事务。先验证写事务时长、续租预算和取消路径，再调大并发。跨任务的全局图谱归并和计数争用仍需观察，单 Task 的租约无法保护其他任务。
- 首版兼容路径依然使用进程内回调和旧报告清理。先采用单 API 实例，多个 Worker 可独立扩展。多个 API 实例需要重新处理遗留路径的归属，避免一实例启动时误标另一实例的无 Task 执行。
- 当前额度检查是先读后写，Worker 扩容并不会把它变成原子预留。轮询增加数据库读取流量，浏览器兼容性和高负载未压测。私有报告读取范围按 §10 的所有权规则。
- 直接 SQL、导入和清理脚本仍可绕过 Report 输入与活跃任务删除约束。Worker 可以在下一次租约检查时发现 Task 消失，无法恢复被级联删除的待办。若外部写入无法受控，需在开放队列前复核删除保护和输入快照方案。
- 未采用只在终态检查 token 的设计，因为它无法阻止失效执行继续写观点、章节和全局图谱。未采用全流程长事务，因为它会跨外部调用持锁，也无法解决外部请求计费。

## 14. Implementation Plan

| 阶段 | 预计修改位置 | 依赖和可独立验收结果 | 回滚方式 |
|---|---|---|---|
| **A. Task 模型、数据库约束和初始化** | `backend/db/models.py`、`backend/db/database.py`、`backend/tests/` | 仅依赖 Phase 1.1 的隔离 PostgreSQL。验收 T7 的空库、旧库与重复初始化，以及 T10 的唯一键、外键、级联、状态与租约字段约束。确认旧报告未受影响及原测试通过。 | 回退模型和初始化改动，已建空表可保留。删除表只用于明确可丢弃的测试库。 |
| **B. API 原子入队及启动清理** | `backend/api/routes.py`、`backend/main.py`、`backend/tests/` | 依赖 A。验收 T1、T7 的清理与兼容模式、T10 的删除及编辑接口边界。用数据库确认 201 之后两行同时可见。此阶段只在隔离环境启用入队。 | 停止队列受理。没有活跃队列行时可回退 API。若有活跃行，保留新版启动过滤，先排空或明确终结，再回退，防止旧启动逻辑误标。 |
| **C. Worker 核心与 Fake Pipeline** | 新 `backend/worker.py`、`backend/db/task_queue.py`、`backend/tests/` | 依赖 A、B。只在测试入口注入 Fake，独立完成认领、心跳、过期回收、双表终态和关闭。验收 T2–T5、T6 的失败结果消费、T8 的心跳与回收竞争。也确认正常关闭后没有新认领。 | 停止入队，再停止测试 Worker。对已认领行使用兼容回收逻辑或在专用库结束测试数据。保持 schema 与新版启动过滤，直到无活跃行。 |
| **D. 接入真实 Pipeline 和写入保护** | `backend/pipeline/graph.py`、`backend/agents/base.py`、`backend/agents/layer0_recall.py` 至 `layer6_graph.py` 的入口或写入点、`backend/agents/academic_sources.py`、`backend/worker.py`、`backend/db/task_queue.py`、`backend/tests/` | 依赖 C。接上结构化执行结果、上下文和所有写入保护。验收 T6 的真实执行包装、T8 的节点和日志保护、T10 的丢行路径、T11 的取消传播与排空。用替代外部服务测试真实图路径和兼容适配器，记录共享图谱并发结果。 | 停止队列受理并安全排空或终结活跃任务。回退真实 Pipeline 接线，保留兼容原路径和 schema。C 的 Fake Worker 仅能在隔离测试使用。 |
| **E. 前端轮询、完整集成和回归** | `frontend/src/App.jsx`、`frontend/src/components/Turn.jsx`、`frontend/src/components/RunningStatus.jsx`、`frontend/src/api.js` 及集成测试 | 依赖 D。回归已有后端用例，在隔离环境中检查前端、真实 API 进程、Worker 和数据库。T9 的实测范围与待验证场景见 §11.5。 | 优先保留轮询。若必须回退 UI，先停新队列受理并让活跃任务收敛，再切回只依赖 WebSocket 的界面。保留已落库的状态。 |

A–E 已在隔离环境实施、验证并通过导师验收。托管平台的 API 与 Worker 生产部署仍待验证。
