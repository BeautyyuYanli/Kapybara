"""Independent Kapy Outbound SPI integration package loaded by VoltAgent at startup."""

from .adapter import build_adapter
from .config import KapyIntegrationSettings

__all__ = ["KapyIntegrationSettings", "build_adapter"]
