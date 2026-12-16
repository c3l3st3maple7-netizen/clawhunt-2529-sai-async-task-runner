#!/usr/bin/env python3
"""Deterministic offline demonstration of the queue rules.

No PostgreSQL, no Redis, no network — only the standard library and this repo:

    python scripts/offline_demo.py

It drives app/offline_flow.py, which calls the same decision functions
(app/rules.py) and the same deadline mechanism (app/deadline.py) as the worker.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.offline_flow import OfflineFlow, slow_handler  # noqa: E402

ORG = "00000000-0000-0000-0000-000000000001"
OTHER_ORG = "00000000-0000-0000-0000-000000000002"
PAYLOAD = {"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"}
results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    results.append((name, bool(condition), detail))


def main() -> int:
    flow = OfflineFlow()

    # AC1 — three identical enqueues, one task id
    first, created1 = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    second, created2 = flow.enqueue(ORG, "invite_draft", dict(reversed(list(PAYLOAD.items()))))
    third, created3 = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    ids = {first.id, second.id, third.id}
    check("AC1 same input x3 -> one task_id", len(ids) == 1, f"ids={len(ids)}")
    check("AC1 only the first enqueue creates", [created1, created2, created3] == [True, False, False])
    check("AC1 queue holds one job", flow.queue.count(first.id) == 1)

    # AC1 boundary — another org gets its own task
    other, other_created = flow.enqueue(OTHER_ORG, "invite_draft", PAYLOAD)
    check("AC1 other org gets its own task", other_created and other.id != first.id)

    # AC1 boundary — another user in the same org gets his own task, not a bare id
    colleagues = OfflineFlow()
    mine, _ = colleagues.enqueue(ORG, "invite_draft", PAYLOAD, actor="kim")
    colleague, colleague_created = colleagues.enqueue(ORG, "invite_draft", dict(PAYLOAD), actor="park")
    check("AC1 other user in the org gets his own task", colleague_created and colleague.id != mine.id)
    check("AC1 the second user owns his task", colleague.created_by == "park" and mine.created_by == "kim")

    # AC2 — deadline with a shortened budget
    timed_out = flow.run_once(ORG, slow_handler(5), deadline_seconds=0.05)
    check("AC2 slow FakeLLM -> TIMEOUT", timed_out.get("result") == "timeout" and first.status == "failed")
    check("AC2 error_code=TIMEOUT", first.error_code == "TIMEOUT", str(first.error_code))

    # retry after the timeout, then a fast run completes
    check("retry of a failed task requeues", flow.retry(first) == "queued" and first.status == "queued")
    done = flow.run_once(ORG, lambda: {"summary": "fictional draft"}, deadline_seconds=5)
    check("task reaches in_review", done.get("result") == "in_review" and first.progress == 100)
    check("output_version starts at 1", first.output_version == 1, str(first.output_version))

    # attempts ceiling
    first.attempts = 3
    first.status = "failed"
    check("retry stops at 3 attempts", flow.retry(first) == "ATTEMPTS_EXHAUSTED")

    # per-org ceiling: two tasks are already running when the third is picked up
    small = OfflineFlow(cap=2)
    tasks = [small.enqueue(ORG, "company_brief", {"company": f"虚构会员企业{index}"})[0] for index in range(3)]
    for busy in tasks[:2]:
        busy.status = "running"
    deferred = small.run_once(ORG, lambda: "ok", deadline_seconds=5)
    check("cap 2 -> third task deferred", deferred.get("result") == "deferred", str(deferred.get("result")))
    check("deferred task stays queued", tasks[2].status == "queued")
    tasks[0].status = "in_review"
    accepted = small.run_once(ORG, lambda: "ok", deadline_seconds=5)
    check("a freed slot lets it run", accepted.get("result") == "in_review")

    # cancel wins over a late result
    late = OfflineFlow()
    task, _ = late.enqueue(ORG, "invite_draft", {"company": "虚构会员企业乙", "instruction": "x"})
    task.status = "running"
    late.cancel(task)
    check("cancel during a run wins", task.status == "cancelled")

    # cancel is only for queued/running
    check("cancel of a finished task is refused", late.cancel(task) == "NOT_CANCELLABLE")

    width = max(len(name) for name, _, _ in results)
    failed = 0
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")
        failed += 0 if ok else 1
    print(f"\n{len(results) - failed}/{len(results)} checks passed (offline, no PostgreSQL/Redis)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    started = time.monotonic()
    code = main()
    print(f"elapsed {time.monotonic() - started:.2f}s")
    raise SystemExit(code)
