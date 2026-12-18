"""Self-hosted ntfy wake-up push client and delivery ledger dispatcher.

Privacy & reliability design:
- Push notifications carry only wake-up metadata (character name + delivery ID),
  never private message contents. Clients pull full message bodies from the
  server-side delivery ledger using an immutable cursor and ACK idempotently.
- Redirects are disabled (``follow_redirects=False``) and credentials come only
  from environment variables, never echoed into responses or ledger error text.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from .config import Settings
from .store import JuusStore


@dataclass(frozen=True, slots=True)
class PushPayload:
    """Wake-up-only push envelope (intentionally excludes private message text)."""

    delivery_id: str
    conversation_id: str
    message_id: str
    character_id: str
    character_name: str
    reason: str = "chat"
    priority: int = 3


@dataclass(frozen=True, slots=True)
class PushResult:
    delivered: bool
    channel: str  # "ntfy" | "none"
    status_code: int | None = None
    error: str | None = None


class AsyncPushClient(Protocol):
    @property
    def configured(self) -> bool: ...

    async def send_wakeup(self, payload: PushPayload) -> PushResult: ...

    async def aclose(self) -> None: ...


class NoopPushClient:
    """Fallback when ntfy is not configured; ledger still records pending items for catch-up."""

    @property
    def configured(self) -> bool:
        return False

    async def send_wakeup(self, payload: PushPayload) -> PushResult:
        del payload
        return PushResult(delivered=False, channel="none", error="ntfy push is not configured")

    async def aclose(self) -> None:
        return None


class NtfyPushClient:
    """Async self-hosted ntfy JSON publisher with redirects disabled."""

    def __init__(
        self,
        *,
        base_url: str,
        topic: str,
        token: str = "",
        timeout_seconds: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.topic = topic.strip().strip("/")
        self._token = token.strip()
        self.timeout_seconds = timeout_seconds
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.topic)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def send_wakeup(self, payload: PushPayload) -> PushResult:
        if not self.configured:
            return PushResult(delivered=False, channel="none", error="ntfy push is not configured")

        # Keep companion pings below urgent alarm priority (cap at 3).
        bounded_priority = max(1, min(3, int(payload.priority)))
        body: dict[str, Any] = {
            "topic": self.topic,
            "title": f"啾信 · {payload.character_name}",
            "message": f"收到来自{payload.character_name}的新消息，打开啾信查看（{payload.delivery_id}）。",
            "priority": bounded_priority,
            "tags": ["speech_balloon", "juus"],
        }
        try:
            response = await self._client.post(
                f"{self.base_url}/",
                json=body,
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            return PushResult(
                delivered=False,
                channel="ntfy",
                error=f"ntfy request error: {type(exc).__name__}",
            )

        if 200 <= response.status_code < 300:
            return PushResult(
                delivered=True,
                channel="ntfy",
                status_code=response.status_code,
            )
        return PushResult(
            delivered=False,
            channel="ntfy",
            status_code=response.status_code,
            error=f"ntfy returned HTTP {response.status_code}",
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def build_push_client(settings: Settings) -> AsyncPushClient:
    """Create an ntfy push client from environment settings, or a safe no-op fallback."""
    if not settings.ntfy_configured:
        return NoopPushClient()
    return NtfyPushClient(
        base_url=settings.ntfy_base_url,
        topic=settings.ntfy_topic,
        token=settings.ntfy_token,
        timeout_seconds=settings.ntfy_timeout_seconds,
    )


class DeliveryDispatcher:
    """Coordinates SQLite delivery ledger records and wake-up ntfy pushes."""

    def __init__(self, *, store: JuusStore, push_client: AsyncPushClient) -> None:
        self.store = store
        self.push_client = push_client

    async def dispatch_messages(
        self,
        *,
        device_id: str = "default",
        conversation_id: str,
        message_ids: Sequence[str],
        character_id: str,
        character_name: str,
        reason: str = "chat",
    ) -> tuple[list[dict[str, Any]], PushResult]:
        """Enqueue ledger entries for all bubbles and fire at most one wake-up push."""
        channel = "ntfy" if self.push_client.configured else "none"
        deliveries: list[dict[str, Any]] = []
        for message_id in message_ids:
            entry = self.store.enqueue_delivery(
                device_id=device_id,
                conversation_id=conversation_id,
                message_id=message_id,
                character_id=character_id,
                reason=reason,
                channel=channel,
            )
            deliveries.append(entry)

        if not deliveries:
            return [], PushResult(delivered=False, channel=channel, error="no messages to dispatch")

        if not self.push_client.configured:
            return deliveries, PushResult(
                delivered=False, channel="none", error="ntfy push is not configured"
            )

        lead = deliveries[0]
        result = await self.push_client.send_wakeup(
            PushPayload(
                delivery_id=lead["id"],
                conversation_id=conversation_id,
                message_id=lead["message_id"],
                character_id=character_id,
                character_name=character_name,
                reason=reason,
            )
        )
        updated: list[dict[str, Any]] = []
        for entry in deliveries:
            updated.append(
                self.store.record_delivery_attempt(
                    entry["id"],
                    succeeded=result.delivered,
                    error=result.error,
                )
            )
        return updated, result

    async def retry_pending(
        self,
        *,
        device_id: str | None = None,
        max_attempts: int = 5,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Retry pending or failed wake-up pushes up to ``max_attempts``."""
        candidates = self.store.list_retryable_deliveries(
            device_id=device_id, max_attempts=max_attempts, limit=limit
        )
        if not self.push_client.configured:
            return {
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "pending_candidates": len(candidates),
                "ntfy_configured": False,
            }

        succeeded = 0
        failed = 0
        for entry in candidates:
            char = self.store.get_character(entry["character_id"])
            char_name = char["display_name"] if char else entry["character_id"]
            result = await self.push_client.send_wakeup(
                PushPayload(
                    delivery_id=entry["id"],
                    conversation_id=entry["conversation_id"],
                    message_id=entry["message_id"],
                    character_id=entry["character_id"],
                    character_name=char_name,
                    reason=entry["reason"],
                )
            )
            self.store.record_delivery_attempt(
                entry["id"], succeeded=result.delivered, error=result.error
            )
            if result.delivered:
                succeeded += 1
            else:
                failed += 1

        return {
            "attempted": len(candidates),
            "succeeded": succeeded,
            "failed": failed,
            "pending_candidates": len(candidates),
            "ntfy_configured": True,
        }

    async def aclose(self) -> None:
        await self.push_client.aclose()
