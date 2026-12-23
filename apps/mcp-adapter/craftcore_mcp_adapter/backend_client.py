"""Loopback HTTP client over the already-running CraftCore backend's
existing REST API.

Per docs/decisions/craftcore-mcp-integration-phase1-adr.md SS5.2/SS5.6:
this module owns no domain logic, no persistence, and no execution of its
own. Every method here is a direct, unmodified call to one existing
backend endpoint -- the same endpoints and shapes the browser frontend
already uses -- never a reimplementation of what that endpoint does.
"""

from __future__ import annotations

from typing import Any

import httpx


class BackendError(RuntimeError):
    """Raised when the CraftCore backend returns a non-2xx response.

    Carries the backend's own status code and error detail through
    unchanged, rather than translating it into a new, adapter-specific
    error taxonomy.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(f"CraftCore backend returned HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail


class BackendClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # Domain calls use TCP. The separate bootstrap caller supplies only
        # the peer-checked UDS transport and closes it in its own event loop.
        # Tests can also supply httpx.MockTransport.
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_bootstrap_snapshot(self) -> dict:
        """Internal transport caller only; bounded body and fixed redacted errors."""
        import json
        async with self._client.stream("GET", "/mcp-snapshot") as response:
            if response.status_code != 200:
                raise RuntimeError("MCP bootstrap refused.")
            data=bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data)>262144:
                    raise RuntimeError("MCP bootstrap refused.")
            try:
                return json.loads(data)
            except (ValueError,UnicodeError):
                raise RuntimeError("MCP bootstrap refused.") from None

    async def get_json(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        response = await self._client.get(path, params=_clean(params))
        return self._parse_json(response)

    async def get_bytes(self, path: str, *, params: dict[str, Any] | None = None) -> tuple[bytes, str]:
        response = await self._client.get(path, params=_clean(params))
        self._raise_for_status(response)
        return response.content, response.headers.get("content-type", "application/octet-stream")

    async def post_json(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._client.post(path, json=json, params=_clean(params))
        return self._parse_json(response)

    async def patch_json(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        response = await self._client.patch(path, json=json, params=_clean(params))
        return self._parse_json(response)

    async def post_multipart(
        self,
        path: str,
        *,
        data: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]],
    ) -> Any:
        response = await self._client.post(path, data=_clean(data), files=files)
        return self._parse_json(response)

    def _parse_json(self, response: httpx.Response) -> Any:
        self._raise_for_status(response)
        if not response.content:
            return None
        return response.json()

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        detail = response.text
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and "detail" in payload:
            detail = str(payload["detail"])
        raise BackendError(response.status_code, detail)


def _clean(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop None entries so optional query/form parameters are omitted
    entirely rather than sent as the literal string "None"."""
    if values is None:
        return None
    return {key: value for key, value in values.items() if value is not None}
