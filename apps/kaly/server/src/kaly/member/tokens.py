"""Stateless HMAC-SHA256 Channel member token minting and verification (`kmt_v1.*`).

Token wire format:
    ``kmt_v1.<claims_b64url>.<sig_b64url>``

Claims JSON (compact sorted UTF-8):
    ``{"ns": str, "ak": str, "ai": str, "dn"?: str, "exp": int}``

Security invariants:
- Verification is strictly server-side using constant-time ``hmac.compare_digest``.
- ``actor_kind == "thread"`` is always rejected at both minting and verification
  time with ``thread_impersonation_forbidden`` (HTTP 403 / WS 4003).
- Per-channel authorization is NEVER embedded in the token; ``kaly_channel_members``
  remains the sole live authorization source on every operation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime
from typing import Any

from kaly.storage.errors import BadRequestError, ForbiddenError

from .principal import MemberPrincipal

MEMBER_TOKEN_PREFIX = "kmt_v1"
_KEY_DERIVATION_CONTEXT = b"kaly-member-token-v1"
_EPHEMERAL_DEV_SIGNING_KEY: bytes = secrets.token_bytes(32)


class MemberTokenError(Exception):
    """Raised when a ``kmt_v1.*`` member token is malformed, expired, invalid, or forbidden."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "unauthorized",
        status_code: int = 401,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def is_member_token(token: str) -> bool:
    """Return ``True`` when ``token`` carries the ``kmt_v1.`` stateless member prefix."""
    return token.startswith(f"{MEMBER_TOKEN_PREFIX}.")


def derive_member_signing_key(
    *,
    member_signing_secret: str | None = None,
    api_token: str | None = None,
) -> bytes:
    """Resolve the HMAC-SHA256 signing key for stateless ``kmt_v1.*`` member tokens.

    Precedence:
    1. Explicit ``KALY_MEMBER_SIGNING_SECRET`` (UTF-8 bytes).
    2. Domain-separated ``HMAC-SHA256(api_token, b"kaly-member-token-v1")``.
    3. Ephemeral per-process random 32-byte key in open local dev mode.
    """
    if member_signing_secret:
        return member_signing_secret.encode("utf-8")
    if api_token:
        return hmac.new(
            api_token.encode("utf-8"),
            _KEY_DERIVATION_CONTEXT,
            hashlib.sha256,
        ).digest()
    return _EPHEMERAL_DEV_SIGNING_KEY


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    if not encoded:
        raise ValueError("Empty base64url segment")
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def _sign_claims_segment(signing_key: bytes, claims_b64: str) -> bytes:
    signing_input = f"{MEMBER_TOKEN_PREFIX}.{claims_b64}".encode("ascii")
    return hmac.new(signing_key, signing_input, hashlib.sha256).digest()


def mint_member_token(
    *,
    signing_key: bytes,
    namespace: str = "default",
    actor_kind: str,
    actor_id: str,
    display_name: str | None = None,
    ttl_seconds: int = 3600,
    max_ttl_seconds: int = 86400,
    now: float | None = None,
) -> tuple[str, datetime]:
    """Mint a stateless HMAC-SHA256 ``kmt_v1.*`` member token and return ``(token, expires_at)``.

    Raises:
        ForbiddenError: ``actor_kind == "thread"`` (``thread_impersonation_forbidden``).
        BadRequestError: Empty identity components, ``:`` in ``actor_kind``, or
            ``ttl_seconds`` outside ``[1, max_ttl_seconds]``.
    """
    ns = namespace.strip()
    kind = actor_kind.strip()
    aid = actor_id.strip()
    if not ns or not kind or not aid or ":" in kind:
        raise BadRequestError(
            "namespace, actor_kind (without ':'), and actor_id must be non-empty",
            code="invalid_member_identity",
        )
    if kind == "thread":
        raise ForbiddenError(
            "Cannot mint external member token for internal 'thread' actors",
            code="thread_impersonation_forbidden",
            details={"actor_kind": kind, "actor_id": aid},
        )
    if ttl_seconds < 1 or ttl_seconds > max_ttl_seconds:
        raise BadRequestError(
            f"ttl_seconds must be between 1 and {max_ttl_seconds}",
            code="invalid_ttl",
            details={"ttl_seconds": ttl_seconds, "max_ttl_seconds": max_ttl_seconds},
        )

    now_epoch = time.time() if now is None else now
    exp_epoch = int(now_epoch) + ttl_seconds
    claims: dict[str, Any] = {
        "ns": ns,
        "ak": kind,
        "ai": aid,
        "exp": exp_epoch,
    }
    if display_name is not None:
        cleaned_dn = display_name.strip()
        if cleaned_dn:
            claims["dn"] = cleaned_dn

    claims_bytes = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    claims_b64 = _b64url_encode(claims_bytes)
    sig_b64 = _b64url_encode(_sign_claims_segment(signing_key, claims_b64))
    token = f"{MEMBER_TOKEN_PREFIX}.{claims_b64}.{sig_b64}"
    expires_at = datetime.fromtimestamp(exp_epoch, tz=UTC)
    return token, expires_at


def verify_member_token(
    token: str,
    *,
    signing_key: bytes,
    now: float | None = None,
) -> MemberPrincipal:
    """Verify a stateless ``kmt_v1.*`` member token and return its ``MemberPrincipal``.

    Raises:
        MemberTokenError: With ``status_code=401`` on malformed, tampered, or
            expired tokens, and ``status_code=403`` (``thread_impersonation_forbidden``)
            if the decoded ``ak`` claim is ``"thread"``.
    """
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != MEMBER_TOKEN_PREFIX:
        raise MemberTokenError("Malformed member token")

    claims_b64, sig_b64 = parts[1], parts[2]
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise MemberTokenError("Malformed member token signature") from exc

    expected_sig = _sign_claims_segment(signing_key, claims_b64)
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise MemberTokenError("Invalid member token signature")

    try:
        raw_claims = _b64url_decode(claims_b64)
        claims = json.loads(raw_claims.decode("utf-8"))
    except Exception as exc:
        raise MemberTokenError("Malformed member token claims") from exc

    if not isinstance(claims, dict):
        raise MemberTokenError("Malformed member token claims")

    ns = claims.get("ns")
    ak = claims.get("ak")
    ai = claims.get("ai")
    exp = claims.get("exp")
    dn = claims.get("dn")

    if (
        not isinstance(ns, str)
        or not ns.strip()
        or not isinstance(ak, str)
        or not ak.strip()
        or ":" in ak
        or not isinstance(ai, str)
        or not ai.strip()
        or not isinstance(exp, int)
        or isinstance(exp, bool)
    ):
        raise MemberTokenError("Incomplete member token claims")

    if dn is not None and not isinstance(dn, str):
        raise MemberTokenError("Invalid display_name claim")

    now_epoch = time.time() if now is None else now
    if exp <= int(now_epoch):
        raise MemberTokenError("Member token has expired")

    if ak == "thread":
        raise MemberTokenError(
            "External member authentication cannot impersonate internal 'thread' actors",
            code="thread_impersonation_forbidden",
            status_code=403,
        )

    return MemberPrincipal(
        namespace=ns,
        actor_kind=ak,
        actor_id=ai,
        display_name=dn,
    )


__all__ = [
    "MEMBER_TOKEN_PREFIX",
    "MemberTokenError",
    "derive_member_signing_key",
    "is_member_token",
    "mint_member_token",
    "verify_member_token",
]
