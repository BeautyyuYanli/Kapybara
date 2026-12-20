"""Stateless HTTP Control Plane (/v3/*), Member Plane (/v3/member/*), and WebSocket streams."""

from __future__ import annotations

from .deps import GatewayDependencies
from .errors import GatewayHTTPError, register_exception_handlers
from .machine_dispatch import (
    MACHINE_RPC_REQUEST_QUEUE,
    MachineCommandDispatcher,
    MachineRpcError,
    MachineRpcMethod,
    MachineRpcRequest,
    MachineRpcResponse,
    RedisMachineCommandDispatcher,
    UnconfiguredMachineCommandDispatcher,
    machine_rpc_reply_key,
)
from .router import create_gateway_router, register_gateway
from .stream import (
    WS_CLOSE_CURSOR_EXPIRED,
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_GOING_AWAY,
    WS_CLOSE_SLOW_CONSUMER,
    WS_CLOSE_UNAUTHORIZED,
    WS_CLOSE_UNSUPPORTED_DATA,
    GatewayStreamRegistry,
    ws_stream_router,
)

__all__ = [
    "MACHINE_RPC_REQUEST_QUEUE",
    "WS_CLOSE_CURSOR_EXPIRED",
    "WS_CLOSE_FORBIDDEN",
    "WS_CLOSE_GOING_AWAY",
    "WS_CLOSE_SLOW_CONSUMER",
    "WS_CLOSE_UNAUTHORIZED",
    "WS_CLOSE_UNSUPPORTED_DATA",
    "GatewayDependencies",
    "GatewayHTTPError",
    "GatewayStreamRegistry",
    "MachineCommandDispatcher",
    "MachineRpcError",
    "MachineRpcMethod",
    "MachineRpcRequest",
    "MachineRpcResponse",
    "RedisMachineCommandDispatcher",
    "UnconfiguredMachineCommandDispatcher",
    "create_gateway_router",
    "machine_rpc_reply_key",
    "register_exception_handlers",
    "register_gateway",
    "ws_stream_router",
]
