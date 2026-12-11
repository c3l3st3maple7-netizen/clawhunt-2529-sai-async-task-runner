"""Principal verification: the header stub and the signed (HMAC) mode.

No database, no network — the trust boundary is verified on its own.
"""

from __future__ import annotations

import time

import pytest

from app import iam
from app.errors import ApiError
from tests.conftest import ORG

SECRET = "test-only-shared-secret"
HEADERS = {
    "user": "kim",
    "org": str(ORG),
    "scopes": "invite,company",
}


def sign(ts: str, **override: str) -> str:
    values = {**HEADERS, **override}
    return iam.sign(SECRET.encode(), values["user"], values["org"], values["scopes"], ts)


def test_stub_mode_accepts_the_identity_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    who = iam.from_headers("kim", str(ORG), "invite, company")
    assert who.user_id == "kim"
    assert who.org_id == ORG
    assert who.subject_scopes == frozenset({"invite", "company"})


def test_signed_mode_accepts_a_valid_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    ts = str(int(time.time()))
    who = iam.from_headers("kim", str(ORG), "invite,company", ts, sign(ts))
    assert who.user_id == "kim"


def test_signed_mode_rejects_a_missing_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), "invite")
    assert caught.value.status == 401
    assert caught.value.code == "SIGNATURE_REQUIRED"


def test_signed_mode_rejects_a_tampered_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    ts = str(int(time.time()))
    signature = sign(ts)  # signed for "invite,company"
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), "invite,company,finance", ts, signature)
    assert caught.value.code == "SIGNATURE_INVALID"


def test_signed_mode_rejects_a_stale_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    old = str(int(time.time()) - 3600)
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), "invite,company", old, sign(old))
    assert caught.value.code == "SIGNATURE_STALE"


def test_signed_mode_rejects_another_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    ts = str(int(time.time()))
    forged = iam.sign(b"attacker-secret", "kim", str(ORG), "invite,company", ts)
    with pytest.raises(ApiError):
        iam.from_headers("kim", str(ORG), "invite,company", ts, forged)


def test_org_header_is_validated_before_the_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", "not-a-uuid", "invite")
    assert caught.value.code == "ORG_INVALID"
