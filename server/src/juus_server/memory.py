"""Pluggable read-only Chronicle memory providers (zero hardcoded private paths)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import httpx

from .config import Settings
from .privacy import MemoryItem, normalize_category

logger = logging.getLogger(__name__)


class ReadOnlyMemoryProvider(Protocol):
    """Read-only context provider interface for Chronicle and local memory sources."""

    @property
    def configured(self) -> bool: ...

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]: ...

    async def aclose(self) -> None: ...


def parse_memory_item(
    raw: Mapping[str, Any], *, default_source: str = "chronicle"
) -> MemoryItem | None:
    """Normalize one untrusted JSON record into a ``MemoryItem``."""
    content = str(raw.get("content") or raw.get("summary") or raw.get("text") or "").strip()
    if not content:
        return None
    item_id = str(raw.get("id") or f"mem:{abs(hash((default_source, content))) % 10**10}")
    category = normalize_category(str(raw.get("category") or raw.get("kind") or "unknown"))
    source = str(raw.get("source") or default_source).strip() or default_source
    conversation_id_raw = raw.get("conversation_id")
    conversation_id = str(conversation_id_raw).strip() if conversation_id_raw else None
    created_at_raw = raw.get("created_at") or raw.get("timestamp")
    created_at = str(created_at_raw).strip() if created_at_raw else None
    raw_tags = raw.get("tags") or ()
    tags = (
        tuple(str(tag).strip() for tag in raw_tags if str(tag).strip())
        if isinstance(raw_tags, list | tuple)
        else ()
    )
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
    return MemoryItem(
        id=item_id,
        content=content,
        category=category,
        source=source,
        conversation_id=conversation_id,
        created_at=created_at,
        tags=tags,
        metadata=dict(metadata),
    )


class NullMemoryProvider:
    """No-op provider used when Chronicle is unconfigured."""

    @property
    def configured(self) -> bool:
        return False

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]:
        del conversation_id, conversation_kind, character_id, query, limit
        return ()

    async def aclose(self) -> None:
        return None


class ChronicleHttpMemoryProvider:
    """Read-only HTTP client for an external Chronicle summary endpoint."""

    def __init__(
        self,
        *,
        api_url: str,
        api_token: str = "",
        timeout_seconds: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_url = api_url.strip()
        self._api_token = api_token.strip()
        self.timeout_seconds = timeout_seconds
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_url)

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]:
        del conversation_id, conversation_kind, character_id
        if not self.configured:
            return ()
        headers = {"Accept": "application/json"}
        if self._api_token:
            headers["Authorization"] = f"Bearer {self._api_token}"
        params: dict[str, Any] = {"limit": max(1, min(int(limit), 50))}
        if query.strip():
            params["q"] = query.strip()[:200]
        try:
            response = await self._client.get(self.api_url, params=params, headers=headers)
            if response.status_code >= 400:
                logger.warning("Chronicle HTTP endpoint returned status %s", response.status_code)
                return ()
            payload = response.json()
        except Exception:
            logger.warning("Chronicle HTTP memory fetch failed; degrading cleanly", exc_info=True)
            return ()

        raw_items: Any
        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, Mapping):
            raw_items = (
                payload.get("items") or payload.get("memories") or payload.get("entries") or []
            )
        else:
            return ()

        parsed: list[MemoryItem] = []
        for entry in raw_items:
            if isinstance(entry, Mapping):
                item = parse_memory_item(entry, default_source="chronicle")
                if item is not None:
                    parsed.append(item)
        return tuple(parsed[:limit])

    async def aclose(self) -> None:
        await self._client.aclose()


class ChronicleFileMemoryProvider:
    """Read-only local JSON/JSONL summary file provider configured exclusively via env vars."""

    def __init__(self, *, summary_file: str | Path) -> None:
        self.path = Path(summary_file)

    @property
    def configured(self) -> bool:
        return bool(str(self.path).strip())

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]:
        del conversation_id, conversation_kind, character_id, query
        if not self.path.is_file():
            return ()
        try:
            raw_text = self.path.read_text(encoding="utf-8")
        except OSError:
            logger.warning("Chronicle summary file unreadable; degrading cleanly", exc_info=True)
            return ()

        records: list[Mapping[str, Any]] = []
        stripped = raw_text.strip()
        if not stripped:
            return ()
        if self.path.suffix.lower() == ".jsonl":
            for line in stripped.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, Mapping):
                    records.append(obj)
        else:
            try:
                loaded = json.loads(stripped)
            except ValueError:
                logger.warning("Chronicle summary JSON invalid; degrading cleanly")
                return ()
            if isinstance(loaded, list):
                records = [item for item in loaded if isinstance(item, Mapping)]
            elif isinstance(loaded, Mapping):
                raw_list = (
                    loaded.get("items") or loaded.get("memories") or loaded.get("entries") or []
                )
                if isinstance(raw_list, list):
                    records = [item for item in raw_list if isinstance(item, Mapping)]

        parsed: list[MemoryItem] = []
        for rec in records:
            item = parse_memory_item(rec, default_source="chronicle")
            if item is not None:
                parsed.append(item)
        return tuple(parsed[: max(1, int(limit))])

    async def aclose(self) -> None:
        return None


class StoreMemoryProvider:
    """Reads persisted memories from ``JuusStore`` (e.g. group-shared or direct-chat notes)."""

    def __init__(self, store: Any) -> None:
        self._store = store

    @property
    def configured(self) -> bool:
        return True

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]:
        del conversation_id, conversation_kind, character_id, query
        rows = self._store.list_memories(limit=max(1, int(limit) * 3))
        items: list[MemoryItem] = []
        for row in rows:
            item = parse_memory_item(row, default_source=str(row.get("source") or "direct_chat"))
            if item is not None:
                items.append(item)
        return tuple(items)

    async def aclose(self) -> None:
        return None


class CompositeMemoryProvider:
    """Aggregates multiple read-only memory providers with ID deduplication."""

    def __init__(self, providers: Sequence[ReadOnlyMemoryProvider]) -> None:
        self._providers = tuple(providers)

    @property
    def configured(self) -> bool:
        return any(provider.configured for provider in self._providers)

    async def fetch_recent_memories(
        self,
        *,
        conversation_id: str,
        conversation_kind: str,
        character_id: str,
        query: str = "",
        limit: int = 8,
    ) -> Sequence[MemoryItem]:
        seen: set[str] = set()
        merged: list[MemoryItem] = []
        for provider in self._providers:
            if not provider.configured:
                continue
            batch = await provider.fetch_recent_memories(
                conversation_id=conversation_id,
                conversation_kind=conversation_kind,
                character_id=character_id,
                query=query,
                limit=limit,
            )
            for item in batch:
                if item.id in seen:
                    continue
                seen.add(item.id)
                merged.append(item)
        return tuple(merged)

    async def aclose(self) -> None:
        for provider in self._providers:
            await provider.aclose()


def build_memory_provider(
    settings: Settings,
    *,
    store: Any | None = None,
) -> ReadOnlyMemoryProvider:
    """Construct the optional Chronicle read-only provider from environment settings."""
    providers: list[ReadOnlyMemoryProvider] = []
    if settings.chronicle_api_url:
        providers.append(
            ChronicleHttpMemoryProvider(
                api_url=settings.chronicle_api_url,
                api_token=settings.chronicle_api_token,
                timeout_seconds=settings.chronicle_timeout_seconds,
            )
        )
    if settings.chronicle_summary_file:
        providers.append(ChronicleFileMemoryProvider(summary_file=settings.chronicle_summary_file))
    if store is not None and providers:
        providers.append(StoreMemoryProvider(store))
    if not providers:
        return NullMemoryProvider()
    if len(providers) == 1:
        return providers[0]
    return CompositeMemoryProvider(providers)
