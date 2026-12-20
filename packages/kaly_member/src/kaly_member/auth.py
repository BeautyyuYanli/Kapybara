"""Authentication credentials for Kaly Channel Member Plane HTTP and WebSocket clients.

Supports both server-minted stateless member tokens (``kmt_v1.*``) and
Control-Plane on-behalf-of delegation (``Authorization`` + ``X-Kaly-Member`` +
``X-Kaly-Namespace``). Credentials are transmitted strictly via HTTP / WebSocket
upgrade headers and never placed in URL query strings.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass


def _extract_token_identity_hint(
    token: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Decode unverified display/routing identity claims from ``kmt_v1.*`` for local matching.

    Never used for authorization (which is verified strictly server-side); used
    solely so ``MemberClient`` knows its own ``actor_kind:actor_id`` for self-echo
    filtering and ``woken_members`` matching.
    """
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != "kmt_v1":
        return None, None, None, None
    try:
        claims_b64 = parts[1]
        padded = claims_b64 + "=" * (-len(claims_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return None, None, None, None
    if not isinstance(claims, dict):
        return None, None, None, None
    ns = claims.get("ns") if isinstance(claims.get("ns"), str) else None
    ak = claims.get("ak") if isinstance(claims.get("ak"), str) else None
    ai = claims.get("ai") if isinstance(claims.get("ai"), str) else None
    dn = claims.get("dn") if isinstance(claims.get("dn"), str) else None
    return ns, ak, ai, dn


@dataclass(frozen=True)
class MemberCredentials:
    """Immutable credentials for authenticating as one Kaly Channel member."""

    mode: str
    member_token: str | None = None
    api_token: str | None = None
    namespace: str | None = None
    actor_kind: str | None = None
    actor_id: str | None = None
    display_name: str | None = None

    @classmethod
    def from_token(cls, member_token: str) -> MemberCredentials:
        """Create credentials backed by a server-minted stateless ``kmt_v1.*`` token."""
        cleaned = member_token.strip()
        if not cleaned:
            raise ValueError("member_token must be non-empty")
        ns, ak, ai, dn = _extract_token_identity_hint(cleaned)
        return cls(
            mode="member_token",
            member_token=cleaned,
            namespace=ns,
            actor_kind=ak,
            actor_id=ai,
            display_name=dn,
        )

    @classmethod
    def on_behalf_of(
        cls,
        *,
        api_token: str | None = None,
        actor_kind: str,
        actor_id: str,
        namespace: str = "default",
        display_name: str | None = None,
    ) -> MemberCredentials:
        """Create Control-Plane on-behalf-of credentials for ``actor_kind:actor_id``."""
        kind = actor_kind.strip()
        aid = actor_id.strip()
        ns = namespace.strip()
        if not kind or ":" in kind or not aid or not ns:
            raise ValueError(
                "actor_kind (without ':'), actor_id, and namespace must be non-empty"
            )
        cleaned_api = api_token.strip() if api_token is not None else None
        cleaned_dn = display_name.strip() if display_name is not None else None
        return cls(
            mode="on_behalf_of",
            api_token=cleaned_api or None,
            namespace=ns,
            actor_kind=kind,
            actor_id=aid,
            display_name=cleaned_dn or None,
        )

    @property
    def actor_compact(self) -> str | None:
        """Return canonical ``actor_kind:actor_id`` string if known locally, else ``None``."""
        if self.actor_kind and self.actor_id:
            return f"{self.actor_kind}:{self.actor_id}"
        return None

    def build_headers(self) -> dict[str, str]:
        """Build per-request HTTP or WebSocket upgrade authentication headers."""
        if self.mode == "member_token":
            assert self.member_token is not None
            return {"Authorization": f"Bearer {self.member_token}"}

        assert self.actor_kind is not None and self.actor_id is not None
        headers: dict[str, str] = {
            "X-Kaly-Member": f"{self.actor_kind}:{self.actor_id}",
            "X-Kaly-Namespace": self.namespace or "default",
        }
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        if self.display_name:
            headers["X-Kaly-Display-Name"] = self.display_name
        return headers


__all__ = ["MemberCredentials"]
