"""HTTP layer: the three specified endpoints, AC4 (404 for other people's tasks)
and the error envelope."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db import get_session
from app.main import create_app
from app.queueing import InMemoryQueue
from tests.conftest import ORG, OTHER_ORG, PAYLOAD

KIM = {"X-User-Id": "kim", "X-Org-Id": str(ORG)}
PARK = {"X-User-Id": "park", "X-Org-Id": str(ORG)}
OTHER_TENANT = {"X-User-Id": "kim", "X-Org-Id": str(OTHER_ORG)}
BODY = {"task_type": "invite_draft", "subject": "invite", "input": PAYLOAD}


@pytest.fixture()
def client(engine, queue: InMemoryQueue) -> Iterator[TestClient]:
    app = create_app(queue)

    def override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = override
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def create(client: TestClient, body=BODY, headers=KIM) -> dict:
    response = client.post("/api/sai/tasks", json=body, headers=headers)
    assert response.status_code == 202, response.text
    return response.json()


def test_create_is_idempotent_three_times(client: TestClient) -> None:
    ids = [create(client)["task_id"] for _ in range(3)]
    assert len(set(ids)) == 1
    assert [create(client)["created"] for _ in range(1)] == [False]


def test_get_returns_the_documented_fields(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    body = client.get(f"/api/sai/tasks/{task_id}", headers=KIM).json()
    assert body["id"] == task_id
    assert body["status"] == "queued"
    assert body["progress"] == 0
    assert body["error_code"] is None
    assert body["output_version"] is None
    assert body["review_level"] == "L1"
    assert body["attempts"] == 0


def test_other_user_gets_404(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    response = client.get(f"/api/sai/tasks/{task_id}", headers=PARK)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_other_tenant_gets_404(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    assert client.get(f"/api/sai/tasks/{task_id}", headers=OTHER_TENANT).status_code == 404
    assert client.post(f"/api/sai/tasks/{task_id}/cancel", headers=OTHER_TENANT).status_code == 404


def test_subject_scope_grants_read_but_not_control(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    scoped = {"X-User-Id": "colleague", "X-Org-Id": str(ORG), "X-Subject-Scopes": "invite,company"}
    assert client.get(f"/api/sai/tasks/{task_id}", headers=scoped).status_code == 200
    # Seeing a subject area is not permission to cancel somebody else's run, and
    # the refusal is the same 404 an outsider gets (no id enumeration signal).
    for endpoint in ("cancel", "retry"):
        refused = client.post(f"/api/sai/tasks/{task_id}/{endpoint}", headers=scoped)
        assert refused.status_code == 404, endpoint
        assert refused.json()["error"]["code"] == "NOT_FOUND"
    # The owner still can.
    assert client.post(f"/api/sai/tasks/{task_id}/cancel", headers=KIM).status_code == 200


def test_missing_identity_headers_are_rejected(client: TestClient) -> None:
    assert client.get("/api/sai/tasks", headers={"X-Org-Id": str(ORG)}).status_code == 401
    assert client.get("/api/sai/tasks", headers={"X-User-Id": "kim"}).status_code == 400
    bad_org = client.get("/api/sai/tasks", headers={"X-User-Id": "kim", "X-Org-Id": "not-a-uuid"})
    assert bad_org.status_code == 400
    assert bad_org.json()["error"]["code"] == "ORG_INVALID"


def test_unknown_task_type_returns_422(client: TestClient) -> None:
    response = client.post("/api/sai/tasks", json={**BODY, "task_type": "sonnet_rewrite"}, headers=KIM)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNKNOWN_TASK_TYPE"


def test_oversized_input_returns_413(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_MAX_INPUT_BYTES", "80")
    response = client.post("/api/sai/tasks", json={**BODY, "input": {**PAYLOAD, "instruction": "长" * 100}}, headers=KIM)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "INPUT_TOO_LARGE"


def test_retry_requires_a_failed_task(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    response = client.post(f"/api/sai/tasks/{task_id}/retry", headers=KIM)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NOT_RETRYABLE"


def test_retry_of_failed_task_requeues_and_pushes(client: TestClient, queue: InMemoryQueue, session: Session) -> None:
    task_id = create(client)["task_id"]
    from app.models import SaiTask

    row = session.get(SaiTask, uuid.UUID(task_id))
    assert row is not None
    row.status = "failed"
    row.error_code = "TIMEOUT"
    row.attempts = 1
    session.commit()

    response = client.post(f"/api/sai/tasks/{task_id}/retry", headers=KIM)
    assert response.status_code == 200
    assert response.json()["status"] == "queued"
    assert queue.pushed[-1] == task_id


def test_retry_stops_at_three_attempts(client: TestClient, session: Session) -> None:
    from app.models import SaiTask

    task_id = create(client)["task_id"]
    row = session.get(SaiTask, uuid.UUID(task_id))
    assert row is not None
    row.status = "failed"
    row.attempts = 3
    session.commit()
    response = client.post(f"/api/sai/tasks/{task_id}/retry", headers=KIM)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ATTEMPTS_EXHAUSTED"


def test_cancel_only_while_queued_or_running(client: TestClient, session: Session) -> None:
    from app.models import SaiTask

    task_id = create(client)["task_id"]
    first = client.post(f"/api/sai/tasks/{task_id}/cancel", headers=KIM)
    assert first.status_code == 200
    assert first.json()["status"] == "cancelled"
    again = client.post(f"/api/sai/tasks/{task_id}/cancel", headers=KIM)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "NOT_CANCELLABLE"

    row = session.get(SaiTask, uuid.UUID(task_id))
    assert row is not None
    row.status = "in_review"
    session.commit()
    assert client.post(f"/api/sai/tasks/{task_id}/cancel", headers=KIM).status_code == 409


def test_another_user_in_the_same_org_gets_his_own_task(client: TestClient) -> None:
    """Same org, same input, a different user: he must get a task he can read."""
    mine = create(client, headers=KIM)["task_id"]
    theirs = create(client, headers=PARK)
    assert theirs["created"] is True, "deduplication is per creator, not per organisation"
    assert theirs["task_id"] != mine

    assert client.get(f"/api/sai/tasks/{theirs['task_id']}", headers=PARK).status_code == 200
    assert client.get(f"/api/sai/tasks/{mine}", headers=PARK).status_code == 404
    # The first user's idempotency is untouched by the second user's submission.
    assert create(client, headers=KIM)["task_id"] == mine
    assert create(client, headers=PARK)["task_id"] == theirs["task_id"]


def test_task_list_only_shows_your_own(client: TestClient) -> None:
    mine = create(client)["task_id"]
    # The same input from a colleague in the same org is his own task now.
    theirs = create(client, headers={"X-User-Id": "park", "X-Org-Id": str(ORG)})["task_id"]
    assert theirs != mine
    body = client.get("/api/sai/tasks", headers=KIM).json()
    ids = [item["id"] for item in body["items"]]
    assert mine in ids and theirs not in ids
    park_ids = [item["id"] for item in client.get("/api/sai/tasks", headers=PARK).json()["items"]]
    assert park_ids == [theirs]


def test_unknown_task_id_is_404(client: TestClient) -> None:
    assert client.get(f"/api/sai/tasks/{uuid.uuid4()}", headers=KIM).status_code == 404


def test_unexpected_errors_do_not_leak_internals(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def explode(*args, **kwargs):
        raise RuntimeError("password=hunter2 at /srv/secret/path")

    monkeypatch.setattr("app.main.service.get_visible", explode)
    response = client.get(f"/api/sai/tasks/{uuid.uuid4()}", headers=KIM)
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "INTERNAL"
    assert "hunter2" not in response.text
    assert "/srv/secret" not in response.text


def test_signed_principal_is_enforced_when_the_secret_is_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as time_module

    from app import iam

    secret = "api-test-shared-secret"
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", secret)
    unsigned = client.post("/api/sai/tasks", json=BODY, headers=KIM)
    assert unsigned.status_code == 401
    assert unsigned.json()["error"]["code"] == "SIGNATURE_REQUIRED"

    ts = str(int(time_module.time()))
    signature = iam.sign(secret.encode(), "kim", str(ORG), "", ts)
    signed = {**KIM, "X-Principal-Ts": ts, "X-Principal-Signature": signature}
    assert client.post("/api/sai/tasks", json=BODY, headers=signed).status_code == 202


def test_the_api_refuses_to_start_without_a_way_to_verify_principals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.main import create_app

    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.delenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", raising=False)
    with pytest.raises(RuntimeError):
        create_app()

    # The stub alone is not enough: production refuses it outright.
    monkeypatch.setenv("SAI_ENV", "production")
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    with pytest.raises(RuntimeError):
        create_app()

    monkeypatch.setenv("SAI_ENV", "test")
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    assert create_app().state.auth_mode == "unsigned-stub"

    monkeypatch.delenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", raising=False)
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", "api-test-shared-secret")
    monkeypatch.setenv("SAI_ENV", "production")
    assert create_app().state.auth_mode == "signed"


def test_review_closes_an_in_review_task_and_frees_the_input(client: TestClient, session: Session) -> None:
    from app.models import SaiTask

    task_id = create(client)["task_id"]
    row = session.get(SaiTask, uuid.UUID(task_id))
    assert row is not None
    row.status = "in_review"
    row.progress = 100
    row.output_version = 1
    session.commit()

    # approved -> completed, and the same input may be submitted again
    approved = client.post(f"/api/sai/tasks/{task_id}/review", json={"decision": "approve"}, headers=KIM)
    assert approved.status_code == 200
    assert approved.json()["status"] == "completed"
    assert create(client)["created"] is True


def test_review_rejection_marks_it_failed_and_retryable(client: TestClient, session: Session) -> None:
    from app.models import SaiTask

    task_id = create(client)["task_id"]
    row = session.get(SaiTask, uuid.UUID(task_id))
    assert row is not None
    row.status = "in_review"
    row.attempts = 1
    session.commit()

    rejected = client.post(
        f"/api/sai/tasks/{task_id}/review", json={"decision": "reject", "note": "虚构：需要补充联系人"}, headers=KIM
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "failed"
    assert rejected.json()["error_code"] == "REVIEW_REJECTED"
    assert client.post(f"/api/sai/tasks/{task_id}/retry", headers=KIM).status_code == 200


def test_review_requires_the_in_review_status(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    response = client.post(f"/api/sai/tasks/{task_id}/review", json={"decision": "approve"}, headers=KIM)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NOT_IN_REVIEW"


def test_review_decision_is_validated(client: TestClient) -> None:
    task_id = create(client)["task_id"]
    response = client.post(f"/api/sai/tasks/{task_id}/review", json={"decision": "maybe"}, headers=KIM)
    assert response.status_code == 422


def test_healthz_reports_the_environment_and_auth_mode(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["auth"] == "unsigned-stub"
    assert body["env"] == "test"
