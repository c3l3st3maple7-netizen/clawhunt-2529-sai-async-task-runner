"""HTTP layer for the SAI async task API.

Endpoints (all under the gateway prefix /api/sai):

    POST /api/sai/tasks                    enqueue (idempotent on input_hash)
    GET  /api/sai/tasks/{id}               status / progress / error_code / output_version / review_level
    POST /api/sai/tasks/{id}/retry         manual retry of a failed or cancelled task (max 3 attempts)
    POST /api/sai/tasks/{id}/cancel        cancel while queued or running
    GET  /api/sai/tasks                    the caller's task list (the workbench list view)
    GET  /healthz                          liveness + database probe
"""

from __future__ import annotations

import logging
import uuid
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import __version__, config, service
from app.db import get_session
from app.errors import ApiError
from app.iam import Principal, from_headers
from app.models import SaiTask
from app.queueing import TaskQueue, default_queue


class EnqueueIn(BaseModel):
    task_type: str = Field(min_length=1, max_length=40)
    subject: str = Field(min_length=1, max_length=120)
    input: dict[str, Any] = Field(default_factory=dict)
    site_id: uuid.UUID | None = None


class ReviewIn(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=500)


class EnqueueOut(BaseModel):
    task_id: str
    created: bool


def principal(
    x_user_id: Annotated[str | None, Header()] = None,
    x_org_id: Annotated[str | None, Header()] = None,
    x_subject_scopes: Annotated[str | None, Header()] = None,
    x_principal_ts: Annotated[str | None, Header()] = None,
    x_principal_signature: Annotated[str | None, Header()] = None,
) -> Principal:
    return from_headers(
        x_user_id,
        x_org_id,
        x_subject_scopes,
        x_principal_ts,
        x_principal_signature,
    )


def create_app(queue: TaskQueue | None = None) -> FastAPI:
    app = FastAPI(title="SAI async tasks", version=__version__)
    if config.gateway_hmac_secret() is None:
        if config.is_production():
            raise RuntimeError(
                "SAI_GATEWAY_HMAC_SECRET is not set: refusing to start in production without a way "
                "to verify principals (SAI_ENV=" + config.environment() + ")"
            )
        if not config.allow_unsigned_principal():
            raise RuntimeError(
                "SAI_GATEWAY_HMAC_SECRET is not set and SAI_ALLOW_UNSIGNED_PRINCIPAL is not enabled: "
                "the API refuses to start without a way to verify principals"
            )
        logging.getLogger("sai.api").warning(
            "unsigned principal stub enabled explicitly (SAI_ALLOW_UNSIGNED_PRINCIPAL, SAI_ENV=%s): "
            "headers are trusted as-is, integration only",
            config.environment(),
        )
    app.state.auth_mode = "signed" if config.gateway_hmac_secret() is not None else "unsigned-stub"
    app.state.queue = queue

    def task_queue() -> TaskQueue:
        # Created on first use so importing the app does not require REDIS_URL.
        if app.state.queue is None:
            app.state.queue = default_queue()
        return app.state.queue

    @app.exception_handler(ApiError)
    async def _api_error(_request: Request, exc: ApiError) -> Response:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    @app.exception_handler(Exception)
    async def _unexpected(_request: Request, exc: Exception) -> Response:
        # Never leak a traceback or a driver message to the client.
        logging.getLogger("sai.api").exception("unhandled error", exc_info=exc)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "INTERNAL", "message": "unexpected server error"}},
        )

    @app.get("/healthz")
    def healthz(session: Session = Depends(get_session)) -> dict[str, str]:
        session.execute(text("SELECT 1"))
        return {"status": "ok", "version": __version__, "env": config.environment(), "auth": app.state.auth_mode}

    @app.post("/api/sai/tasks", status_code=202, response_model=EnqueueOut)
    def create_task(
        body: EnqueueIn,
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
    ) -> EnqueueOut:
        task, created = service.submit(
            session,
            task_queue(),
            org_id=who.org_id,
            task_type=body.task_type,
            subject=body.subject,
            payload=body.input,
            actor=who.user_id,
            site_id=body.site_id,
        )
        return EnqueueOut(task_id=str(task.id), created=created)

    @app.get("/api/sai/tasks")
    def list_tasks(
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> dict[str, object]:
        rows = session.scalars(
            select(SaiTask)
            .where(SaiTask.org_id == who.org_id, SaiTask.deleted_at.is_(None))
            .order_by(SaiTask.created_at.desc())
            .limit(limit)
            .offset(offset)
        ).all()
        visible = [service.task_view(row) for row in rows if who.may_view(row.created_by, row.subject)]
        return {"items": visible, "limit": limit, "offset": offset}

    @app.get("/api/sai/tasks/{task_id}")
    def read_task(
        task_id: uuid.UUID,
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        return service.task_view(service.get_visible(session, who, task_id))

    @app.post("/api/sai/tasks/{task_id}/retry")
    def retry_task(
        task_id: uuid.UUID,
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        task = service.get_owned(session, who, task_id)
        service.retry(session, task, actor=who.user_id)
        task_queue().push(str(task.id))
        return service.task_view(task)

    @app.post("/api/sai/tasks/{task_id}/review")
    def review_task(
        task_id: uuid.UUID,
        body: ReviewIn,
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        task = service.get_owned(session, who, task_id)
        service.review(session, task, decision=body.decision, actor=who.user_id, note=body.note)
        return service.task_view(task)

    @app.post("/api/sai/tasks/{task_id}/cancel")
    def cancel_task(
        task_id: uuid.UUID,
        who: Principal = Depends(principal),
        session: Session = Depends(get_session),
    ) -> dict[str, object]:
        task = service.get_owned(session, who, task_id)
        service.cancel(session, task, actor=who.user_id)
        return service.task_view(task)

    app.state.settings = {"deadline_seconds": config.task_deadline_seconds()}
    return app


app = create_app()
