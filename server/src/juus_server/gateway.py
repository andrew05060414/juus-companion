"""Async OpenAI-compatible gateway client (compatible with local Magpie or any /v1 gateway)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

import httpx

from .config import Settings


class GatewayError(RuntimeError):
    """Raised when an OpenAI-compatible model gateway fails or returns invalid output."""


class GatewayNotConfiguredError(GatewayError):
    """Raised when chat generation is requested before a model gateway is configured."""


class AsyncModelGateway(Protocol):
    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        """Return raw assistant text for one chat completion call."""

    async def aclose(self) -> None:
        """Release any underlying HTTP resources."""


class UnconfiguredGateway:
    """Fallback gateway that lets the server run read-only/admin routes without credentials."""

    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        del messages, metadata, max_tokens, model
        raise GatewayNotConfiguredError(
            "Model gateway is not configured. Set JUUS_MODEL_BASE_URL (or MAGPIE_BASE_URL) and model name in environment variables."
        )

    async def aclose(self) -> None:
        return None


class AsyncOpenAICompatibleGateway:
    """Async ``/v1/chat/completions`` client using ``httpx`` with clean task cancellation."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        timeout_seconds: float = 45.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._api_key = api_key.strip()
        self.timeout_seconds = timeout_seconds
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    def _endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": (model or self.model).strip(),
            "messages": [
                {"role": str(item["role"]), "content": str(item["content"])} for item in messages
            ],
        }
        if max_tokens is not None and max_tokens > 0:
            payload["max_tokens"] = int(max_tokens)
        if metadata:
            payload["metadata"] = {str(k): str(v) for k, v in metadata.items()}

        try:
            response = await self._client.post(
                self._endpoint(),
                json=payload,
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise GatewayError(f"model gateway request failed: {exc}") from exc

        if response.status_code >= 400:
            detail = response.text.strip()[:300]
            raise GatewayError(f"model gateway returned HTTP {response.status_code}: {detail}")

        try:
            body = response.json()
            content = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise GatewayError("model gateway response lacks choices[0].message.content") from exc

        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            combined = "".join(parts).strip()
            if combined:
                return combined
        raise GatewayError("model gateway returned an empty assistant message")

    async def aclose(self) -> None:
        await self._client.aclose()


def build_gateway(settings: Settings) -> AsyncModelGateway:
    """Create an async OpenAI-compatible gateway from ``Settings``."""
    if not settings.gateway_configured:
        return UnconfiguredGateway()
    return AsyncOpenAICompatibleGateway(
        base_url=settings.model_base_url,
        model=settings.model_name,
        api_key=settings.model_api_key,
        timeout_seconds=settings.model_timeout_seconds,
    )
