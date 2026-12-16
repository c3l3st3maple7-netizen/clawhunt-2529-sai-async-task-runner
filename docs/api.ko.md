> 부록: 한국어판 (원문 보관용). 본문·검수 기준 문서는 중국어판 `docs/api.md` 입니다.

# API 계약

공통 오류 형식:

```json
{"error": {"code": "NOT_FOUND", "message": "task not found"}}
```

## 인증 헤더 (S2-IAM 스텁)

| 헤더 | 필수 | 의미 |
| --- | --- | --- |
| `X-User-Id` | 예 | 호출자. 없으면 401 `UNAUTHENTICATED` |
| `X-Org-Id` | 예 | 테넌트 UUID. 없으면 400 `ORG_REQUIRED`, 형식 오류면 400 `ORG_INVALID` |
| `X-Subject-Scopes` | 아니오 | 열람 가능한 `subject` 목록(쉼표 구분, 라벨당 `[a-z0-9_-]{1,32}`, 최대 20개). 예: `invite,company`. 형식 위반은 400 `INVALID_SCOPES` |
| `X-Principal-Ts` | 서명 모드에서 필수 | 게이트웨이가 서명한 unix 초 단위 시각(허용 시차 기본 300초) |
| `X-Principal-Signature` | 서명 모드에서 필수 | `hex(HMAC-SHA256(SAI_GATEWAY_HMAC_SECRET, "user|org|scopes|ts"))` |

`SAI_GATEWAY_HMAC_SECRET`이 없는 환경은 기본적으로 **요청을 거부**합니다(503 `PRINCIPAL_UNVERIFIED`)와
기동 자체도 실패합니다. S2-IAM 연동 전 스텁 모드는 `SAI_ALLOW_UNSIGNED_PRINCIPAL=true`를 명시한 경우에만 켜집니다. 서명이 필요한 환경에서는 누락·만료·위조 서명 모두 401(`SIGNATURE_REQUIRED` /
`SIGNATURE_STALE` / `SIGNATURE_INVALID`)입니다. 직접 호출할 수 있는 클라이언트가 헤더만으로 자기 신원을
만들 수 없게 하는 경계입니다.

## POST /api/sai/tasks

```json
{"task_type": "invite_draft", "subject": "invite",
 "input": {"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"}}
```

- 202 `{"task_id": "…", "created": true}`
- 같은 org + 같은 `task_type` + 같은 `input`(키 순서 무관)이고 기존 작업이 `queued`/`running`/`in_review`면
  **기존 `task_id`**를 `created: false`로 돌려주고 새 잡을 넣지 않습니다.
- 422 `UNKNOWN_TASK_TYPE`(등록되지 않은 `task_type`), 413 `INPUT_TOO_LARGE`(기본 64KiB 초과).
- `site_id`는 선택. 비워 두면 `null`.

## GET /api/sai/tasks/{id}

```json
{"id": "…", "task_type": "invite_draft", "subject": "invite",
 "status": "running", "progress": 65, "error_code": null,
 "output_version": null, "review_level": "L1", "attempts": 1,
 "created_at": "2026-12-11T01:20:00+00:00", "finished_at": null}
```

- `progress`는 0–100, 핸들러가 단계별로 갱신합니다.
- `error_code`: `TIMEOUT`, `INVALID_INPUT`, `HANDLER_ERROR`, `UNKNOWN_TASK_TYPE` 등. 정상이면 `null`.
- `output_version`: 완료(`in_review`) 때 1씩 증가, 재실행 시 누적.
- 타 사용자·타 org·삭제된 작업은 모두 404.

## POST /api/sai/tasks/{id}/retry

- 인큐한 본인만(열람 범위만 있는 호출자에게도 무권한 호출자와 같은 404). `failed`/`cancelled`만 가능(아니면 409 `NOT_RETRYABLE`),
  `attempts < 3`(아니면 409 `ATTEMPTS_EXHAUSTED`).
- 200, 본문은 최신 작업 상태(`status: "queued"`, `error_code: null`).
- 같은 입력의 다른 활성 작업이 있으면 409 `ACTIVE_TASK_EXISTS`.

## POST /api/sai/tasks/{id}/cancel

- 인큐한 본인만(범위 열람자에게도 404). `queued`/`running`만 가능(아니면 409 `NOT_CANCELLABLE`). 200, 본문은 최신 상태.
- 조회는 GET, retry·cancel은 요구사항 문면대로 POST입니다.
- 이미 실행 중이던 핸들러가 늦게 끝나도 상태를 되돌리지 않습니다.

## POST /api/sai/tasks/{id}/review

`{"decision": "approve" | "reject", "note": "..."}` — `in_review` 작업을 닫는 전이입니다.

- `approve` → `completed`, `reject` → `failed` + `error_code=REVIEW_REJECTED`(재시도 가능)
- `in_review`가 아니면 409 `NOT_IN_REVIEW`, decision 값이 다르면 422
- 인큐한 본인만 호출할 수 있습니다(그 외 404).
- 검수 **내용**을 판정하는 화면·규칙은 다른 단위이며, 이 엔드포인트는 "창을 닫는" 상태 전이만 담당합니다.

## GET /api/sai/tasks?limit=20&offset=0

본인이 만들었거나 `X-Subject-Scopes`로 열람 가능한 작업만, 최신순. `limit` 1–100.

## GET /healthz

`{"status": "ok", "version": "1.0.0"}` — 내부에서 `SELECT 1`을 실행해 DB 연결까지 확인합니다.

## 프론트엔드 사용 예

```ts
import { pollSaiTask } from "./pollSaiTask";

const result = await pollSaiTask(taskId, (id) =>
  fetch(`/api/sai/tasks/${id}`, { headers }).then((r) => r.json()),
  { onProgress: (task) => setProgress(task.progress) },
);

if (result.outcome === "timeout") toast(result.message);      // 仍在处理，可稍后在任务列表查看
if (result.outcome === "failed")  toast(`실패: ${result.error_code}`);
```
