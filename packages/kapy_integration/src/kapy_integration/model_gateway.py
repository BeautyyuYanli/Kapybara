"""ModelGateway SPI implementation reusing direct provider inference in Worker memory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from voltagent.spi import ModelGateway


class KapyModelGateway(ModelGateway):
    """Executes direct LLM calls using ephemeral credentials returned by KapyAdmissionProvider."""

    async def invoke(
        self,
        *,
        provider_config: Mapping[str, Any],
        credentials: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        raise NotImplementedError("KapyModelGateway direct invocation is not yet implemented")
