"""Offline flow tests: the acceptance rules with no PostgreSQL and no Redis.

    python -m pytest tests/test_offline_flow.py -m offline -q

These are deterministic (fixed inputs, injected handlers) and run in
milliseconds, so a reviewer can reproduce the core logic before setting up any
infrastructure.
"""

from __future__ import annotations

import pytest

from app import rules
from app.offline_flow import OfflineFlow, slow_handler

pytestmark = pytest.mark.offline

ORG = "00000000-0000-0000-0000-000000000001"
OTHER_ORG = "00000000-0000-0000-0000-000000000002"
PAYLOAD = {"company": "虚构会员企业甲", "instruction": "写一封招商邀请函"}


def quick() -> dict[str, str]:
    return {"summary": "fictional draft"}


def test_three_identical_enqueues_share_one_task_id() -> None:
    flow = OfflineFlow()
    results = [flow.enqueue(ORG, "invite_draft", PAYLOAD) for _ in range(3)]
    assert len({task.id for task, _ in results}) == 1
    assert [created for _, created in results] == [True, False, False]
    assert flow.queue == [results[0][0].id]


def test_key_order_does_not_matter_but_content_does() -> None:
    flow = OfflineFlow()
    first, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    reordered, created = flow.enqueue(ORG, "invite_draft", {"instruction": PAYLOAD["instruction"], "company": PAYLOAD["company"]})
    assert created is False and reordered.id == first.id
    other, created_other = flow.enqueue(ORG, "invite_draft", {**PAYLOAD, "instruction": "另一封"})
    assert created_other is True and other.id != first.id


def test_in_review_still_holds_the_input_but_a_finished_task_releases_it() -> None:
    flow = OfflineFlow()
    first, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    flow.run_once(ORG, quick, deadline_seconds=5)
    assert first.status == "in_review"

    # in_review is still inside the idempotency window (spec: queued/running/in_review)
    same, created_while_in_review = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    assert created_while_in_review is False and same.id == first.id

    # once the task leaves the window the same input may be submitted again
    first.status = "completed"
    again, created = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    assert created is True and again.id != first.id


def test_deadline_marks_the_task_failed_with_timeout() -> None:
    flow = OfflineFlow()
    task, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    outcome = flow.run_once(ORG, slow_handler(5), deadline_seconds=0.05)
    assert outcome["result"] == "timeout"
    assert task.status == "failed"
    assert task.error_code == "TIMEOUT"
    assert task.attempts == 1


def test_retry_recovers_after_a_timeout_and_attempts_are_capped() -> None:
    flow = OfflineFlow()
    task, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    flow.run_once(ORG, slow_handler(0.3), deadline_seconds=0.05)
    assert flow.retry(task) == "queued"
    flow.run_once(ORG, quick, deadline_seconds=5)
    assert task.status == "in_review"
    assert task.attempts == 2

    task.status = "failed"
    task.attempts = 3
    assert flow.retry(task) == "ATTEMPTS_EXHAUSTED"


def test_per_org_cap_defers_and_then_admits() -> None:
    flow = OfflineFlow(cap=1)
    first, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    second, _ = flow.enqueue(ORG, "invite_draft", {**PAYLOAD, "instruction": "第二封"})
    assert flow.run_once(ORG, quick, deadline_seconds=5)["result"] == "in_review"
    first.status = "running"
    assert flow.run_once(ORG, quick, deadline_seconds=5)["result"] == "deferred"
    assert second.status == "queued"
    first.status = "in_review"
    assert flow.run_once(ORG, quick, deadline_seconds=5)["result"] == "in_review"


def test_cap_is_per_organisation() -> None:
    flow = OfflineFlow(cap=1)
    busy, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    busy.status = "running"
    other, _ = flow.enqueue(OTHER_ORG, "invite_draft", PAYLOAD)
    assert flow.run_once(OTHER_ORG, quick, deadline_seconds=5)["result"] == "in_review"
    assert other.status == "in_review"


def test_cancel_wins_over_a_late_result() -> None:
    flow = OfflineFlow()
    task, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    task.status = "running"
    assert flow.cancel(task) == "cancelled"
    assert rules.finalize_decision(task.status, "in_review") == "cancelled"


def test_cancel_only_while_queued_or_running() -> None:
    flow = OfflineFlow()
    task, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    task.status = "in_review"
    assert flow.cancel(task) == "NOT_CANCELLABLE"


def test_retry_of_a_running_task_is_refused() -> None:
    flow = OfflineFlow()
    task, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD)
    task.status = "running"
    assert flow.retry(task) == "NOT_RETRYABLE"


def test_another_user_in_the_same_org_gets_his_own_task() -> None:
    """The idempotency key includes the creator, so nobody is handed an unreadable id."""
    flow = OfflineFlow()
    mine, _ = flow.enqueue(ORG, "invite_draft", PAYLOAD, actor="kim")
    theirs, created = flow.enqueue(ORG, "invite_draft", PAYLOAD, actor="park")
    assert created is True
    assert theirs.id != mine.id
    assert {mine.created_by, theirs.created_by} == {"kim", "park"}
    again, created_again = flow.enqueue(ORG, "invite_draft", PAYLOAD, actor="park")
    assert created_again is False and again.id == theirs.id


def test_rules_are_pure_and_stable() -> None:
    assert rules.input_hash("invite_draft", PAYLOAD) == rules.input_hash("invite_draft", dict(PAYLOAD))
    assert rules.claim_decision(3, 4) == "run"
    assert rules.claim_decision(4, 4) == "defer"
    assert rules.progress_value(140) == 100
    assert rules.clamp_output_version(None) == 1
    assert rules.clamp_output_version(2) == 3
