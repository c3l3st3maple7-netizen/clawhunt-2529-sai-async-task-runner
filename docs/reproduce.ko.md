> 부록: 한국어판 (원문 보관용). 본문·검수 기준 문서는 중국어판 `docs/reproduce.md` 입니다.

# 재현 절차 (평가자가 직접 확인하는 순서)

네 계층입니다. **먼저 1번(offline)** 만으로 인수 기준의 핵심 규칙과 타임아웃이 검증됩니다 — PostgreSQL도 Redis도
네트워크도 필요 없습니다. 그다음이 실 인프라, 마지막이 실 HTTP입니다.

| 계층 | 명령 | 필요한 것 | 검증 대상 |
| --- | --- | --- | --- |
| 1. offline | `sh scripts/offline.sh` (`tests/offline/`) | Python 3.11+ | 멱등 인큐·상한·재시도 상한·취소 우선·타임아웃·신원 서명 |
| 2. 모델 스텁 | `SAI_TASK_DEADLINE_SECONDS=0.05 pytest tests/integration/test_worker.py` | PostgreSQL | 실제 DB에서의 타임아웃 종결 |
| 3. 실 인프라 | `sh scripts/test.sh` (`tests/integration/`) | PostgreSQL 16 + Redis | 마이그레이션·RQ 워커·동시성 락·HTTP API |
| 4. 실 HTTP | `sh scripts/smoke.sh` | uvicorn | 인큐→워커→조회→404/409 왕복 |

## 0. 준비

```sh
pip install -r requirements-dev.txt        # 런타임 + pytest/ruff/mypy, 버전 고정
cd frontend && npm ci && cd ..             # Vitest
```

## 1. 오프라인 계층 — DB·네트워크 없이 (먼저 이것만으로도 핵심 규칙 확인)

```sh
sh scripts/offline.sh
```

두 부분입니다.

1. `python -m pytest tests/offline -q` — 37건. `app/rules.py`의 순수 결정 함수(입력 해시·활성 창·org 상한·재시도 상한·
   취소 우선), `app/deadline.py`의 SIGALRM/스레드 타임아웃, `app/iam.py`의 서명·스코프 검증,
   그리고 `app/offline_flow.py`(인메모리 흐름)가 같은 결정 함수로 인큐→실행→타임아웃→재시도→상한을 재현합니다.
2. `python scripts/offline_demo.py` — 같은 흐름을 사람이 읽는 표로 출력합니다(실행 0.05초, 15/15 PASS).

이 계층은 **DB를 전혀 쓰지 않습니다**(인메모리 dict). 증명 범위는 **규칙과 메커니즘**입니다 — 멱등 판정, 상한, 재시도/취소 규칙,
SIGALRM·스레드 타임아웃, 서명 검증. AC1의 PostgreSQL 부분 유니크 인덱스가 동시 삽입을 실제로 막는지, AC2의 SIGALRM이
RQ 포크 자식에서 실제로 동작하는지는 **3번 계층(tests/integration)** 에서만 증명됩니다. 그 계층의 마이그레이션 테스트는
같은 PostgreSQL 16 인스턴스에 scratch DB(`sai_migration_check`)를 CREATE/DROP 하며, offline 계층과는 무관합니다.

`app/offline_flow.py`는 규칙을 복제하지 않고 `app/rules.py`를 그대로 호출합니다. PostgreSQL 어댑터(service/worker)도
같은 함수를 쓰므로, offline에서 통과한 규칙이 운영 경로와 동일합니다.

프론트엔드(같은 계층, Node 필요):

```sh
cd frontend && npx vitest run && npx tsc --noEmit
```

## 1.5. 타임아웃 메커니즘만 오프라인으로

```sh
python -m pytest tests/offline/test_deadline.py -q   # 7 passed, DB·Redis·네트워크 불필요
```

SIGALRM/스레드 두 경로가 실제로 호출을 **중단**시키는지, 예산 내 호출은 값을 그대로 돌려주는지,
다른 예외를 삼키지 않는지 확인합니다.

## 1.6. 신원 검증 경계도 오프라인으로

```sh
python -m pytest tests/offline/test_iam.py -q     # 7 passed, DB·Redis 불필요
```

`SAI_GATEWAY_HMAC_SECRET`을 설정하면 게이트웨이가 서명한 principal만 통과합니다. 정상 서명/누락/위조/시차 초과와
`X-Subject-Scopes` 형식(라벨 규칙·개수·중복)을 각각 검사합니다. 서명 모드로 띄우려면:

```sh
export SAI_GATEWAY_HMAC_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m uvicorn app.main:app --port 8099
# 호출 측은 ts 와 signature = hex(HMAC-SHA256(secret, "user|org|scopes|ts")) 를 함께 보냅니다
```

## 2. 모델 스텁 계층 — DB는 필요, LLM은 불필요

`FakeLLM`이 기본값이라 외부 모델 호출이 없습니다. 타임아웃 실험은 코드 수정 없이 환경변수만으로:

```sh
export SAI_FAKE_LLM_DELAY_SECONDS=5     # 모델이 5초 걸리는 상황
export SAI_TASK_DEADLINE_SECONDS=0.05   # 테스트 설정에서 한도만 축소
python -m pytest tests/integration/test_worker.py -q
```

`failed` + `error_code=TIMEOUT`, `attempts=1`, `finished_at` 기록까지 단정합니다.

## 3. 실 인프라 계층 — 실제 PostgreSQL 16 + 실제 Redis (integration 66건)

```sh
sh scripts/test.sh
```

스크립트가 하는 일:

1. `scripts/pg_start.sh` — PostgreSQL 16 클러스터를 `127.0.0.1:55432`에 TCP+SCRAM으로 기동하고
   `.pgdata/dsn`에 DSN을 기록(`pg_ctl`이 없으면 `PG_BIN` 지정).
2. `scripts/redis_start.sh` — Redis를 `127.0.0.1:55579`에 기동(`Redis 6.2+`), `.redis-data/dsn` 기록.
3. `alembic upgrade head` → `alembic check`(드리프트 0).
4. `ruff check` → `mypy` → `pytest`.
5. 종료 시 두 서버를 내립니다.

CI(GitHub Actions)에서는 서비스 컨테이너가 떠 있으므로 `DATABASE_URL`·`REDIS_URL`만 지정하면 1~2단계를 건너뜁니다.

## 4. 실제 HTTP 확인 (ASGI 테스트가 아닌 실서버)

```sh
sh scripts/smoke.sh
```

내부적으로 `uvicorn app.main:app`을 띄우고 `curl`로 인큐 → 조회 → 재시도 → 취소 → 404를 호출한 뒤 서버를 내립니다.
출력 예시는 `docs/http-smoke.txt`에 그대로 남겨 두었습니다.

직접 호출하려면:

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8099 &
curl -s -X POST http://127.0.0.1:8099/api/sai/tasks \
  -H 'Content-Type: application/json' -H 'X-User-Id: kim' -H 'X-Org-Id: 00000000-0000-0000-0000-000000000001' \
  -d '{"task_type":"invite_draft","subject":"invite","input":{"company":"虚构会员企业甲","instruction":"写一封招商邀请函"}}'
```

같은 요청을 세 번 보내면 `task_id`가 모두 같고 `created`가 처음만 `true`입니다(인수 기준 1).

## 5. 워커 기동

```sh
python -m app.worker            # 상시 워커 (RQ Worker, 잡마다 fork)
python -m app.worker --burst    # 큐를 한 번 비우고 종료 (배치·점검용)
python -m app.worker --inline   # 같은 프로세스에서 실행 (디버깅)
```

## 6. 마이그레이션만 따로

```sh
python -m alembic upgrade head
python -m alembic check          # "No new upgrade operations detected" 이어야 함
python -m alembic downgrade base # 되돌리기
```
