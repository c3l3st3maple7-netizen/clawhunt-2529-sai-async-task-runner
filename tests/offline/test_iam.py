"""Principal verification: the header stub and the signed (HMAC) mode.

No database, no network — the trust boundary is verified on its own.
"""

from __future__ import annotations

import dataclasses
import time

import pytest

from app import iam
from app.errors import ApiError
from tests.conftest import ORG

pytestmark = pytest.mark.offline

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
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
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


@pytest.mark.parametrize(
    "scopes",
    [
        "invite,../../etc/passwd",
        '{"$ne": null}',
        "invite,company;drop",
        "INVITE",
        "invite,comp*",
        "a" * 33,
    ],
)
def test_malformed_scopes_are_rejected(monkeypatch: pytest.MonkeyPatch, scopes: str) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), scopes)
    assert caught.value.status == 400
    assert caught.value.code == "INVALID_SCOPES"


def test_too_many_scopes_are_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), ",".join(f"scope{i}" for i in range(21)))
    assert caught.value.code == "INVALID_SCOPES"


def test_scopes_are_deduplicated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    who = iam.from_headers("kim", str(ORG), "invite, invite ,company")
    assert who.subject_scopes == frozenset({"invite", "company"})


def test_principal_is_immutable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    who = iam.from_headers("kim", str(ORG), "invite")
    with pytest.raises(dataclasses.FrozenInstanceError):
        who.user_id = "someone-else"  # type: ignore[misc]


def test_missing_secret_refuses_principals_unless_explicitly_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.delenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", raising=False)
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), "invite")
    assert caught.value.status == 503
    assert caught.value.code == "PRINCIPAL_UNVERIFIED"


def test_production_never_accepts_an_unsigned_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    monkeypatch.setenv("SAI_ENV", "production")
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", str(ORG), "invite")
    assert caught.value.status == 503

    # A missing SAI_ENV also counts as production: the safe reading of silence.
    monkeypatch.delenv("SAI_ENV", raising=False)
    with pytest.raises(ApiError):
        iam.from_headers("kim", str(ORG), "invite")


def test_unsigned_stub_requires_the_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SAI_GATEWAY_HMAC_SECRET", raising=False)
    for value in ("", "0", "false", "no"):
        monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", value)
        with pytest.raises(ApiError):
            iam.from_headers("kim", str(ORG), "invite")
    monkeypatch.setenv("SAI_ALLOW_UNSIGNED_PRINCIPAL", "true")
    assert iam.from_headers("kim", str(ORG), "invite").user_id == "kim"


def test_org_header_is_validated_before_the_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SAI_GATEWAY_HMAC_SECRET", SECRET)
    with pytest.raises(ApiError) as caught:
        iam.from_headers("kim", "not-a-uuid", "invite")
    assert caught.value.code == "ORG_INVALID"
