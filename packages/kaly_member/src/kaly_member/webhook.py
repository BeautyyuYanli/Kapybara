"""Constant-time HMAC-SHA256 webhook verification and envelope parsing for ``kaly_member``."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping

from pydantic import ValidationError

from .models import WebhookEventEnvelope, WebhookVerificationError


def sign_webhook_payload(
    secret: str,
    timestamp: str | int,
    raw_body: bytes | str,
) -> str:
    """Compute ``v1=<HMAC-SHA256(secret, f'{timestamp}.{raw_body}')>`` signature."""
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
    signing_input = f"{timestamp}.".encode() + body_bytes
    digest = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_webhook_signature(
    secret: str,
    timestamp: str | int,
    raw_body: bytes | str,
    signature: str,
    *,
    max_age_seconds: float | None = 300.0,
    now_epoch: float | None = None,
) -> bool:
    """Constant-time verify a Kaly webhook ``X-Kaly-Signature`` and timestamp freshness."""
    if not signature.startswith("v1="):
        return False
    if max_age_seconds is not None:
        try:
            ts_val = float(timestamp)
        except (TypeError, ValueError):
            return False
        now = time.time() if now_epoch is None else now_epoch
        if abs(now - ts_val) > max_age_seconds:
            return False
    expected = sign_webhook_payload(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature)


def _lookup_header_ci(headers: Mapping[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for k, v in headers.items():
        if k.lower() == target_lower:
            return v
    return None


def parse_and_verify_webhook(
    *,
    headers: Mapping[str, str],
    raw_body: bytes | str,
    webhook_secret: str | None = None,
    max_age_seconds: float | None = 300.0,
    now_epoch: float | None = None,
) -> WebhookEventEnvelope:
    """Verify optional HMAC signature/timestamp and parse the signed webhook JSON payload.

    Raises:
        WebhookVerificationError: On missing/invalid signature, stale timestamp,
            malformed JSON/schema, or mismatched ``X-Kaly-Message-Id`` header.
    """
    body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body

    if webhook_secret is not None:
        timestamp = _lookup_header_ci(headers, "x-kaly-timestamp")
        signature = _lookup_header_ci(headers, "x-kaly-signature")
        if not timestamp or not signature:
            raise WebhookVerificationError(
                "Missing required X-Kaly-Timestamp or X-Kaly-Signature header"
            )
        if not verify_webhook_signature(
            webhook_secret,
            timestamp,
            body_bytes,
            signature,
            max_age_seconds=max_age_seconds,
            now_epoch=now_epoch,
        ):
            raise WebhookVerificationError("Invalid or expired Kaly webhook signature")

    try:
        decoded = json.loads(body_bytes.decode("utf-8"))
        envelope = WebhookEventEnvelope.model_validate(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise WebhookVerificationError(f"Invalid Kaly webhook payload: {exc}") from exc

    header_msg_id = _lookup_header_ci(headers, "x-kaly-message-id")
    if header_msg_id and header_msg_id.strip() != envelope.message_id:
        raise WebhookVerificationError(
            f"X-Kaly-Message-Id '{header_msg_id}' does not match payload message_id "
            f"'{envelope.message_id}'"
        )

    return envelope


__all__ = [
    "parse_and_verify_webhook",
    "sign_webhook_payload",
    "verify_webhook_signature",
]
