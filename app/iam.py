"""Identity stub for S2-IAM, with an explicit verification path.

Two modes, chosen by configuration:

1. **Signed principal (production).** ``SAI_GATEWAY_HMAC_SECRET`` is set. The API
   gateway signs the principal it forwards and this service verifies it:

       X-User-Id: kim
       X-Org-Id: 00000000-0000-0000-0000-000000000001
       X-Subject-Scopes: invite,company
       X-Principal-Ts: 1765500000            (unix seconds)
       X-Principal-Signature: hex(HMAC-SHA256(secret, "user|org|scopes|ts"))

   A missing, stale (older than ``SAI_PRINCIPAL_MAX_SKEW_SECONDS``, default 300 s)
   or mismatching signature is rejected with 401, so a client that can reach the
   API directly cannot mint its own identity by setting a header.

2. **Header stub (integration only).** No secret configured. The three identity
   headers are taken as-is, which is only acceptable while S2-IAM is not
   delivered; the app logs a warning at start-up. Setting the secret turns
   verification on with no code change, so the switch is a deployment concern.

Swapping in the real S2-IAM means replacing ``from_headers`` with a call to the
internal identity endpoint; nothing else in this service reads these headers.
"""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass

from app import config
from app.errors import ApiError


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: uuid.UUID
    subject_scopes: frozenset[str]

    def may_view(self, created_by: str, subject: str) -> bool:
        """Own tasks, plus tasks whose subject falls inside the caller's scope."""
        return created_by == self.user_id or subject in self.subject_scopes


def sign(secret: bytes, user_id: str, org_id: str, scopes: str, ts: str) -> str:
    """The same computation the gateway performs (exported for tests and ops)."""
    message = f"{user_id}|{org_id}|{scopes}|{ts}".encode()
    return hmac.new(secret, message, hashlib.sha256).hexdigest()


def _verify(secret: bytes, user_id: str, org_id: str, scopes: str, ts: str | None, signature: str | None) -> None:
    if not ts or not signature:
        raise ApiError(401, "SIGNATURE_REQUIRED", "X-Principal-Ts and X-Principal-Signature are required")
    try:
        stamped = int(ts)
    except ValueError as exc:
        raise ApiError(401, "SIGNATURE_INVALID", "X-Principal-Ts must be a unix timestamp") from exc
    if abs(time.time() - stamped) > config.principal_max_skew_seconds():
        raise ApiError(401, "SIGNATURE_STALE", "X-Principal-Ts is outside the allowed clock skew")
    expected = sign(secret, user_id, org_id, scopes, ts)
    if not hmac.compare_digest(expected, signature):
        raise ApiError(401, "SIGNATURE_INVALID", "principal signature does not match")


def from_headers(
    x_user_id: str | None,
    x_org_id: str | None,
    x_subject_scopes: str | None = None,
    x_principal_ts: str | None = None,
    x_principal_signature: str | None = None,
) -> Principal:
    if not x_user_id:
        raise ApiError(401, "UNAUTHENTICATED", "X-User-Id header is required")
    if not x_org_id:
        raise ApiError(400, "ORG_REQUIRED", "X-Org-Id header is required")
    try:
        org_id = uuid.UUID(x_org_id)
    except ValueError as exc:
        raise ApiError(400, "ORG_INVALID", "X-Org-Id must be a UUID") from exc

    secret = config.gateway_hmac_secret()
    raw_scopes = x_subject_scopes or ""
    if secret is not None:
        _verify(secret, x_user_id, x_org_id, raw_scopes, x_principal_ts, x_principal_signature)

    scopes = frozenset(part.strip() for part in raw_scopes.split(",") if part.strip())
    return Principal(user_id=x_user_id, org_id=org_id, subject_scopes=scopes)
