"""Worker-side ``/llm/*`` unbuffered HTTP/SSE reverse proxy (Design 06 §1.2, §3.4).

Routes ``/llm/openai/*``, ``/llm/anthropic/*``, and ``/llm/gemini/*`` (plus
``/llm/google/*`` alias) over ``ManagedAsyncClient``:
- Unconditionally strips all sandbox-supplied auth headers (``authorization``,
  ``x-api-key``, ``x-goog-api-key``, ``x-tunnel-token``) and hop-by-hop headers.
- Resolves provider base URLs from ``TunnelContext.runtime_config`` in order:
  1. ``runtime_config["llm"][<provider>]["base_url"]`` (or string value)
  2. ``runtime_config["providers"][<provider>]["base_url"]`` (or string value)
  3. ``runtime_config["<provider>_base_url"]``
  4. ``runtime_config["provider"]["base_url"]`` only when the primary provider
     family matches (``openai`` / ``openai_compatible``, ``anthropic``, or
     ``gemini`` / ``google``)
  5. Built-in default provider URL.
- Resolves ephemeral API keys from ``TunnelContext.ephemeral_credentials`` in order:
  1. ``creds[<provider>]`` (string or mapping with ``api_key``/``token``/``key``)
  2. ``creds["providers"][<provider>]`` or ``creds["llm"][<provider>]``
  3. ``creds["<provider>_api_key"]``
  4. ``creds["provider"]`` or top-level ``creds["api_key"]`` ONLY when
     ``runtime_config["provider"]`` is unset or matches the requested provider
     family (preventing cross-provider credential leakage). Fails closed with
     HTTP ``503`` if no credential resolves.
- Joins base URL + subpath without duplicating a trailing/leading ``/v1`` segment
  (supporting both ``OPENAI_BASE_URL=.../llm/openai`` with ``/v1/...`` and
  ``.../chat/completions``).
- Streams upstream responses unbuffered with ``read=None`` timeout so long-lived
  SSE reasoning streams are never truncated; mid-stream upstream errors after
  headers are sent are re-raised so Reverse-H2 resets the stream cleanly.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx

from voltagent.spi.plumbing import ManagedAsyncClient

from ._asgi import (
    STRIPPED_REQUEST_HEADERS,
    ClientDisconnectedError,
    PayloadTooLargeError,
    filter_request_headers,
    read_bounded_body,
    require_tunnel_context,
    stream_upstream_http,
)
from .context import TunnelContext
from .reverse_h2 import ASGIReceive, ASGISend
from .router import send_json_response

_DEFAULT_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com",
}

_PROVIDER_ALIASES: dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "google": "gemini",
}


def _extract_string_secret(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, Mapping):
        for key in ("api_key", "token", "key"):
            nested = value.get(key)
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return None


def _primary_provider_config(
    ctx: TunnelContext,
    provider: str,
    *,
    allow_untyped: bool,
) -> tuple[Mapping[str, Any] | None, bool]:
    """Return ``(primary_cfg, matches_provider)`` for ``runtime_config["provider"]``."""
    primary_cfg = ctx.runtime_config.get("provider")
    if not isinstance(primary_cfg, Mapping):
        return None, allow_untyped
    primary_type = str(primary_cfg.get("type") or primary_cfg.get("provider") or "").strip().lower()
    if not primary_type:
        return primary_cfg, allow_untyped
    matches = (
        (provider == "openai" and primary_type in ("openai", "openai_compatible"))
        or (provider == "anthropic" and primary_type == "anthropic")
        or (provider == "gemini" and primary_type in ("gemini", "google"))
    )
    return primary_cfg, matches


def _resolve_provider_api_key(ctx: TunnelContext, provider: str) -> str | None:
    creds = ctx.ephemeral_credentials
    aliases = ("gemini", "google") if provider == "gemini" else (provider,)

    for alias in aliases:
        secret = _extract_string_secret(creds.get(alias))
        if secret:
            return secret

    for section_key in ("providers", "llm"):
        section = creds.get(section_key)
        if isinstance(section, Mapping):
            for alias in aliases:
                secret = _extract_string_secret(section.get(alias))
                if secret:
                    return secret

    for alias in aliases:
        secret = _extract_string_secret(creds.get(f"{alias}_api_key"))
        if secret:
            return secret

    _, primary_matches = _primary_provider_config(ctx, provider, allow_untyped=True)
    if primary_matches:
        secret = _extract_string_secret(creds.get("provider"))
        if secret:
            return secret
        secret = _extract_string_secret(creds.get("api_key"))
        if secret:
            return secret

    return None


def _resolve_provider_base_url(ctx: TunnelContext, provider: str) -> str:
    cfg = ctx.runtime_config
    aliases = ("gemini", "google") if provider == "gemini" else (provider,)

    for section_key in ("llm", "providers"):
        section = cfg.get(section_key)
        if isinstance(section, Mapping):
            for alias in aliases:
                entry = section.get(alias)
                if isinstance(entry, Mapping) and isinstance(entry.get("base_url"), str):
                    val = entry["base_url"].strip()
                    if val:
                        return val.rstrip("/")
                elif isinstance(entry, str) and entry.strip():
                    return entry.strip().rstrip("/")

    for alias in aliases:
        direct = cfg.get(f"{alias}_base_url")
        if isinstance(direct, str) and direct.strip():
            return direct.strip().rstrip("/")

    primary_cfg, matches = _primary_provider_config(ctx, provider, allow_untyped=False)
    if matches and primary_cfg is not None:
        primary_base = primary_cfg.get("base_url")
        if isinstance(primary_base, str) and primary_base.strip():
            return primary_base.strip().rstrip("/")

    return _DEFAULT_BASE_URLS[provider]


def _resolve_anthropic_version(ctx: TunnelContext) -> str:
    for section_key in ("llm", "providers"):
        section = ctx.runtime_config.get(section_key)
        if isinstance(section, Mapping):
            entry = section.get("anthropic")
            if isinstance(entry, Mapping) and isinstance(entry.get("anthropic_version"), str):
                return entry["anthropic_version"]
    primary = ctx.runtime_config.get("provider")
    if isinstance(primary, Mapping) and isinstance(primary.get("anthropic_version"), str):
        return primary["anthropic_version"]
    return "2023-06-01"


def _join_provider_url(base_url: str, subpath: str, query_string: bytes) -> str:
    clean_base = base_url.rstrip("/")
    clean_sub = subpath if subpath.startswith("/") else f"/{subpath}"
    # Avoid duplicating /v1 when OPENAI_BASE_URL is .../llm/openai and SDK appends /v1/...
    if clean_base.endswith("/v1") and (clean_sub == "/v1" or clean_sub.startswith("/v1/")):
        clean_sub = clean_sub.removeprefix("/v1") or "/"
    url = f"{clean_base}{clean_sub}"
    if query_string:
        url = f"{url}?{query_string.decode('latin-1')}"
    return url


class LlmProxyApp:
    """Unbuffered ASGI reverse proxy for ``/llm/{openai,anthropic,gemini,google}/*``.

    Uses ``httpx.Timeout(None, connect=10.0, write=timeout_seconds, pool=10.0)``
    on owned clients so long-lived SSE token streams are never terminated by an
    idle read timer while connection establishment and request writes stay bounded.
    """

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        max_request_body_bytes: int = 16 * 1024 * 1024,
        timeout_seconds: float = 300.0,
    ) -> None:
        self._max_request_body_bytes = max_request_body_bytes
        self._http = ManagedAsyncClient(
            client=client,
            timeout=httpx.Timeout(None, connect=10.0, write=timeout_seconds, pool=10.0),
        )

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: ASGIReceive,
        send: ASGISend,
    ) -> None:
        ctx = await require_tunnel_context(scope, send)
        if ctx is None:
            return

        path = str(scope.get("path") or "")
        if not path.startswith("/llm/"):
            await send_json_response(
                send, 404, {"error": "not_found", "message": f"invalid llm route: {path}"}
            )
            return

        remainder = path.removeprefix("/llm/")
        provider_raw, _, subpath = remainder.partition("/")
        provider = _PROVIDER_ALIASES.get(provider_raw.lower())
        if provider is None:
            await send_json_response(
                send,
                404,
                {
                    "error": "unknown_provider",
                    "message": f"unsupported LLM provider '{provider_raw}'",
                },
            )
            return

        api_key = _resolve_provider_api_key(ctx, provider)
        if not api_key:
            await send_json_response(
                send,
                503,
                {
                    "error": "credentials_unavailable",
                    "message": f"ephemeral credentials unavailable for provider '{provider}'",
                },
            )
            return

        try:
            body = await read_bounded_body(receive, self._max_request_body_bytes)
        except ClientDisconnectedError:
            return
        except PayloadTooLargeError:
            await send_json_response(
                send,
                413,
                {
                    "error": "payload_too_large",
                    "message": f"LLM request body exceeds {self._max_request_body_bytes} bytes",
                },
            )
            return

        base_url = _resolve_provider_base_url(ctx, provider)
        query_bytes = bytes(scope.get("query_string") or b"")
        target_url = _join_provider_url(base_url, f"/{subpath}" if subpath else "/", query_bytes)

        upstream_headers = filter_request_headers(scope, STRIPPED_REQUEST_HEADERS)
        has_anthropic_version = "anthropic-version" in upstream_headers
        # Prevent upstream gzip compression so SSE chunks stream unbuffered.
        upstream_headers["accept-encoding"] = "identity"

        if provider == "openai":
            upstream_headers["authorization"] = f"Bearer {api_key}"
        elif provider == "anthropic":
            upstream_headers["x-api-key"] = api_key
            if not has_anthropic_version:
                upstream_headers["anthropic-version"] = _resolve_anthropic_version(ctx)
        elif provider == "gemini":
            upstream_headers["x-goog-api-key"] = api_key

        method = str(scope.get("method") or "POST").upper()
        await stream_upstream_http(
            self._http.get(),
            method=method,
            target_url=target_url,
            headers=upstream_headers,
            body=body,
            send=send,
            error_label="LLM upstream",
        )

    async def aclose(self) -> None:
        """Close the owned HTTP client pool (never closes caller-injected clients)."""
        await self._http.aclose()


__all__ = ["LlmProxyApp"]
