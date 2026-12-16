> 부록: 한국어판 (원문 보관용). 본문·검수 기준 문서는 중국어판 `README.md` / `docs/api.md` / `docs/reproduce.md` 입니다.

# S5-SAI-007 会员空间平台 · 招商 AI 异步任务执行器与任务状态查询接口

환경설정(env)만으로 재현되는 로컬 구현입니다. 실제 고객 데이터·고객사명·실제 개인정보는 포함하지 않으며,
모든 예시 값은 가상의 회원사·문안입니다.

- 백엔드: Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16 / Redis + RQ
- 프론트엔드 계약: TypeScript(`frontend/src/pollSaiTask.ts`), Vitest 단위 테스트
- 상태 머신: `queued → running → in_review → completed | failed(REVIEW_REJECTED)` (검토 결정 API 제공), 언제든 `cancelled`
- 실측: pytest **111 passed** — 그중 **37건은 PostgreSQL·Redis·네트워크 없이** 도는 offline 계층(`scripts/offline.sh`), 74건은 실 PostgreSQL 16.4 + 실 Redis 통합 계층. vitest **11 passed**, ruff 0 / mypy 0

## 1. 인수 기준 → 구현 → 테스트 매핑

| # | 인수 기준 | 구현 | 테스트 |
| --- | --- | --- | --- |
| 1 | 같은 입력을 3회 연속 인큐해도 `task_id` 1개 | `input_hash(task_type, input)`(정규화 JSON → SHA-256) + `(org_id, input_hash)` **부분 유니크 인덱스**(`deleted_at IS NULL AND status IN ('queued','running','in_review')`) + savepoint `IntegrityError` 복구 | `tests/integration/test_enqueue.py::test_three_identical_enqueues_return_the_same_task_id`, `::test_input_key_order_and_spacing_do_not_create_a_second_task`, `tests/integration/test_concurrency.py::test_parallel_identical_enqueues_create_exactly_one_row`(6스레드 동시 인큐), `tests/integration/test_api.py::test_create_is_idempotent_three_times` |
| 2 | FakeLLM 타임아웃 시 `failed` + `error_code=TIMEOUT` | `SAI_TASK_DEADLINE_SECONDS`(기본 180) + `app/deadline.py`(메인스레드 SIGALRM / 스레드 `Future.result(timeout)`) → `_finalize(status="failed", error_code="TIMEOUT")` | `tests/integration/test_worker.py::test_timeout_marks_task_failed_with_timeout_code`, `::test_deadline_comes_from_environment_config`, `::test_timeout_works_in_thread_mode` |
| 3 | `pollSaiTask` 90회 후 폴링 중단·타임아웃 결과 | `frontend/src/pollSaiTask.ts`(2초 간격, 최대 90, `仍在处理，可稍后在任务列表查看`) | `frontend/tests/pollSaiTask.test.ts` 11건(90회·89회 sleep, 실제 2초 간격, 실패·취소·중단·일시오류) |
| 4 | 권한 없는 사용자가 타인 작업 조회 시 404 | `app/iam.py`(S2-IAM 스텁) + `service.get_visible`: 타 org·타 사용자·삭제된 작업 모두 **404**(403 아님, id 추측 차단). 열람 권한만 있는 사용자가 cancel/retry 하면 404(변경 권한은 인큐한 본인만, 응답으로 존재 여부를 흘리지 않음) | `tests/integration/test_api.py::test_other_user_gets_404`, `::test_other_tenant_gets_404`, `::test_subject_scope_grants_read_but_not_control` |

추가로 스펙 본문의 규칙(①~④)과 프론트 폴링 계약 전체를 각각 테스트로 고정했습니다.

## 2. 처리 흐름

```
POST /api/sai/tasks ──▶ service.enqueue ──▶ BEGIN
                                           │  input_hash로 활성 작업 조회 → 있으면 그대로 반환
                                           │  없으면 INSERT (부분 유니크 인덱스가 최종 방어선)
                                           └─ COMMIT
                                                 │
                                                 ▼  queue.push(task_id)  ← RQ (Redis list)
                                      ┌───────────────────────┐
                                      │ RQ worker             │
                                      │ app.worker.execute_task│
                                      └───────────────────────┘
                                                 │ ① row FOR UPDATE + org별 pg_advisory_xact_lock
                                                 │ ② running 수 < SAI_MAX_CONCURRENCY_PER_ORG ?
                                                 │      아니면 enqueue_in(2초) 후 queued 유지
                                                 ▼
                                          running (attempts+1, progress 0)
                                                 │ ③ handler 실행 (LLM 포트 + progress 콜백)
                                                 │    180초 초과 → SIGALRM → failed/TIMEOUT
                                                 ▼
                                     in_review (progress 100, output_version+1)
```

- 작업 행이 유일한 진실이고 큐에는 `task_id`만 담깁니다. 중복·지연 잡이 와도 `status != queued`면 `skipped`로 끝나므로
  재전달이 안전합니다.
- 실행 중 사용자가 `cancel`하면 늦게 끝난 핸들러 결과가 상태를 되돌리지 않습니다(`_finalize`가 `running`이 아닌 행을 덮어쓰지 않음, 테스트로 고정).

## 3. Redis 큐: RQ를 고른 이유

- 이 서비스의 워커는 FastAPI와 **같은 동기 SQLAlchemy 2 ORM 세션**을 씁니다. RQ는 동기 callable을 그대로 받으므로
  워커용 DB 스택을 하나 더 만들 필요가 없습니다. arq는 asyncio 전용이라 async 엔진·세션을 별도로 유지해야 합니다.
- 스펙의 "org 동시성 상한 초과 시 대기"를 **지연 잡**(`enqueue_in`)으로 표현할 수 있습니다. arq에도 지연 실행은 있지만
  동기 ORM과 섞을 때의 이점이 없습니다.
- 워커 기동: `python -m app.worker`(RQ `Worker`, 잡마다 fork) / `python -m app.worker --burst`(한 번 비우고 종료) /
  `--inline`(`SimpleWorker`, 테스트·디버깅). 지연 잡을 처리하도록 `with_scheduler=True`로 뜹니다.

## 4. 동시성·타임아웃·재시도

| 규칙 | 구현 |
| --- | --- |
| org별 동시 실행 상한 `SAI_MAX_CONCURRENCY_PER_ORG`(기본 4) | `_claim`에서 작업 행 `FOR UPDATE` → `pg_advisory_xact_lock(org)` → `status='running'` 개수 확인. 락 순서를 고정해 교착 없이 **정확히** 상한을 지킴. 초과 시 `enqueue_in(2초)`로 큐에 남김 |
| 단일 작업 180초 | `SAI_TASK_DEADLINE_SECONDS`. RQ 기본 `Worker`는 **잡마다 자식 프로세스로 fork**하고 잡 함수는 그 자식의 **메인 스레드**에서 돌기 때문에 `SIGALRM/setitimer`로 진행 중인 호출을 **중단**시킵니다(끝날 때까지 기다리지 않음, `tests/integration/test_worker_fork.py`가 실제 포크 워커로 검증). 잡이 다른 스레드에서 도는 환경(예: `SimpleWorker`를 스레드에서)에서는 자동으로 스레드 타임아웃으로 폴백해 상태만 종결하고 결과를 폐기합니다. |
| attempts 상한 3 | `service.retry`가 `attempts >= 3`이면 409 `ATTEMPTS_EXHAUSTED`. 성공·실패·취소 어느 쪽이든 실행 1회 = attempts 1 |
| 취소 | `queued`/`running`만 409 없이 `cancelled`, 그 외는 409 `NOT_CANCELLABLE` |
| 재시도 충돌 | 같은 입력의 활성 작업이 있는데 과거 작업을 재시도하면 409 `ACTIVE_TASK_EXISTS`(유니크 인덱스 위반을 도메인 오류로 변환) |

## 5. API

| 메서드 | 경로 | 설명 | 상태 코드 |
| --- | --- | --- | --- |
| POST | `/api/sai/tasks` | 인큐(멱등). `{task_type, subject, input, site_id?}` → `{task_id, created}` | 202 · 401 · 400 · 413 · 422 |
| GET | `/api/sai/tasks/{id}` | `status, progress, error_code, output_version, review_level, attempts, created_at, finished_at` | 200 · 404 |
| POST | `/api/sai/tasks/{id}/retry` | 실패·취소 작업 재인큐(최대 3회), 인큐한 본인만 (스펙 문면대로 POST) | 200 · 404 · 409 |
| POST | `/api/sai/tasks/{id}/cancel` | `queued`/`running`만 취소, 인큐한 본인만 (스펙 문면대로 POST) | 200 · 404 · 409 |
| POST | `/api/sai/tasks/{id}/review` | `in_review`를 `completed`(승인) 또는 `failed`+`REVIEW_REJECTED`(반려)로 닫음. 검토 내용 판정은 다른 단위지만, **in_review가 멱등 창에 있으므로 창을 닫는 전이는 이 단위가 제공** | 200 · 404 · 409 · 422 |
| GET | `/api/sai/tasks` | 작업 목록(본인/권한 범위, `limit`·`offset`) | 200 |
| GET | `/healthz` | liveness + DB `SELECT 1` | 200 |

- 호출자 식별은 게이트웨이가 넘기는 `X-User-Id`, `X-Org-Id`, `X-Subject-Scopes` 헤더를 `app/iam.py`에서 해석합니다.
  `X-User-Id` 없으면 401, `X-Org-Id` 없거나 UUID가 아니면 400.
- 열람 범위: 본인이 만든 작업 + `X-Subject-Scopes`에 해당 `subject`가 포함된 작업. 그 밖은 **404**.
  열람은 범위로 허용해도 **변경(cancel·retry)은 인큐한 본인만** 가능하며, 범위만 있는 호출자에게는 다른 무권한 호출자와 같은 **404**를 돌려줍니다(id 탐색 차단).
- 조회는 GET, retry·cancel은 스펙에 적힌 그대로 **POST** `/api/sai/tasks/{id}/retry`, `POST /api/sai/tasks/{id}/cancel` 입니다.
- 오류 응답은 항상 `{"error": {"code", "message"}}`이며, 예상 밖 예외는 500 `INTERNAL`로만 나가고 추적·경로·드라이버
  메시지는 응답에 싣지 않습니다(`tests/integration/test_api.py::test_unexpected_errors_do_not_leak_internals`).

## 6. 프론트엔드 계약

`frontend/src/pollSaiTask.ts`

- 기본 간격 `POLL_INTERVAL_MS = 2000`, 최대 `MAX_POLLS = 90`. 90번째 응답이 아직 진행 중이면
  `{outcome: "timeout", message: "仍在处理，可稍后在任务列表查看"}`을 반환하고 폴링을 멈춥니다(추가 호출 없음).
- `in_review`/`completed` → `completed`, `failed` → `error_code`와 함께 `failed`(없으면 `UNKNOWN`),
  `cancelled` → `cancelled`.
- 일시적 네트워크 오류는 `onError`로 알리고 계속 폴링합니다(작업은 서버에서 계속 돕니다). `AbortSignal`로 즉시 중단 가능.
- 타이머를 주입(`sleep`)할 수 있어 테스트가 실제 2초를 기다리지 않습니다.

## 7. 데이터 모델·마이그레이션

`sai_task`, `sai_task_event` 두 테이블. 공통 규칙대로 `id(UUID)`, `org_id`, `site_id`, `created_at`, `created_by`,
`updated_at`, `deleted_at`(소프트 삭제)을 갖고, 금액 필드는 이 단위 범위에 없습니다.

- `uq_sai_task_active_input`: `(org_id, input_hash)` 부분 유니크 인덱스(활성 상태에서만). 이 창은 스펙이 정한
  `queued/running/in_review` 그대로이며, 인덱스 술어가 `app/rules.ACTIVE_STATUSES`와 정확히 일치하는지·중복 활성행이
  DB에서 거부되는지·완료된 작업은 다음 인큐를 막지 않는지를 `tests/integration/test_idempotency_window.py`가 고정합니다(상태를 추가하면 CI가 실패).
- CHECK: `status` 허용값, `progress BETWEEN 0 AND 100`, `attempts >= 0`, `review_level IN ('L1','L2','L3')`
- `sai_task_event`는 감사용 append-only 로그라 공통 컬럼 중 `id/org_id/created_at/created_by`만 가집니다(수정·삭제가 없는 테이블).
- 스키마는 **Alembic 단일 경로**로만 만듭니다(`create_all` 없음). `migrations/versions/0001_sai_task.py`가 초기 리비전이며,
  `alembic check`가 모델과 마이그레이션의 드리프트 0을 확인합니다(`tests/integration/test_migrations.py`).

## 8. 실행과 테스트

```sh
pip install -r requirements-dev.txt
sh scripts/test.sh        # PostgreSQL 16 + Redis 기동 → alembic upgrade/check → ruff → mypy → pytest
```

CI(서비스 컨테이너가 이미 있는 환경)에서는 `DATABASE_URL`·`REDIS_URL`만 주고 스크립트가 로컬 기동을 건너뜁니다:

```sh
export DATABASE_URL="postgresql+psycopg://postgres@127.0.0.1:5432/sai"   # CI: ephemeral container, trust auth
export REDIS_URL="redis://127.0.0.1:6379/0"
sh scripts/test.sh
```

테스트는 **디렉터리로 계층이 갈려 있고**(`tests/offline/`, `tests/integration/`, `frontend/tests/`), pytest 마커(`-m offline`)도 함께 붙어 있습니다.

| 계층 | 무엇을 검증 | 필요한 것 | 명령 |
| --- | --- | --- | --- |
| **offline** (37, `tests/offline/`) | **규칙 수준**: 멱등 판정·org 상한·재시도 상한·취소 우선(인메모리 어댑터), SIGALRM/스레드 타임아웃 메커니즘, 신원 서명·스코프 검증 | Python 3.11+ 만 | `sh scripts/offline.sh` (= `pytest tests/offline` + 결정적 데모) |
| **integration** (74, `tests/integration/`) | **인프라 수준**: PG 부분 유니크 인덱스의 실제 동시성 차단, 실제 Redis+RQ(포크 워커)에서의 SIGALRM 타임아웃, 마이그레이션, HTTP API | PostgreSQL 16, Redis 6+ | `sh scripts/test.sh` |
| **frontend** (11, `frontend/tests/`) | `pollSaiTask` 90회 상한·2초 간격·중단 | Node 20+ | `cd frontend && npm ci && npm test` |

인프라 없이 코어 **규칙**을 먼저 확인하는 결정적 데모(같은 `app/rules.py` 결정 함수를 인메모리 어댑터로 구동).
이 계층은 **데이터베이스를 전혀 쓰지 않습니다**(작업은 dict에 담깁니다). AC1의 PostgreSQL 부분 유니크 인덱스 동시성과 AC2의 포크 워커 SIGALRM은
**integration 계층에서만** 증명됩니다 — 마이그레이션 테스트도 그 계층에서 같은 PostgreSQL 16 인스턴스에 scratch DB(`sai_migration_check`)를
만들어 돌리고 끝나면 지우므로, offline 계층이나 별도 숨은 DB에 의존하지 않습니다:

```sh
python scripts/offline_demo.py     # 15/15 checks passed (0.05s, PostgreSQL·Redis 불필요)
```

프론트엔드:

```sh
cd frontend && npm ci && npm test        # vitest run (11 tests)
cd frontend && npx tsc --noEmit
```

실측 결과(원문 출력)는 `docs/test-results.txt`, 재현 절차는 `docs/reproduce.md`에 있습니다.

## 9. 데이터·보안

- 가상 데이터만 사용합니다: 테스트 픽스처의 회원사는 `虚构会员企业甲`처럼 가상임이 드러나는 이름이고, 실제 개인정보·연락처·
  이메일·고객사명은 저장소 어디에도 없습니다(`tests/integration/test_privacy.py`가 정규식으로 검사).
- 자격증명은 환경변수에서만 읽습니다. 저장소에는 DSN·비밀번호가 **하나도** 없습니다
  (`app/config.py`는 기본값 없이 환경변수를 요구하고, 누락되면 기동에 실패합니다).
  로컬 기동 스크립트는 실행할 때마다 **임의 비밀번호를 생성**해 git-ignore된 `.pgdata/dsn`에만 기록하고,
  CI는 워크플로우 실행마다 달라지는 값(`${{ github.run_id }}`)을 서비스 컨테이너 비밀번호로 주입해
  **실제 SCRAM 인증**을 통과시키며, 저장소에도 Actions 시크릿에도 고정 비밀값이 없습니다.
  `tests/integration/test_privacy.py`가 `user:password@` 형태의 DSN과 주요 자격증명 패턴이 저장소에 없는지 검사합니다.
- 신원 헤더는 그대로 믿지 않습니다: `X-Subject-Scopes`는 `[a-z0-9_-]{1,32}` 라벨 최대 20개만 허용하고(그 외 400 `INVALID_SCOPES`,
  JSON·경로·와일드카드·개행 불가), Principal은 frozen dataclass라 요청 데이터와 합쳐지지 않습니다.
- 앱 코드에는 외부로 데이터를 보내는 SDK/HTTP 클라이언트가 없습니다(PostgreSQL·Redis 외 외부 통신 없음, 같은 테스트가 import까지 검사).
- 업로드 파일이 없는 단위라 SSRF·경로 조작 표면이 없고, 입력 크기는 `SAI_MAX_INPUT_BYTES`(기본 64KiB)로 제한합니다(413).
- 모든 조회는 `org_id`로 스코프되며, 타 테넌트·타 사용자 접근은 404로 통일했습니다.
- 로그·응답에 프롬프트 원문이나 모델 응답 전문을 남기지 않고, 작업 결과는 `message`에 4,000자까지만 저장합니다.

### Redis에 무엇이 들어가는가 (큐 계층의 노출면)

- 큐에는 **`task_id` 문자열만** 들어갑니다(테스트 `test_job_carries_only_the_task_id`가 RQ 잡 인자를 그대로 검사).
  입력 payload·모델 출력·개인정보는 Redis에 **저장되지 않고** PostgreSQL의 `sai_task` 행에만 있고, 모든 조회는 `org_id`로 스코프됩니다.
  따라서 Redis를 함께 쓰는 다른 소비자가 큐를 읽어도 작업 내용은 볼 수 없습니다.
- 운영 가정은 문서화했습니다: 전용 Redis 인스턴스(또는 전용 DB 번호), `ACL SETUSER sai on >… ~sai:* +@read +@write +@list +@script`
  형태의 최소 권한 사용자, 외부 노출 금지, 필요 시 `rediss://`(TLS). `REDIS_URL`에 자격증명을 넣는 방식이 그대로 지원됩니다.
- RQ가 쓰는 키는 `sai:` 큐 이름 아래에만 생기며, 워커는 그 큐만 소비합니다.

## 10. 통합 지점 (다른 단위 의존)

| 의존 | 현재 | 교체 방법 |
| --- | --- | --- |
| S2-IAM(신원·역할·데이터 범위) | `app/iam.py::from_headers`. `SAI_GATEWAY_HMAC_SECRET`이 설정되면 게이트웨이가 서명한 principal을 **검증**합니다(`X-Principal-Ts` + `X-Principal-Signature`, HMAC-SHA256 of user/org/scopes/ts, 허용 시차 기본 300초). 키가 없으면 **기동을 거부**하고, 통합용 헤더 스텁은 `SAI_ALLOW_UNSIGNED_PRINCIPAL=true`를 **명시적으로 켠 경우에만** 동작합니다(기본값 없음) | 게이트웨이 principal을 `Principal`로 바꿔 주입. 나머지 코드는 헤더를 직접 읽지 않음 |
| LLM 게이트웨이 | `app/llm.py::FakeLLM`(오프라인·결정적) | `LLMClient` 구현체를 내부 모델 게이트웨이 호출로 교체(SDK 추가 없이 HTTP 포트 유지) |
| 작업 유형 | `app/handlers.py::HANDLERS` 3종(`invite_draft`, `company_brief`, `match_suggest`) | 등록만 하면 `task_type` 검증·디스패치·진행률이 그대로 적용 |
| 프론트 조회 API | `pollSaiTask(taskId, fetchTask)` | `GET /api/sai/tasks/{id}`를 호출하는 `fetchTask`만 주입 |

## 11. 범위 밖 / 알려진 한계

- 검수 **내용** 판정 UI·알림은 다른 단위입니다. 다만 `in_review`가 스펙상 멱등 창에 속하므로, 창이 영원히 닫히지 않으면 같은 입력을
  다시 낼 수 없습니다. 그래서 창을 닫는 상태 전이(`POST /api/sai/tasks/{id}/review`: 승인→`completed`, 반려→`failed`+`REVIEW_REJECTED`
  후 재시도 가능)만 이 단위에서 제공합니다.
- 워커가 task_type을 찾지 못하면(레지스트리에서 제거된 유형) 작업을 `failed`/`UNKNOWN_TASK_TYPE`으로 닫습니다.
- enqueue 커밋과 Redis push 사이에 Redis가 죽으면 행은 `queued`로 남고 push만 유실됩니다(운영에서는 주기적 재푸시 스윕이 필요, 본 단위 범위 밖).
- 워커는 RQ 기본 동작(잡마다 fork)을 그대로 씁니다. 다중 호스트로 늘리면 org 상한은 advisory lock 덕에 유지되지만,
  초과분 재시도는 2초 고정 지연이라 처리량이 낮은 시간대엔 다소 늦게 시작할 수 있습니다(`SAI_REQUEUE_DELAY_SECONDS`로 조정).
- pgvector는 이 단위에서 쓰지 않습니다(임베딩·유사도 검색 없음). 확장 설치도 하지 않습니다.
- 인증은 게이트웨이 헤더 스텁이며, S2-IAM 연동은 통합 단계에서 교체합니다.

## 12. 파일 구조

```
app/
  main.py       HTTP 엔드포인트·오류 응답
  service.py    멱등 인큐 / 재시도 / 취소 / 열람 범위
  worker.py     RQ 잡 함수(클레임·타임아웃·진행률·종료), CLI
  deadline.py   SIGALRM·스레드 타임아웃
  queueing.py   RQ 어댑터 + 테스트용 인메모리 큐
  handlers.py   task_type별 처리 함수 3종
  llm.py        LLM 포트와 FakeLLM
  iam.py        S2-IAM 스텁(Principal)
  models.py     sai_task / sai_task_event
  config.py     환경변수 단일 출처
  rules.py      대기열 결정(멱등·상한·재시도·취소 우선) 순수 함수
  offline_flow.py  인프라 없는 인메모리 흐름(데모·offline 테스트가 사용)
migrations/     Alembic (0001_sai_task)
frontend/       pollSaiTask.ts + Vitest
tests/offline/  규칙·타임아웃·신원·오프라인 흐름 (37)
tests/integration/  API·워커(포크 RQ 포함)·인큐·동시성·RQ·마이그레이션·데이터안전·포크 워커·멱등 창·검토 결정 (74)
docs/           reproduce.md, api.md, test-results.txt, http-smoke.txt
scripts/        pg_start/pg_stop/redis_start/redis_stop/test/offline/smoke/versions/frontend_test
```
