# S5-SAI-007 会员空间平台 · 招商 AI 异步任务执行器与任务状态查询接口

只需环境变量即可复现的本地实现。全部数据为虚构会员企业与虚构文案，仓库中不含任何真实个人信息、真实企业名称或客户名称。

- 后端：Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16 / Redis + RQ
- 前端契约：TypeScript（`frontend/src/pollSaiTask.ts`），Vitest 单元测试
- 状态机：`queued → running → in_review → completed | failed(REVIEW_REJECTED)`（提供审核决定接口），任意时刻可 `cancelled`
- 实测：pytest **119 passed** —— 其中 **38 项不依赖 PostgreSQL、Redis 与网络**（offline 层，`scripts/offline.sh`），81 项跑在真实 PostgreSQL 16.4 + 真实 Redis 上；vitest **11 passed**；ruff 0 告警 / mypy 0 错误
- 语言：本文档、`docs/api.md`、`docs/reproduce.md` 为中文（交付与验收使用的正文）；韩文原稿作为附录保留在 `docs/README.ko.md`、`docs/api.ko.md`、`docs/reproduce.ko.md`

## 1. 验收标准 → 实现 → 测试

| # | 验收标准 | 实现 | 测试 |
| --- | --- | --- | --- |
| 1 | 同一输入连续入队 3 次只生成 1 个任务，3 次返回的 `task_id` 相同 | `input_hash(task_type, input)`（规范化 JSON → SHA-256）+ `(org_id, created_by, input_hash)` **部分唯一索引**（`deleted_at IS NULL AND status IN ('queued','running','in_review')`）+ savepoint `IntegrityError` 恢复 | `tests/integration/test_enqueue.py::test_three_identical_enqueues_return_the_same_task_id`、`::test_input_key_order_and_spacing_do_not_create_a_second_task`、`tests/integration/test_concurrency.py::test_parallel_identical_enqueues_create_exactly_one_row`（6 线程同时入队）、`tests/integration/test_api.py::test_create_is_idempotent_three_times` |
| 2 | FakeLLM 模拟超时，任务最终为 `failed`、`error_code=TIMEOUT` | `SAI_TASK_DEADLINE_SECONDS`（默认 180）+ `app/deadline.py`（主线程 SIGALRM / 线程 `Future.result(timeout)`）→ `_finalize(status="failed", error_code="TIMEOUT")` | `tests/integration/test_worker.py::test_timeout_marks_task_failed_with_timeout_code`、`::test_deadline_comes_from_environment_config`、`::test_timeout_works_in_thread_mode`、`tests/integration/test_worker_fork.py`（真实 RQ fork worker） |
| 3 | `pollSaiTask` 第 90 次后停止轮询并返回超时结果 | `frontend/src/pollSaiTask.ts`（2 秒间隔、最多 90 次、`仍在处理，可稍后在任务列表查看`） | `frontend/tests/pollSaiTask.test.ts` 11 项（第 90 次、89 次 sleep、真实 2 秒间隔、失败、取消、中断、临时网络错误） |
| 4 | 无权限用户查询他人任务返回 404 | `app/iam.py`（S2-IAM 桩）+ `service.get_visible`：不存在、已软删除、跨租户、他人且 `subject` 不在其范围内一律 **404**（不用 403，避免 id 探测）。仅有查看范围的人调用 cancel/retry 也是同一个 404，变更权只属于入队本人 | `tests/integration/test_api.py::test_other_user_gets_404`、`::test_other_tenant_gets_404`、`::test_subject_scope_grants_read_but_not_control` |

除此之外，需求正文的规则 ①~④ 与前端轮询契约的全部行为也各自有测试固定。另有一条与验收标准 4 配套的规则：同一组织内另一位用户提交**相同输入**时，得到的是他自己的任务（`created=true`、可读），不会拿到别人无权查看的 `task_id`（`tests/integration/test_api.py::test_another_user_in_the_same_org_gets_his_own_task`）。

## 2. 处理流程

```
POST /api/sai/tasks ──▶ service.enqueue ──▶ BEGIN
                                           │  按 (org_id, created_by, input_hash) 查活跃任务 → 命中则原样返回
                                           │  未命中则 INSERT（部分唯一索引是最终防线）
                                           └─ COMMIT
                                                 │
                                                 ▼  queue.push(task_id)  ← RQ（Redis list）
                                      ┌───────────────────────┐
                                      │ RQ worker             │
                                      │ app.worker.execute_task│
                                      └───────────────────────┘
                                                 │ ① 行 FOR UPDATE + 按 org 的 pg_advisory_xact_lock
                                                 │ ② running 数 < SAI_MAX_CONCURRENCY_PER_ORG ?
                                                 │      否则 enqueue_in(2 秒) 后保持 queued
                                                 ▼
                                          running（attempts+1、progress 0）
                                                 │ ③ 调用 handler（LLM 端口 + progress 回调）
                                                 │    超过 180 秒 → SIGALRM → failed/TIMEOUT
                                                 ▼
                                     in_review（progress 100，output_version+1）
```

- 任务行是唯一事实，队列里只放 `task_id`。重复或延迟到达的作业若 `status != queued` 会直接 `skipped`，因此重投是安全的。
- 运行中用户 `cancel` 后，晚到的处理结果不会把状态改回去（`_finalize` 不覆盖非 `running` 的行，测试固定该行为）。

## 3. Redis 队列：选择 RQ 的理由

- 本服务的 worker 与 FastAPI 共用**同一套同步 SQLAlchemy 2 ORM 会话**。RQ 直接接受同步 callable，无需再维护一套 worker 专用的数据库栈；arq 只支持 asyncio，必须另外维护 async 引擎与会话。
- 需求中「每个 org 并发上限，超出排队」可以用**延迟作业**（`enqueue_in`）表达。arq 也有延迟执行，但与同步 ORM 混用时没有收益。
- worker 启动方式：`python -m app.worker`（RQ `Worker`，每个作业 fork 子进程）/ `python -m app.worker --burst`（清空一次后退出）/ `--inline`（`SimpleWorker`，测试与调试）。以 `with_scheduler=True` 启动，以处理延迟作业。

## 4. 并发、超时与重试

| 规则 | 实现 |
| --- | --- |
| 每个 org 并发上限 `SAI_MAX_CONCURRENCY_PER_ORG`（默认 4） | `_claim` 内先 `FOR UPDATE` 锁任务行，再取 `pg_advisory_xact_lock(org)`，统计 `status='running'` 数量。加锁顺序固定（行锁 → org 键），多 worker 不会死锁，且**严格**守住上限。超限时 `enqueue_in(2 秒)` 留在队列中 |
| 单任务 180 秒 | `SAI_TASK_DEADLINE_SECONDS`。RQ 默认 `Worker` **为每个作业 fork 子进程**，作业函数在子进程**主线程**执行，因此用 `SIGALRM/setitimer` **中断**正在进行的调用（不是等它返回），由 `tests/integration/test_worker_fork.py` 用真实 fork worker 验证。作业跑在其他线程的环境（例如在线程中使用 `SimpleWorker`）自动退化为线程超时，只收敛状态并丢弃结果 |
| attempts 上限 3 | `service.retry` 在 `attempts >= 3` 时返回 409 `ATTEMPTS_EXHAUSTED`。成功、失败、取消，每执行一次记 1 次 attempts |
| 取消 | `queued`/`running` 可取消，其余返回 409 `NOT_CANCELLABLE` |
| 重试冲突 | 同一人同一输入仍有活跃任务时重试历史任务，返回 409 `ACTIVE_TASK_EXISTS`（唯一索引冲突转换为领域错误） |

## 5. API

| 方法 | 路径 | 说明 | 状态码 |
| --- | --- | --- | --- |
| POST | `/api/sai/tasks` | 入队（幂等）。`{task_type, subject, input, site_id?}` → `{task_id, created}` | 202 · 401 · 400 · 413 · 422 |
| GET | `/api/sai/tasks/{id}` | `status, progress, error_code, output_version, review_level, attempts, created_at, finished_at` | 200 · 404 |
| POST | `/api/sai/tasks/{id}/retry` | 失败或取消的任务重新入队（最多 3 次），仅入队本人（需求原文为 POST） | 200 · 404 · 409 |
| POST | `/api/sai/tasks/{id}/cancel` | 仅 `queued`/`running` 可取消，仅入队本人（需求原文为 POST） | 200 · 404 · 409 |
| POST | `/api/sai/tasks/{id}/review` | 把 `in_review` 收口为 `completed`（通过）或 `failed`+`REVIEW_REJECTED`（驳回）。审核内容的判定属于其他工单，但 **`in_review` 属于幂等窗口，关闭窗口的状态转移由本工单提供** | 200 · 404 · 409 · 422 |
| GET | `/api/sai/tasks` | 任务列表（本人或权限范围内，`limit`·`offset`） | 200 |
| GET | `/healthz` | 存活检查 + DB `SELECT 1` | 200 |

- 调用者身份来自网关传入的 `X-User-Id`、`X-Org-Id`、`X-Subject-Scopes`，在 `app/iam.py` 解析。缺少 `X-User-Id` → 401；缺少 `X-Org-Id` 或不是 UUID → 400。
- 可见范围：本人发起的任务 + `X-Subject-Scopes` 中包含该 `subject` 的任务。其余一律 **404**。范围只给予**查看**权，变更（cancel、retry、review）仅入队本人可做，范围调用者得到与无权限调用者相同的 404（防止 id 探测）。
- 幂等范围包含发起人：同一组织内两位用户提交相同输入，各自得到自己的任务，互不阻塞，也绝不会把他人 `task_id` 返回给无权查看的人。
- 查询用 GET，retry、cancel 按需求原文用 **POST** `/api/sai/tasks/{id}/retry`、`POST /api/sai/tasks/{id}/cancel`。
- 错误响应恒为 `{"error": {"code", "message"}}`，未预期异常只返回 500 `INTERNAL`，响应中不出现堆栈、路径或驱动报文（`tests/integration/test_api.py::test_unexpected_errors_do_not_leak_internals`）。

## 6. 前端契约

`frontend/src/pollSaiTask.ts`

- 默认间隔 `POLL_INTERVAL_MS = 2000`，上限 `MAX_POLLS = 90`。第 90 次响应仍是进行中时，返回 `{outcome: "timeout", message: "仍在处理，可稍后在任务列表查看"}` 并停止轮询（不再发起第 91 次请求）。
- `in_review`/`completed` → `completed`；`failed` → 带 `error_code` 的 `failed`（缺省 `UNKNOWN`）；`cancelled` → `cancelled`。
- 临时网络错误通过 `onError` 上报后继续轮询（任务在服务端照常执行）。`AbortSignal` 可立即停止。
- 定时器可注入（`sleep`），测试不必真的等 2 秒。

## 7. 数据模型与迁移

`sai_task`、`sai_task_event` 两张业务表，统一包含 `id(UUID)`、`org_id`、`site_id`、`created_at`、`created_by`、`updated_at`、`deleted_at`（软删除）。金额字段不在本工单范围内。

- `sai_task_event` 是审计流水，写入后不再原地修改；但它同样是业务表，因此七个统一字段齐全：`site_id` 随所属任务写入，`updated_at` 初始等于 `created_at`，`deleted_at` 仅在保留期清理时置位。
- `uq_sai_task_active_input`：`(org_id, created_by, input_hash)` 部分唯一索引（仅活跃状态）。窗口就是需求规定的 `queued/running/in_review`；`tests/integration/test_idempotency_window.py` 固定三件事：索引键就是这三列、谓词与 `app/rules.ACTIVE_STATUSES` 完全一致、同一用户的第二条活跃行被数据库拒绝（不同用户可各自持有同一输入）。
- CHECK：`status` 允许值、`progress BETWEEN 0 AND 100`、`attempts >= 0`、`review_level IN ('L1','L2','L3')`。其他索引：`(org_id, status)`、`(org_id, created_by, created_at)`、事件表 `(task_id, created_at)`。
- 结构只走 Alembic 一条路径（没有 `create_all`）：`migrations/versions/0001_sai_task.py` 为初始版本，`0002_audit_columns_and_creator_scope.py` 补齐事件表三列并把幂等索引改为三列（先回填 `site_id`/`updated_at` 再收紧约束）。`alembic check` 为 0 漂移；`tests/integration/test_migrations.py` 还会在独立库中先升级到 `0001`、插入任务与事件，再升级到 head，验证既有数据库可平滑升级（`site_id` 由所属任务回填）。

## 8. 运行与测试

```sh
pip install -r requirements-dev.txt
sh scripts/test.sh        # 启动 PostgreSQL 16 + Redis → alembic upgrade/check → ruff → mypy → pytest
```

CI（已有服务容器的环境）只给 `DATABASE_URL`、`REDIS_URL`，脚本会跳过本地启动：

```sh
export DATABASE_URL="postgresql+psycopg://postgres@127.0.0.1:5432/sai"   # CI: 临时容器，trust 认证
export REDIS_URL="redis://127.0.0.1:6379/0"
sh scripts/test.sh
```

测试按目录分层（`tests/offline/`、`tests/integration/`、`frontend/tests/`），同时带 pytest 标记（`-m offline`）。

| 层 | 验证内容 | 需要 | 命令 |
| --- | --- | --- | --- |
| **offline**（38 项，`tests/offline/`） | **规则层**：幂等判定、org 上限、重试上限、取消优先（内存适配器）、SIGALRM/线程超时机制、身份签名与范围校验 | 仅 Python 3.11+ | `sh scripts/offline.sh`（= `pytest tests/offline` + 确定性演示） |
| **integration**（81 项，`tests/integration/`） | **基础设施层**：PG 部分唯一索引的真实并发拦截、真实 Redis + RQ（fork worker）下的 SIGALRM 超时、迁移（含 0001→head 升级路径）、HTTP API | PostgreSQL 16、Redis 6+ | `sh scripts/test.sh` |
| **frontend**（11 项，`frontend/tests/`） | `pollSaiTask` 的 90 次上限、2 秒间隔、中断 | Node 20+ | `cd frontend && npm ci && npm test` |

不依赖基础设施的确定性演示（用同一份 `app/rules.py` 决策函数驱动内存适配器）：该层**完全不使用数据库**（任务存在 dict 里）。验收标准 1 的 PostgreSQL 部分唯一索引并发拦截、验收标准 2 的 fork worker SIGALRM，只在 **integration 层**证明；迁移测试也在该层对同一个 PostgreSQL 16 实例创建并删除临时库（`sai_migration_check`、`sai_migration_upgrade_path`），不依赖 offline 层或隐藏的数据库：

```sh
python scripts/offline_demo.py     # 17/17 checks passed（约 0.05s，无需 PostgreSQL/Redis）
```

前端：

```sh
cd frontend && npm ci && npm test        # vitest run（11 tests）
cd frontend && npx tsc --noEmit
```

实测原始输出见 `docs/test-results.txt`，复现步骤见 `docs/reproduce.md`。

## 9. 数据与安全

- 只使用虚构数据：测试夹具中的会员企业名形如 `虚构会员企业甲`，仓库中不存在真实个人信息、联系方式、邮箱或客户名称（`tests/integration/test_privacy.py` 用正则扫描全仓库）。
- 凭证只从环境变量读取，仓库中**没有任何** DSN 或口令（`app/config.py` 不设默认值，缺失即启动失败）。本地启动脚本每次生成**随机口令**，只写入 git-ignore 的 `.pgdata/dsn`；CI 每次运行注入不同值（`${{ github.run_id }}`）并真实走 SCRAM 认证，仓库与 Actions secrets 都没有固定密文。
- 身份头不被盲信：`X-Subject-Scopes` 只允许 `[a-z0-9_-]{1,32}` 标签、最多 20 个（否则 400 `INVALID_SCOPES`，JSON、路径、通配符、换行都进不来），`Principal` 是 frozen dataclass，不与请求体合并。
- 应用代码没有任何对外发送数据的 SDK/HTTP 客户端（除 PostgreSQL、Redis 外无外部通信，同一测试连 import 一并检查）。
- 本工单没有文件上传，因而不存在 SSRF 或路径穿越面；输入大小由 `SAI_MAX_INPUT_BYTES`（默认 64KiB）限制（413）。
- 所有查询按 `org_id` 约束，跨租户、跨用户访问统一 404。
- 日志与响应不保存提示词原文或模型响应全文，任务结果只截取 4,000 字符写入 `message`。

### Redis 中存放什么（队列层的暴露面）

- 队列中**只有 `task_id` 字符串**（`test_job_carries_only_the_task_id` 直接检查 RQ 作业参数）。输入 payload、模型输出、个人信息不进 Redis，只存在于 PostgreSQL 的 `sai_task` 行中，并且所有查询按 `org_id` 约束。因此同机其他消费方读到队列也看不到任务内容。
- 运维假设：专用 Redis 实例（或专用 DB 编号）、最小权限用户（`ACL SETUSER sai on >… ~sai:* +@read +@write +@list +@script`）、不对外暴露、必要时使用 `rediss://`（TLS）。`REDIS_URL` 中带凭证的方式直接支持。
- RQ 使用的键只出现在 `sai:` 队列名下，worker 只消费该队列。

## 10. 对接点（依赖其他工单）

| 依赖 | 当前 | 替换方式 |
| --- | --- | --- |
| S2-IAM（身份、角色、数据范围） | `app/iam.py::from_headers`。设置 `SAI_GATEWAY_HMAC_SECRET` 后**验证**网关签名的 principal（`X-Principal-Ts` + `X-Principal-Signature` = HMAC-SHA256 of `user|org|scopes|ts`，允许时钟偏差默认 300 秒）。未设置密钥时**拒绝启动**；联调用的未签名头桩仅在显式设置 `SAI_ALLOW_UNSIGNED_PRINCIPAL=true` 时可用（无默认值） | 把网关 principal 转成 `Principal` 注入；其余代码不直接读头 |
| LLM 网关 | `app/llm.py::FakeLLM`（离线、确定性） | 实现 `LLMClient` 内部网关调用（保持 HTTP 端口，不新增 SDK） |
| 任务类型 | `app/handlers.py::HANDLERS` 三种（`invite_draft`、`company_brief`、`match_suggest`） | 注册即可获得 `task_type` 校验、分发与进度 |
| 前端查询 API | `pollSaiTask(taskId, fetchTask)` | 只需注入调用 `GET /api/sai/tasks/{id}` 的 `fetchTask` |

## 11. 范围外与已知限制

- 审核**内容**的判定界面与通知属于其他工单。但 `in_review` 处于幂等窗口内，若窗口永不关闭，同一输入就再也无法提交；因此只由本工单提供关闭窗口的状态转移（`POST /api/sai/tasks/{id}/review`：通过 → `completed`，驳回 → `failed` + `REVIEW_REJECTED` 后可重试）。
- worker 找不到 `task_type`（注册表已移除该类型）时，把任务收口为 `failed`/`UNKNOWN_TASK_TYPE`。
- 入队提交与 Redis push 之间若 Redis 宕机，行会停在 `queued` 而 push 丢失（生产需周期性重推扫描，不在本工单范围）。
- worker 使用 RQ 默认行为（每作业 fork）。扩展到多主机时，按 org 上限靠 advisory lock 仍然成立；超限重投是固定 2 秒延迟，低吞吐时段启动会稍晚（可用 `SAI_REQUEUE_DELAY_SECONDS` 调整）。
- 本工单不使用 pgvector（无嵌入与相似度检索），迁移不安装任何扩展。
- 认证是网关头（或网关签名）桩，S2-IAM 在集成阶段替换。

## 12. 目录结构

```
app/
  main.py       HTTP 端点与错误响应
  service.py    幂等入队 / 重试 / 取消 / 可见范围
  worker.py     RQ 作业函数（认领、超时、进度、收口）、CLI
  deadline.py   SIGALRM 与线程超时
  queueing.py   RQ 适配器 + 测试用内存队列
  handlers.py   按 task_type 的处理函数 3 种
  llm.py        LLM 端口与 FakeLLM
  iam.py        S2-IAM 桩（Principal）
  models.py     sai_task / sai_task_event
  config.py     环境变量单一来源
  rules.py      队列决策（幂等、上限、重试、取消优先）纯函数
  offline_flow.py  无基础设施的内存流程（演示与 offline 测试使用）
migrations/     Alembic（0001_sai_task、0002_event_columns）
frontend/       pollSaiTask.ts + Vitest
tests/offline/  规则、超时、身份、离线流程（38）
tests/integration/  API、worker（含 fork RQ）、入队、并发、RQ、迁移、数据安全、幂等窗口、审核决定（81）
docs/           api.md、reproduce.md、test-results.txt、http-smoke.txt（韩文附录 *.ko.md）
scripts/        pg_start/pg_stop/redis_start/redis_stop/test/offline/smoke/versions/frontend_test
```

## 13. 本次返修（rework 1）

| 评审缺陷 | 修改 | 证据 |
| --- | --- | --- |
| [major] 业务表统一七列 | `sai_task_event` 增加 `site_id`、`updated_at`、`deleted_at`（模型 `app/models.py`，迁移 `0002_event_columns`），既有行按所属任务回填 `site_id`、`updated_at = created_at` | `tests/integration/test_migrations.py::test_upgrading_an_existing_0001_database_backfills_the_event_rows`、`tests/integration/test_enqueue.py::test_audit_rows_carry_the_unified_columns` |
| [minor] README 与文档语言 | `README.md`、`docs/api.md`、`docs/reproduce.md` 改为中文正文，韩文原稿移至 `docs/*.ko.md` 附录 | `tests/integration/test_privacy.py::test_documents_are_written_in_chinese` |
| [minor] 只能查询自己发起或有权查看其主体的任务 | 幂等查找与部分唯一索引改为 `(org_id, created_by, input_hash)`；同一组织内他人提交相同输入会新建自己的任务 | `tests/integration/test_idempotency_window.py::test_index_key_is_organisation_creator_and_input`、`::test_a_second_user_in_the_same_org_may_hold_the_same_input`、`tests/integration/test_api.py::test_another_user_in_the_same_org_gets_his_own_task`、`tests/integration/test_enqueue.py::test_another_user_in_the_same_org_gets_his_own_task` |
