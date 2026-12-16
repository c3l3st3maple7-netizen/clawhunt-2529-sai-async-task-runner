# API 契约

统一错误格式：

```json
{"error": {"code": "NOT_FOUND", "message": "task not found"}}
```

## 认证头（S2-IAM 桩）

| 头 | 必填 | 含义 |
| --- | --- | --- |
| `X-User-Id` | 是 | 调用者。缺失返回 401 `UNAUTHENTICATED` |
| `X-Org-Id` | 是 | 租户 UUID。缺失返回 400 `ORG_REQUIRED`，格式错误返回 400 `ORG_INVALID` |
| `X-Subject-Scopes` | 否 | 可查看的 `subject` 列表（逗号分隔，每个标签 `[a-z0-9_-]{1,32}`，最多 20 个），例如 `invite,company`。格式不符返回 400 `INVALID_SCOPES` |
| `X-Principal-Ts` | 签名模式下必填 | 网关签名的 Unix 秒级时间戳（允许偏差默认 300 秒） |
| `X-Principal-Signature` | 签名模式下必填 | `hex(HMAC-SHA256(SAI_GATEWAY_HMAC_SECRET, "user|org|scopes|ts"))` |

未配置 `SAI_GATEWAY_HMAC_SECRET` 的环境默认**拒绝请求**（503 `PRINCIPAL_UNVERIFIED`）且启动失败。S2-IAM 对接前的桩模式只在显式设置 `SAI_ALLOW_UNSIGNED_PRINCIPAL=true` 时生效。需要签名的环境中，缺失、过期、伪造签名分别是 401（`SIGNATURE_REQUIRED` / `SIGNATURE_STALE` / `SIGNATURE_INVALID`）。这是让直接调用方无法只靠请求头伪造自身身份的边界。

## POST /api/sai/tasks

```json
{"task_type": "invite_draft", "subject": "invite",
 "input": {"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"}}
```

- 202 `{"task_id": "…", "created": true}`
- 同一组织、同一调用者、相同 `task_type` 与相同 `input`（键顺序无关），且已有任务处于 `queued`/`running`/`in_review` 时，返回**原有 `task_id`** 且 `created: false`，不再入队新作业。
- 同一组织内的**另一位**用户提交相同输入时，会创建他自己的任务（`created: true`）：幂等键包含发起人，否则调用者会拿到一个自己无权查看的 `task_id`，随后 GET 只会得到 404，他自己的提交永远查不到结果。
- 422 `UNKNOWN_TASK_TYPE`（未注册的 `task_type`）、413 `INPUT_TOO_LARGE`（超过默认 64KiB）。
- `site_id` 可选，省略时为 `null`；写入任务行，并随之记入审计事件行。

## GET /api/sai/tasks/{id}

```json
{"id": "…", "task_type": "invite_draft", "subject": "invite",
 "status": "running", "progress": 65, "error_code": null,
 "output_version": null, "review_level": "L1", "attempts": 1,
 "created_at": "2026-12-11T01:20:00+00:00", "finished_at": null}
```

- `progress` 为 0–100，由处理函数按阶段更新。
- `error_code`：`TIMEOUT`、`INVALID_INPUT`、`HANDLER_ERROR`、`UNKNOWN_TASK_TYPE` 等；正常为 `null`。
- `output_version`：每次完成（进入 `in_review`）加 1，重跑累加。
- 他人、其他租户、已删除的任务一律 404。

## POST /api/sai/tasks/{id}/retry

- 仅入队本人（仅有查看范围的人得到与无权限调用者相同的 404）。仅 `failed`/`cancelled` 可重试（否则 409 `NOT_RETRYABLE`），且 `attempts < 3`（否则 409 `ATTEMPTS_EXHAUSTED`）。
- 200，响应体为最新任务状态（`status: "queued"`、`error_code: null`）。
- 同一人同一输入另有活跃任务时返回 409 `ACTIVE_TASK_EXISTS`。

## POST /api/sai/tasks/{id}/cancel

- 仅入队本人（范围查看者也是 404）。仅 `queued`/`running` 可取消（否则 409 `NOT_CANCELLABLE`）。200，响应体为最新状态。
- 查询用 GET，retry、cancel 按需求原文用 POST。
- 已在运行的处理函数晚到结束，也不会把状态改回去。

## POST /api/sai/tasks/{id}/review

`{"decision": "approve" | "reject", "note": "..."}` —— 用于关闭 `in_review` 任务的转移。

- `approve` → `completed`；`reject` → `failed` + `error_code=REVIEW_REJECTED`（可重试）
- 非 `in_review` 返回 409 `NOT_IN_REVIEW`，`decision` 不是允许值返回 422
- 仅入队本人可调用（其他人 404）
- 审核**内容**的界面与规则属于其他工单，本端点只负责「关闭窗口」的状态转移 —— 因为 `in_review` 属于需求规定的幂等窗口。

## GET /api/sai/tasks?limit=20&offset=0

只返回本人发起或 `X-Subject-Scopes` 允许查看的任务，按创建时间倒序。`limit` 范围 1–100。

## GET /healthz

`{"status": "ok", "version": "1.0.0"}` —— 内部执行 `SELECT 1`，同时确认数据库连接。

## 前端用法示例

```ts
import { pollSaiTask } from "./pollSaiTask";

const result = await pollSaiTask(taskId, (id) =>
  fetch(`/api/sai/tasks/${id}`, { headers }).then((r) => r.json()),
  { onProgress: (task) => setProgress(task.progress) },
);

if (result.outcome === "timeout") toast(result.message);      // 仍在处理，可稍后在任务列表查看
if (result.outcome === "failed")  toast(`失败：${result.error_code}`);
```
