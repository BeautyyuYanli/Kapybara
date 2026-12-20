"""Authenticated Channel member identity (`MemberPrincipal`).

Represents a verified actor scoped to one Kaly ``namespace``. Both external
``/v3/member/*`` callers (via stateless ``kmt_v1.*`` tokens or Control Plane
on-behalf-of delegation) and internal Kaly ``Thread`` runtimes resolve onto this
single immutable identity before entering ``ChannelMemberService``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from kaly.egress.router import ActorRef


@dataclass(frozen=True)
class MemberPrincipal:
    """Verified Channel member identity scoped to a single ``namespace``."""

    namespace: str
    actor_kind: str
    actor_id: str
    display_name: str | None = None

    def compact(self) -> str:
        """Return canonical ``<actor_kind>:<actor_id>`` identifier."""
        return f"{self.actor_kind}:{self.actor_id}"

    def to_actor_ref(self, *, display_name_override: str | None = None) -> ActorRef:
        """Convert this principal into an ``ActorRef`` for message authorship."""
        from kaly.egress.router import ActorRef

        return ActorRef(
            kind=self.actor_kind,
            id=self.actor_id,
            display_name=(
                display_name_override
                if display_name_override is not None
                else self.display_name
            ),
        )


__all__ = ["MemberPrincipal"]
