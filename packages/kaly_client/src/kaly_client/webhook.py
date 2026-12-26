"""HMAC-SHA256 verification and envelope parsing for Kaly outbound callback webhooks."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


class WebhookVerificationError(ValueError):
    """Raised when an inbound Kaly webhook fails signature, timestamp, or JSON validation."""


@dataclass(frozen=True)
class WebhookEvent:
    """Verified outbound callback envelope delivered by Kaly ``OutboundCallbackWorker``."""

    event_id: str
    event_type: str
    thread_id: str
    payload: dict[str, Any]
    delivery_id: str | None = None
    namespace: str | None = None
    resource_group_id: str | None = None
    seq: int | None = None
    turn_id: str | None = None
    occurred_at: str | None = None
    raw_envelope: dict[str, Any] | None = None


def sign_webhook_payload(secret: str, timestamp: int | str, raw_body: bytes) -> str:
    """Compute Kaly's canonical ``v1=<hmac-sha256>`` webhook signature header value."""
    signing_input = f"{timestamp}.".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_webhook_signature(
    *,
    secret: str,
    timestamp: str,
    raw_body: bytes,
    signature: str,
    max_age_seconds: float = 300.0,
    now_epoch: float | None = None,
) -> bool:
    """Verify ``X-Kaly-Signature: v1=<hex>`` over ``f"{timestamp}.{raw_body}"`` in constant time."""
    if not secret or not signature.startswith("v1="):
        return False
    try:
        ts_val = float(timestamp)
    except ValueError:
        return False
    now = time.time() if now_epoch is None else now_epoch
    if max_age_seconds > 0 and abs(now - ts_val) > max_age_seconds:
        return False
    expected = sign_webhook_payload(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature)


def _lookup_header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, val in headers.items():
        if key.lower() == target:
            return val
    return None


def parse_and_verify_webhook(
    *,
    headers: Mapping[str, str],
    raw_body: bytes,
    secret: str,
    max_age_seconds: float = 300.0,
    now_epoch: float | None = None,
) -> WebhookEvent:
    """Verify Kaly webhook signature headers and return a structured ``WebhookEvent``."""
    timestamp = _lookup_header(headers, "X-Kaly-Timestamp")
    signature = _lookup_header(headers, "X-Kaly-Signature")
    if not timestamp or not signature:
        raise WebhookVerificationError("Missing X-Kaly-Timestamp or X-Kaly-Signature header")

    if not verify_webhook_signature(
        secret=secret,
        timestamp=timestamp,
        raw_body=raw_body,
        signature=signature,
        max_age_seconds=max_age_seconds,
        now_epoch=now_epoch,
    ):
        raise WebhookVerificationError("Invalid or expired Kaly webhook signature")

    try:
        parsed = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WebhookVerificationError(f"Invalid webhook JSON payload: {exc}") from exc
    if not isinstance(parsed, dict):
        raise WebhookVerificationError("Webhook JSON body must be an object")

    event_id = _lookup_header(headers, "X-Kaly-Event-Id") or str(parsed.get("event_id") or "")
    delivery_id = _lookup_header(headers, "X-Kaly-Delivery-Id") or (
        str(parsed["delivery_id"]) if parsed.get("delivery_id") else None
    )
    event_type = str(parsed.get("event_type") or "")
    thread_id = str(parsed.get("thread_id") or "")
    raw_payload = parsed.get("payload")
    payload = dict(raw_payload) if isinstance(raw_payload, dict) else {}

    seq_val = parsed.get("seq")
    return WebhookEvent(
        event_id=event_id,
        event_type=event_type,
        thread_id=thread_id,
        payload=payload,
        delivery_id=delivery_id,
        namespace=str(parsed["namespace"]) if parsed.get("namespace") else None,
        resource_group_id=(
            str(parsed["resource_group_id"]) if parsed.get("resource_group_id") else None
        ),
        seq=seq_val if isinstance(seq_val, int) and not isinstance(seq_val, bool) else None,
        turn_id=str(parsed["turn_id"]) if parsed.get("turn_id") else None,
        occurred_at=str(parsed["occurred_at"]) if parsed.get("occurred_at") else None,
        raw_envelope=dict(parsed),
    )
