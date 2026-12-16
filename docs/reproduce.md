# 复现步骤（评审可自行验证的顺序）

共四个层次。**先做第 1 层（offline）** 就能验证验收标准的核心规则与超时机制 —— 不需要 PostgreSQL、Redis 或网络；随后是真实基础设施，最后是真实 HTTP 服务器。

| 层 | 命令 | 需要什么 | 验证内容 |
| --- | --- | --- | --- |
| 1. offline | `sh scripts/offline.sh`（`tests/offline/`） | Python 3.11+ | 幂等入队、并发上限、重试上限、取消优先、超时、身份签名、幂等键含发起人 |
| 2. 模型桩 | `SAI_TASK_DEADLINE_SECONDS=0.05 pytest tests/integration/test_worker.py` | PostgreSQL | 真实数据库中超时的收口 |
| 3. 真实基础设施 | `sh scripts/test.sh`（`tests/integration/`） | PostgreSQL 16 + Redis | 迁移（含 0001→head 升级路径）、RQ worker、并发锁、HTTP API |
| 4. 真实 HTTP | `sh scripts/smoke.sh` | uvicorn | 入队→worker→查询→404/409 往返 |

## 0. 准备

```sh
pip install -r requirements-dev.txt        # 运行时 + pytest/ruff/mypy，版本固定
cd frontend && npm ci && cd ..             # Vitest
```

## 1. offline 层 —— 不碰数据库与网络

```sh
sh scripts/offline.sh
```

包含两部分：

1. `python -m pytest tests/offline -q` —— `app/rules.py` 中的纯决策函数（输入哈希、活跃窗口、org 上限、重试上限、取消优先）、`app/deadline.py` 的 SIGALRM 与线程超时、`app/iam.py` 的签名与范围校验，以及 `app/offline_flow.py`（内存流程）用同一批决策函数复现入队→执行→超时→重试→上限。
2. `python scripts/offline_demo.py` —— 把同样流程输出成人可读的表格（约 0.05 秒，17/17 PASS）。

这一层**完全不使用数据库**（内存 dict）。它证明的范围是**规则与机制**：幂等判定、上限、重试与取消规则、SIGALRM 与线程超时、签名校验、以及幂等键包含发起人（同组织另一位用户得到自己的任务）。验收标准 1 的 PostgreSQL 部分唯一索引是否真的拦截并发插入、验收标准 2 的 SIGALRM 是否真的在 RQ fork 子进程中生效，**只有在第 3 层（tests/integration）才能证明**。该层的迁移测试在同一个 PostgreSQL 16 实例上创建并删除临时库（`sai_migration_check`、`sai_migration_upgrade_path`），与 offline 层无关。

`app/offline_flow.py` 不复制规则，而是直接调用 `app/rules.py`；PostgreSQL 适配器（service/worker）调用同一批函数，所以 offline 层通过的规则就是生产路径执行的规则。

前端（同一层，需要 Node）：

```sh
cd frontend && npx vitest run && npx tsc --noEmit
```

## 1.5. 只验证超时机制（离线）

```sh
python -m pytest tests/offline/test_deadline.py -q   # 7 passed，不需要 DB/Redis/网络
```

验证 SIGALRM 与线程两条路径真的**中断**调用、预算内的调用原样返回、其他异常不会被吞掉。

## 1.6. 离线验证身份边界

```sh
python -m pytest tests/offline/test_iam.py -q     # 19 passed，不需要 DB/Redis
```

设置 `SAI_GATEWAY_HMAC_SECRET` 后只有网关签名的 principal 能通过。分别检查签名正确、缺失、伪造、时钟偏差超限，以及 `X-Subject-Scopes` 的格式（标签规则、数量、重复）。以签名模式启动：

```sh
export SAI_GATEWAY_HMAC_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m uvicorn app.main:app --port 8099
# 调用方需同时发送 ts 与 signature = hex(HMAC-SHA256(secret, "user|org|scopes|ts"))
```

## 2. 模型桩层 —— 需要数据库，不需要 LLM

`FakeLLM` 是默认实现，没有外部模型调用。超时实验不需要改代码，只改环境变量：

```sh
export SAI_FAKE_LLM_DELAY_SECONDS=5     # 模拟模型耗时 5 秒
export SAI_TASK_DEADLINE_SECONDS=0.05   # 只在测试配置中缩短时限
python -m pytest tests/integration/test_worker.py -q
```

断言结果为 `failed` + `error_code=TIMEOUT`、`attempts=1`，并记录 `finished_at`。

## 3. 真实基础设施层 —— 真实 PostgreSQL 16 + 真实 Redis（integration 81 项）

```sh
sh scripts/test.sh
```

脚本依次执行：

1. `scripts/pg_start.sh` —— 在 `127.0.0.1:55432` 以 TCP + SCRAM 启动 PostgreSQL 16 集群，并把 DSN 写入 `.pgdata/dsn`（没有 `pg_ctl` 时用 `PG_BIN` 指定）。
2. `scripts/redis_start.sh` —— 在 `127.0.0.1:55579` 启动 Redis（6.2+），把 URL 写入 `.redis-data/dsn`。
3. `alembic upgrade head` → `alembic check`（0 漂移）。
4. `ruff check` → `mypy` → `pytest`。
5. 结束时关闭两个服务。

CI（GitHub Actions）中服务容器已就绪，只需给出 `DATABASE_URL`、`REDIS_URL`，脚本会跳过第 1、2 步。

## 4. 真实 HTTP 验证（不是 ASGI 测试客户端）

```sh
sh scripts/smoke.sh
```

内部启动 `uvicorn app.main:app`，用 `curl` 完成入队 → 查询 → 重试 → 取消 → 404，然后关闭服务器。输出原文保留在 `docs/http-smoke.txt`。

手工调用：

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8099 &
curl -s -X POST http://127.0.0.1:8099/api/sai/tasks \
  -H 'Content-Type: application/json' -H 'X-User-Id: kim' -H 'X-Org-Id: 00000000-0000-0000-0000-000000000001' \
  -d '{"task_type":"invite_draft","subject":"invite","input":{"company":"虚构会员企业甲","instruction":"写一封招商邀请函"}}'
```

同一请求发送三次，`task_id` 相同，`created` 只有第一次为 `true`（验收标准 1）。把 `X-User-Id` 换成另一个人再发同一请求，会得到他自己的 `task_id`（`created: true`），而查询前一个人的 id 返回 404。

## 5. 启动 worker

```sh
python -m app.worker            # 常驻 worker（RQ Worker，每个作业 fork）
python -m app.worker --burst    # 清空队列后退出（批处理与巡检）
python -m app.worker --inline   # 在同一进程内执行（调试）
```

## 6. 单独跑迁移

```sh
python -m alembic upgrade head
python -m alembic check          # 必须输出 "No new upgrade operations detected"
python -m alembic downgrade base # 回滚
```

既有数据库（已执行过 `0001_sai_task`）升级时，`0002_audit_columns_and_creator_scope` 会补齐 `sai_task_event` 的三列并把幂等索引改为 `(org_id, created_by, input_hash)`；审计行的 `site_id` 由所属任务回填、`updated_at` 取 `created_at`。`tests/integration/test_migrations.py` 用独立临时库复现这条升级路径。
