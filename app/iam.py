"""Identity stub for S2-IAM.

The real platform resolves the caller in the API gateway and forwards a
verified principal.  Until S2-IAM is delivered this module maps the same three
headers onto a Principal:

    X-User-Id       the caller's user id (required)
    X-Org-Id        the organisation (tenant) the caller acts in (required)
    X-Subject-Scopes  comma-separated business subjects the caller may inspect,
                      e.g. "invite,company" — a stand-in for IAM data scopes.

Swapping in S2-IAM means replacing ``from_headers`` with a call to the internal
identity endpoint; nothing else in this service reads these headers.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from app.errors import ApiError


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: uuid.UUID
    subject_scopes: frozenset[str]

    def may_view(self, created_by: str, subject: str) -> bool:
        """Own tasks, plus tasks whose subject falls inside the caller's scope."""
        return created_by == self.user_id or subject in self.subject_scopes


def from_headers(
    x_user_id: str | None,
    x_org_id: str | None,
    x_subject_scopes: str | None = None,
) -> Principal:
    if not x_user_id:
        raise ApiError(401, "UNAUTHENTICATED", "X-User-Id header is required")
    if not x_org_id:
        raise ApiError(400, "ORG_REQUIRED", "X-Org-Id header is required")
    try:
        org_id = uuid.UUID(x_org_id)
    except ValueError as exc:
        raise ApiError(400, "ORG_INVALID", "X-Org-Id must be a UUID") from exc
    scopes = frozenset(part.strip() for part in (x_subject_scopes or "").split(",") if part.strip())
    return Principal(user_id=x_user_id, org_id=org_id, subject_scopes=scopes)
