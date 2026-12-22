"""FastAPI application factory for the Juus Companion v0.5 brain service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .azurpilot import (
    AzurPilotMcpCallError,
    AzurPilotMcpClient,
    AzurPilotPatrolInspector,
    AzurPilotPermissionError,
    AzurPilotSecurityGate,
    McpToolCaller,
)
from .chat_engine import ChatEngine, GroupSpeakerSelector, format_sse_event
from .config import Settings
from .director import RuleBasedGroupDirector
from .game_status import AzurPilotStatusReader, GameStatusReader
from .gateway import AsyncModelGateway, UnconfiguredGateway, build_gateway
from .memory import ReadOnlyMemoryProvider, build_memory_provider
from .privacy import filter_memories_for_context, format_memory_prompt_note
from .proactive import ProactiveEngine, ProactiveTrigger
from .push import AsyncPushClient, DeliveryDispatcher, build_push_client
from .schedule import ScheduleEngine
from .store import ConflictError, JuusStore, NotFoundError, StoreError

_AVATAR_EXTENSIONS = (".png", ".webp", ".jpg", ".jpeg")


class GroupCreateRequest(BaseModel):
    title: str = Field(default="", max_length=80)
    character_ids: list[str] = Field(min_length=2, max_length=5)


class MemberAddRequest(BaseModel):
    character_id: str = Field(min_length=1, max_length=64)


class SendMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    reply_to_message_id: str | None = None
    mentions: list[str] = Field(default_factory=list)


class MarkReadRequest(BaseModel):
    message_ids: list[str] | None = None


class SecretaryUpdateRequest(BaseModel):
    character_id: str = Field(min_length=1, max_length=64)
    duty_mode: str | None = Field(default=None, max_length=40)
    notes: str | None = Field(default=None, max_length=500)


class SettingsPatchRequest(BaseModel):
    debounce_ms: int | None = Field(default=None, ge=0, le=30000)
    typing_ms_per_char: float | None = Field(default=None, ge=0.0, le=500.0)
    max_bubbles: int | None = Field(default=None, ge=1, le=4)
    max_bubble_chars: int | None = Field(default=None, ge=8, le=200)
    theme: str | None = Field(default=None, max_length=40)
    troubleshooting_mode: bool | None = None


class AzurPilotInvokeRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=128)
    character_id: str = Field(min_length=1, max_length=64)
    tool_name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=500)


class ApprovalDecisionRequest(BaseModel):
    confirm_high_risk: bool = False
    note: str = Field(default="", max_length=500)


class PatrolInspectRequest(BaseModel):
    device_id: str = Field(default="default", min_length=1, max_length=64)


class RelationshipUpdateRequest(BaseModel):
    warmth: float | None = Field(default=None, ge=0.0, le=1.0)
    banter: float | None = Field(default=None, ge=0.0, le=1.0)
    shared_memes: list[str] | None = Field(default=None, max_length=8)


class ProactiveConfigPatchRequest(BaseModel):
    enabled: bool | None = None
    daily_limit: int | None = Field(default=None, ge=0, le=20)
    base_cooldown_minutes: int | None = Field(default=None, ge=1, le=1440)
    dnd_start: str | None = Field(default=None, max_length=5)
    dnd_end: str | None = Field(default=None, max_length=5)
    allowed_reasons: list[str] | None = None


class ProactiveTriggerRequest(BaseModel):
    character_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=64)
    detail: str = Field(min_length=1, max_length=500)
    conversation_id: str | None = Field(default=None, max_length=128)
    device_id: str = Field(default="default", min_length=1, max_length=64)


class DeliveryAckBatchRequest(BaseModel):
    device_id: str = Field(default="default", min_length=1, max_length=64)
    delivery_ids: list[str] | None = None
    up_to_seq: int | None = Field(default=None, ge=1)


class DeliveryRetryRequest(BaseModel):
    device_id: str | None = Field(default=None, max_length=64)
    max_attempts: int = Field(default=5, ge=1, le=20)
    limit: int = Field(default=50, ge=1, le=200)


def _resolve_avatar_file(
    avatars_dir: Path, character_id: str, preferred_filename: str
) -> Path | None:
    if not avatars_dir.exists() or not avatars_dir.is_dir():
        return None
    root = avatars_dir.resolve()
    candidates = [preferred_filename, *(f"{character_id}{ext}" for ext in _AVATAR_EXTENSIONS)]
    seen: set[str] = set()
    for name in candidates:
        if not name or name in seen or "/" in name or "\\" in name or ".." in name:
            continue
        seen.add(name)
        candidate = (root / name).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            return candidate
    return None


def _decorate_character(
    character: dict[str, Any],
    avatars_dir: Path,
    *,
    schedule_engine: ScheduleEngine | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    avatar_file = _resolve_avatar_file(
        avatars_dir, character["id"], character.get("avatar_filename", "")
    )
    payload: dict[str, Any] = {
        **character,
        "avatar_url": f"/api/v1/characters/{character['id']}/avatar",
        "has_avatar": avatar_file is not None,
    }
    if schedule_engine is not None:
        payload["schedule_status"] = schedule_engine.snapshot(character["id"], now).to_dict()
    return payload


def create_app(
    *,
    settings: Settings | None = None,
    store: JuusStore | None = None,
    gateway: AsyncModelGateway | None = None,
    speaker_selector: GroupSpeakerSelector | None = None,
    director: RuleBasedGroupDirector | None = None,
    schedule_engine: ScheduleEngine | None = None,
    push_client: AsyncPushClient | None = None,
    game_status: GameStatusReader | None = None,
    azurpilot_client: McpToolCaller | None = None,
    azurpilot_gate: AzurPilotSecurityGate | None = None,
    azurpilot_inspector: AzurPilotPatrolInspector | None = None,
    memory_provider: ReadOnlyMemoryProvider | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Create a configured Juus Companion v0.5 FastAPI application."""
    runtime_settings = settings or Settings.from_env_lenient()
    owns_store = store is None
    runtime_store = store or JuusStore(
        runtime_settings.sqlite_path,
        default_settings={
            "debounce_ms": runtime_settings.debounce_ms,
            "typing_ms_per_char": runtime_settings.typing_ms_per_char,
            "max_bubbles": runtime_settings.max_bubbles,
            "max_bubble_chars": runtime_settings.max_bubble_chars,
        },
    )
    runtime_gateway = gateway or build_gateway(runtime_settings)
    runtime_clock = clock or (lambda: datetime.now(timezone.utc))
    runtime_schedule = schedule_engine or ScheduleEngine(
        seed_salt=runtime_settings.schedule_seed,
        tz_name=runtime_settings.timezone,
    )
    runtime_director = director or RuleBasedGroupDirector(schedule_engine=runtime_schedule)
    runtime_push = push_client or build_push_client(runtime_settings)
    dispatcher = DeliveryDispatcher(store=runtime_store, push_client=runtime_push)
    runtime_game_status = game_status
    if runtime_game_status is None and runtime_settings.azurpilot_mcp_url:
        runtime_game_status = AzurPilotStatusReader(
            url=runtime_settings.azurpilot_mcp_url,
            instance=runtime_settings.azurpilot_instance,
            token=runtime_settings.azurpilot_mcp_token,
            timeout_seconds=runtime_settings.azurpilot_timeout_seconds,
        )
    runtime_mcp_client = azurpilot_client
    if runtime_mcp_client is None and runtime_settings.azurpilot_mcp_url:
        runtime_mcp_client = AzurPilotMcpClient(
            url=runtime_settings.azurpilot_mcp_url,
            instance=runtime_settings.azurpilot_instance,
            token=runtime_settings.azurpilot_mcp_token,
            timeout_seconds=runtime_settings.azurpilot_timeout_seconds,
        )
    runtime_memory_provider = (
        memory_provider
        if memory_provider is not None
        else build_memory_provider(runtime_settings, store=runtime_store)
    )
    engine = ChatEngine(
        store=runtime_store,
        gateway=runtime_gateway,
        speaker_selector=speaker_selector,
        director=runtime_director,
        schedule_engine=runtime_schedule,
        game_status=runtime_game_status,
        memory_provider=runtime_memory_provider,
        clock=runtime_clock,
    )
    proactive_engine = ProactiveEngine(
        store=runtime_store,
        gateway=runtime_gateway,
        schedule_engine=runtime_schedule,
        dispatcher=dispatcher,
        event_hub=engine.events,
        clock=runtime_clock,
    )
    runtime_azurpilot_gate = azurpilot_gate
    if runtime_azurpilot_gate is None and runtime_mcp_client is not None:
        runtime_azurpilot_gate = AzurPilotSecurityGate(
            store=runtime_store,
            mcp_client=runtime_mcp_client,
            event_hub=engine.events,
            clock=runtime_clock,
        )
    if runtime_azurpilot_gate is not None:
        if runtime_azurpilot_gate.events is None:
            runtime_azurpilot_gate.events = engine.events
        engine.azurpilot_gate = runtime_azurpilot_gate
    runtime_inspector = azurpilot_inspector
    if runtime_inspector is None and runtime_azurpilot_gate is not None:
        runtime_inspector = AzurPilotPatrolInspector(
            store=runtime_store,
            mcp_client=runtime_azurpilot_gate.mcp_client,
            proactive_engine=proactive_engine,
            oil_low_threshold=runtime_settings.azurpilot_oil_low_threshold,
            coin_low_threshold=runtime_settings.azurpilot_coin_low_threshold,
            interval_seconds=runtime_settings.azurpilot_inspect_interval_seconds,
            clock=runtime_clock,
        )
    avatars_dir = runtime_settings.avatars_path

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if runtime_inspector is not None:
            runtime_inspector.start()
        try:
            yield
        finally:
            if runtime_inspector is not None:
                await runtime_inspector.stop()
            await engine.shutdown()
            await dispatcher.aclose()
            if owns_store:
                runtime_store.close()

    app = FastAPI(
        title="Juus Companion Brain Service",
        version="0.5.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(runtime_settings.cors_origins),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "Accept"],
    )

    # Expose handles for programmatic access and tests.
    app.state.settings = runtime_settings
    app.state.store = runtime_store
    app.state.engine = engine
    app.state.schedule = runtime_schedule
    app.state.director = runtime_director
    app.state.dispatcher = dispatcher
    app.state.proactive = proactive_engine
    app.state.azurpilot_gate = runtime_azurpilot_gate
    app.state.azurpilot_inspector = runtime_inspector
    app.state.memory_provider = runtime_memory_provider

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _handle_conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(StoreError)
    async def _handle_store_error(_request: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.exception_handler(AzurPilotPermissionError)
    async def _handle_azurpilot_permission(
        _request: Request, exc: AzurPilotPermissionError
    ) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": exc.message, "code": exc.code})

    @app.exception_handler(AzurPilotMcpCallError)
    async def _handle_azurpilot_mcp_error(
        _request: Request, exc: AzurPilotMcpCallError
    ) -> JSONResponse:
        return JSONResponse(status_code=502, content={"detail": str(exc), "code": "mcp_error"})

    # ------------------------------------------------------------------
    # Health & Bootstrap
    # ------------------------------------------------------------------
    def _is_gateway_configured() -> bool:
        return not isinstance(runtime_gateway, UnconfiguredGateway)

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "0.5.0",
            "environment": runtime_settings.environment,
            "gateway_configured": _is_gateway_configured(),
            "ntfy_configured": runtime_push.configured,
            "azurpilot_configured": runtime_azurpilot_gate is not None,
            "chronicle_configured": runtime_memory_provider.configured,
            "timezone": runtime_settings.timezone,
            "model_name": runtime_settings.model_name,
            "database": "sqlite",
        }

    @app.get("/api/v1/bootstrap")
    async def bootstrap() -> dict[str, Any]:
        now = runtime_clock()
        characters = [
            _decorate_character(char, avatars_dir, schedule_engine=runtime_schedule, now=now)
            for char in runtime_store.list_characters()
        ]
        conversations = runtime_store.list_conversations()
        secretary = runtime_store.get_secretary_state()
        cfg = runtime_store.get_settings()
        return {
            "characters": characters,
            "conversations": conversations,
            "secretary": secretary,
            "settings": cfg,
            "pending_approvals": runtime_store.list_mcp_approvals(status="pending", limit=50),
            "gateway_configured": _is_gateway_configured(),
            "ntfy_configured": runtime_push.configured,
            "azurpilot_configured": runtime_azurpilot_gate is not None,
            "chronicle_configured": runtime_memory_provider.configured,
            "model_name": runtime_settings.model_name,
        }

    # ------------------------------------------------------------------
    # Characters & Local Avatars
    # ------------------------------------------------------------------
    @app.get("/api/v1/characters")
    async def list_characters() -> list[dict[str, Any]]:
        now = runtime_clock()
        return [
            _decorate_character(char, avatars_dir, schedule_engine=runtime_schedule, now=now)
            for char in runtime_store.list_characters()
        ]

    @app.get("/api/v1/characters/{character_id}")
    async def get_character(character_id: str) -> dict[str, Any]:
        char = runtime_store.get_character(character_id)
        if char is None:
            raise NotFoundError(f"unknown character: {character_id}")
        return _decorate_character(
            char, avatars_dir, schedule_engine=runtime_schedule, now=runtime_clock()
        )

    @app.get("/api/v1/characters/{character_id}/schedule")
    async def get_character_schedule(
        character_id: str,
        at: str | None = Query(default=None),
    ) -> dict[str, Any]:
        if runtime_store.get_character(character_id) is None:
            raise NotFoundError(f"unknown character: {character_id}")
        if at:
            try:
                target_dt = datetime.fromisoformat(at)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"invalid ISO timestamp: {at}") from exc
        else:
            target_dt = runtime_clock()
        local_dt = runtime_schedule.to_local(target_dt)
        blocks = runtime_schedule.daily_blocks(character_id, local_dt.date())
        snapshot = runtime_schedule.snapshot(character_id, target_dt)
        return {
            "character_id": character_id,
            "date": local_dt.date().isoformat(),
            "timezone": runtime_settings.timezone,
            "current": snapshot.to_dict(),
            "blocks": [block.to_dict() for block in blocks],
        }

    @app.get("/api/v1/characters/{character_id}/avatar")
    async def get_character_avatar(character_id: str) -> Response:
        char = runtime_store.get_character(character_id)
        if char is None:
            raise NotFoundError(f"unknown character: {character_id}")
        avatar_file = _resolve_avatar_file(
            avatars_dir, character_id, char.get("avatar_filename", "")
        )
        if avatar_file is None:
            raise HTTPException(
                status_code=404,
                detail=f"local avatar not found in {runtime_settings.avatars_dir} for {character_id}",
            )
        return FileResponse(avatar_file)

    # ------------------------------------------------------------------
    # Conversations & Group Memberships
    # ------------------------------------------------------------------
    @app.get("/api/v1/conversations")
    async def list_conversations() -> list[dict[str, Any]]:
        return runtime_store.list_conversations()

    @app.post("/api/v1/conversations", status_code=201)
    async def create_group_conversation(body: GroupCreateRequest) -> dict[str, Any]:
        return runtime_store.create_group_conversation(
            title=body.title, character_ids=body.character_ids
        )

    @app.get("/api/v1/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str) -> dict[str, Any]:
        conv = runtime_store.get_conversation(conversation_id)
        if conv is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")
        return conv

    @app.post("/api/v1/conversations/{conversation_id}/memberships", status_code=201)
    async def add_group_member(conversation_id: str, body: MemberAddRequest) -> dict[str, Any]:
        added = runtime_store.add_group_member(conversation_id, body.character_id)
        runtime_director.prefix_cache.invalidate_conversation(conversation_id)
        return added

    @app.delete(
        "/api/v1/conversations/{conversation_id}/memberships/{character_id}",
        status_code=204,
    )
    async def remove_group_member(conversation_id: str, character_id: str) -> Response:
        runtime_store.remove_group_member(conversation_id, character_id)
        runtime_director.prefix_cache.invalidate_conversation(conversation_id)
        return Response(status_code=204)

    # ------------------------------------------------------------------
    # Messages, Read Receipts, Search, Clear & Export
    # ------------------------------------------------------------------
    @app.get("/api/v1/conversations/{conversation_id}/messages")
    async def list_messages(
        conversation_id: str,
        after: int | None = Query(default=None, ge=0),
        before: int | None = Query(default=None, ge=1),
        latest: bool = Query(default=False),
        limit: int = Query(default=50, ge=1, le=200),
        q: str | None = Query(default=None, max_length=120),
    ) -> dict[str, Any]:
        return runtime_store.list_messages(
            conversation_id,
            after_seq=after,
            before_seq=before,
            latest=latest,
            limit=limit,
            query=q,
        )

    @app.delete("/api/v1/conversations/{conversation_id}/messages")
    async def clear_messages(conversation_id: str) -> dict[str, Any]:
        await engine.cancel_conversation(conversation_id)
        cleared = runtime_store.clear_conversation_messages(conversation_id)
        return {"conversation_id": conversation_id, "cleared": cleared}

    @app.get("/api/v1/conversations/{conversation_id}/export")
    async def export_conversation(conversation_id: str) -> dict[str, Any]:
        return runtime_store.export_conversation(conversation_id)

    @app.post("/api/v1/conversations/{conversation_id}/read")
    async def mark_read(
        conversation_id: str, body: MarkReadRequest | None = None
    ) -> dict[str, Any]:
        message_ids = body.message_ids if body is not None else None
        marked = runtime_store.mark_messages_read(
            conversation_id, message_ids=message_ids, role_filter="assistant"
        )
        conv = runtime_store.get_conversation(conversation_id)
        unread_count = conv["unread_count"] if conv is not None else 0
        if marked:
            engine.events.publish(
                "read",
                {
                    "conversation_id": conversation_id,
                    "message_ids": marked,
                    "reader": "commander",
                },
            )
        return {"read_message_ids": marked, "unread_count": unread_count}

    @app.post("/api/v1/conversations/{conversation_id}/messages", status_code=201)
    async def send_message(
        conversation_id: str,
        body: SendMessageRequest,
        request: Request,
        wait: bool = Query(default=False),
        stream: bool = Query(default=False),
    ) -> Response:
        accept = request.headers.get("accept", "")
        wants_sse = stream or ("text/event-stream" in accept.lower())

        if wants_sse:
            # Subscribe BEFORE enqueuing so no event (user_message/read/typing/bubble) is missed.
            queue = engine.events.subscribe(conversation_id)
            try:
                user_msg = await engine.enqueue_user_message(
                    conversation_id=conversation_id,
                    content=body.content,
                    reply_to_message_id=body.reply_to_message_id,
                    mentions=body.mentions,
                )
            except ValueError as exc:
                engine.events.unsubscribe(queue, conversation_id)
                if isinstance(exc, NotFoundError):
                    raise
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception:
                engine.events.unsubscribe(queue, conversation_id)
                raise

            my_msg_id = str(user_msg["id"])
            stream_timeout = max(30.0, runtime_settings.model_timeout_seconds + 5.0)

            async def _turn_stream() -> AsyncIterator[str]:
                try:
                    while True:
                        try:
                            item = await asyncio.wait_for(queue.get(), timeout=stream_timeout)
                        except asyncio.TimeoutError:
                            yield format_sse_event(
                                "error",
                                {
                                    "conversation_id": conversation_id,
                                    "user_message_ids": [my_msg_id],
                                    "code": "TimeoutError",
                                    "message": "turn stream timed out",
                                },
                            )
                            break
                        event_name = item["event"]
                        data = item["data"]
                        if event_name == "user_message":
                            if str(data.get("message", {}).get("id", "")) != my_msg_id:
                                continue
                        else:
                            event_user_ids = data.get("user_message_ids")
                            # Ignore events belonging strictly to an earlier turn that does not
                            # cover this request's message (e.g. old turn cancelled by barge-in).
                            if event_user_ids is not None and my_msg_id not in event_user_ids:
                                continue
                        yield format_sse_event(event_name, data)
                        if event_name in {"turn_done", "turn_cancelled", "error"}:
                            break
                finally:
                    engine.events.unsubscribe(queue, conversation_id)

            return StreamingResponse(
                _turn_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        try:
            if wait:
                user_msg, outcome = await engine.send_and_wait(
                    conversation_id=conversation_id,
                    content=body.content,
                    reply_to_message_id=body.reply_to_message_id,
                    mentions=body.mentions,
                )
                return JSONResponse(
                    status_code=201,
                    content={
                        "message": user_msg,
                        "turn_id": outcome.turn_id if outcome else None,
                        "turn_status": outcome.status if outcome else "completed",
                        "assistant_messages": outcome.assistant_messages if outcome else [],
                        "error": outcome.error if outcome else None,
                    },
                )

            user_msg = await engine.enqueue_user_message(
                conversation_id=conversation_id,
                content=body.content,
                reply_to_message_id=body.reply_to_message_id,
                mentions=body.mentions,
            )
        except ValueError as exc:
            if isinstance(exc, NotFoundError):
                raise
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return JSONResponse(
            status_code=201,
            content={
                "message": user_msg,
                "turn_status": "queued",
                "debounce_ms": engine.current_debounce_ms(),
            },
        )

    # ------------------------------------------------------------------
    # Persistent SSE Streams
    # ------------------------------------------------------------------
    @app.get("/api/v1/conversations/{conversation_id}/events")
    async def conversation_events(conversation_id: str) -> StreamingResponse:
        if runtime_store.get_conversation(conversation_id) is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")
        return StreamingResponse(
            engine.events.iter_sse(conversation_id),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/events")
    async def global_events() -> StreamingResponse:
        return StreamingResponse(
            engine.events.iter_sse(None),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------------
    # Secretary State & Settings
    # ------------------------------------------------------------------
    @app.get("/api/v1/secretary")
    async def get_secretary() -> dict[str, Any]:
        state = runtime_store.get_secretary_state()
        char = runtime_store.get_character(state["character_id"])
        return {
            **state,
            "character": _decorate_character(char, avatars_dir) if char else None,
        }

    @app.put("/api/v1/secretary")
    async def update_secretary(body: SecretaryUpdateRequest) -> dict[str, Any]:
        state = runtime_store.set_secretary_state(
            body.character_id, duty_mode=body.duty_mode, notes=body.notes
        )
        char = runtime_store.get_character(state["character_id"])
        return {
            **state,
            "character": _decorate_character(char, avatars_dir) if char else None,
        }

    @app.get("/api/v1/settings")
    async def get_settings() -> dict[str, Any]:
        return {
            **runtime_store.get_settings(),
            "gateway_configured": _is_gateway_configured(),
            "ntfy_configured": runtime_push.configured,
            "azurpilot_configured": runtime_azurpilot_gate is not None,
            "chronicle_configured": runtime_memory_provider.configured,
            "model_name": runtime_settings.model_name,
        }

    @app.patch("/api/v1/settings")
    async def patch_settings(body: SettingsPatchRequest) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True)
        updated = runtime_store.update_settings(patch) if patch else runtime_store.get_settings()
        return {
            **updated,
            "gateway_configured": _is_gateway_configured(),
            "ntfy_configured": runtime_push.configured,
            "azurpilot_configured": runtime_azurpilot_gate is not None,
            "chronicle_configured": runtime_memory_provider.configured,
            "model_name": runtime_settings.model_name,
        }

    # ------------------------------------------------------------------
    # Lightweight Inter-Character Relationships
    # ------------------------------------------------------------------
    @app.get("/api/v1/relationships")
    async def list_relationships() -> list[dict[str, Any]]:
        return runtime_store.list_relationships()

    @app.put("/api/v1/relationships/{char_a}/{char_b}")
    async def upsert_relationship(
        char_a: str, char_b: str, body: RelationshipUpdateRequest
    ) -> dict[str, Any]:
        return runtime_store.upsert_relationship(
            char_a,
            char_b,
            warmth=body.warmth,
            banter=body.banter,
            shared_memes=body.shared_memes,
        )

    # ------------------------------------------------------------------
    # Anti-Spam Proactive Bubbling
    # ------------------------------------------------------------------
    @app.get("/api/v1/proactive/configs")
    async def list_proactive_configs() -> list[dict[str, Any]]:
        return runtime_store.list_proactive_configs()

    @app.patch("/api/v1/proactive/configs/{character_id}")
    async def patch_proactive_config(
        character_id: str, body: ProactiveConfigPatchRequest
    ) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True)
        return (
            runtime_store.update_proactive_config(character_id, patch)
            if patch
            else runtime_store.get_proactive_config(character_id)
        )

    @app.get("/api/v1/proactive/state/{character_id}")
    async def get_proactive_state(character_id: str) -> dict[str, Any]:
        return proactive_engine.inspect_character(character_id)

    @app.post("/api/v1/proactive/trigger")
    async def trigger_proactive(body: ProactiveTriggerRequest) -> dict[str, Any]:
        result = await proactive_engine.trigger(
            ProactiveTrigger(
                character_id=body.character_id,
                reason=body.reason,
                detail=body.detail,
                conversation_id=body.conversation_id,
                device_id=body.device_id,
            )
        )
        return result.to_dict()

    # ------------------------------------------------------------------
    # Delivery Confirmation Ledger & ntfy Wake-up Retries
    # ------------------------------------------------------------------
    @app.get("/api/v1/deliveries")
    async def sync_deliveries(
        device_id: str = Query(default="default", min_length=1, max_length=64),
        after: int | None = Query(default=None, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
        include_acked: bool = Query(default=False),
    ) -> dict[str, Any]:
        return runtime_store.sync_deliveries(
            device_id=device_id,
            after_seq=after,
            limit=limit,
            include_acked=include_acked,
        )

    @app.put("/api/v1/deliveries/{delivery_id}/ack")
    async def ack_delivery(
        delivery_id: str,
        device_id: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        return runtime_store.ack_delivery(delivery_id, device_id=device_id)

    @app.post("/api/v1/deliveries/ack")
    async def ack_deliveries_batch(body: DeliveryAckBatchRequest) -> dict[str, Any]:
        return runtime_store.ack_deliveries_batch(
            device_id=body.device_id,
            delivery_ids=body.delivery_ids,
            up_to_seq=body.up_to_seq,
        )

    @app.post("/api/v1/deliveries/retry")
    async def retry_deliveries(body: DeliveryRetryRequest | None = None) -> dict[str, Any]:
        req = body or DeliveryRetryRequest()
        return await dispatcher.retry_pending(
            device_id=req.device_id,
            max_attempts=req.max_attempts,
            limit=req.limit,
        )

    # ------------------------------------------------------------------
    # Stage 3: AzurPilot MCP Security Gate, Approvals & L0 Patrol
    # ------------------------------------------------------------------
    def _require_azurpilot_gate() -> AzurPilotSecurityGate:
        if runtime_azurpilot_gate is None:
            raise HTTPException(
                status_code=503,
                detail="AzurPilot MCP plugin is not configured. Set JUUS_AZURPILOT_MCP_URL to enable.",
            )
        return runtime_azurpilot_gate

    @app.get("/api/v1/azurpilot/tools")
    async def list_azurpilot_tools() -> dict[str, Any]:
        troubleshooting = bool(runtime_store.get_settings().get("troubleshooting_mode", False))
        if runtime_azurpilot_gate is None:
            return {
                "configured": False,
                "troubleshooting_mode": troubleshooting,
                "secretary_character_id": runtime_store.get_secretary_state()["character_id"],
                "tools": [],
            }
        return {
            "configured": True,
            "troubleshooting_mode": troubleshooting,
            "secretary_character_id": runtime_store.get_secretary_state()["character_id"],
            "tools": runtime_azurpilot_gate.list_tools_status(),
        }

    @app.post("/api/v1/azurpilot/invoke")
    async def invoke_azurpilot_tool(body: AzurPilotInvokeRequest) -> JSONResponse:
        gate = _require_azurpilot_gate()
        decision = await gate.invoke(
            conversation_id=body.conversation_id,
            character_id=body.character_id,
            tool_name=body.tool_name,
            arguments=body.arguments,
            reason=body.reason,
        )
        status_code = 202 if decision.status == "pending_approval" else 200
        return JSONResponse(status_code=status_code, content=decision.to_dict())

    @app.post("/api/v1/azurpilot/inspect")
    async def inspect_azurpilot(body: PatrolInspectRequest | None = None) -> dict[str, Any]:
        if runtime_inspector is None:
            raise HTTPException(
                status_code=503,
                detail="AzurPilot MCP plugin is not configured. Set JUUS_AZURPILOT_MCP_URL to enable.",
            )
        req = body or PatrolInspectRequest()
        report = await runtime_inspector.inspect_once(device_id=req.device_id)
        return report.to_dict()

    @app.get("/api/v1/approvals")
    async def list_approvals(
        conversation_id: str | None = Query(default=None, max_length=128),
        status: str | None = Query(default=None, max_length=32),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return runtime_store.list_mcp_approvals(
            conversation_id=conversation_id,
            status=status,
            limit=limit,
        )

    @app.get("/api/v1/approvals/{approval_id}")
    async def get_approval(approval_id: str) -> dict[str, Any]:
        card = runtime_store.get_mcp_approval(approval_id)
        if card is None:
            raise NotFoundError(f"unknown approval: {approval_id}")
        return card

    @app.post("/api/v1/approvals/{approval_id}/approve")
    async def approve_mcp_card(
        approval_id: str, body: ApprovalDecisionRequest | None = None
    ) -> dict[str, Any]:
        gate = _require_azurpilot_gate()
        req = body or ApprovalDecisionRequest()
        return await gate.approve(
            approval_id,
            confirm_high_risk=req.confirm_high_risk,
            decision_note=req.note,
        )

    @app.post("/api/v1/approvals/{approval_id}/reject")
    async def reject_mcp_card(
        approval_id: str, body: ApprovalDecisionRequest | None = None
    ) -> dict[str, Any]:
        gate = _require_azurpilot_gate()
        req = body or ApprovalDecisionRequest()
        return await gate.reject(approval_id, reason=req.note)

    # ------------------------------------------------------------------
    # Stage 3: Chronicle Read-Only Memory & Privacy Gate Preview
    # ------------------------------------------------------------------
    @app.get("/api/v1/memories/preview")
    async def preview_filtered_memories(
        conversation_id: str = Query(min_length=1, max_length=128),
        character_id: str = Query(default="", max_length=64),
        q: str = Query(default="", max_length=200),
        limit: int = Query(default=8, ge=1, le=50),
    ) -> dict[str, Any]:
        conv = runtime_store.get_conversation(conversation_id)
        if conv is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")
        target_char = character_id or (conv["character_ids"][0] if conv["character_ids"] else "")
        raw_items = (
            await runtime_memory_provider.fetch_recent_memories(
                conversation_id=conversation_id,
                conversation_kind=conv["kind"],
                character_id=target_char,
                query=q,
                limit=limit,
            )
            if runtime_memory_provider.configured
            else ()
        )
        filtered = filter_memories_for_context(
            raw_items,
            conversation_kind=conv["kind"],
            conversation_id=conversation_id,
        )
        return {
            "configured": runtime_memory_provider.configured,
            "conversation_id": conversation_id,
            "conversation_kind": conv["kind"],
            "allowed": [item.to_public_dict() for item in filtered.allowed],
            "blocked": [item.to_dict() for item in filtered.blocked],
            "prompt_note": format_memory_prompt_note(
                filtered.allowed,
                is_group=(conv["kind"] == "group"),
            ),
        }

    return app
