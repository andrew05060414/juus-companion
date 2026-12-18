"""FastAPI application factory for the Juus Companion v0.5 brain service."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .chat_engine import ChatEngine, GroupSpeakerSelector, format_sse_event
from .config import Settings
from .gateway import AsyncModelGateway, UnconfiguredGateway, build_gateway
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


def _decorate_character(character: dict[str, Any], avatars_dir: Path) -> dict[str, Any]:
    avatar_file = _resolve_avatar_file(
        avatars_dir, character["id"], character.get("avatar_filename", "")
    )
    return {
        **character,
        "avatar_url": f"/api/v1/characters/{character['id']}/avatar",
        "has_avatar": avatar_file is not None,
    }


def create_app(
    *,
    settings: Settings | None = None,
    store: JuusStore | None = None,
    gateway: AsyncModelGateway | None = None,
    speaker_selector: GroupSpeakerSelector | None = None,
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
    engine = ChatEngine(
        store=runtime_store,
        gateway=runtime_gateway,
        speaker_selector=speaker_selector,
    )
    avatars_dir = runtime_settings.avatars_path

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.shutdown()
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

    @app.exception_handler(NotFoundError)
    async def _handle_not_found(_request: Request, exc: NotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(ConflictError)
    async def _handle_conflict(_request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(StoreError)
    async def _handle_store_error(_request: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": str(exc)})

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
            "model_name": runtime_settings.model_name,
            "database": "sqlite",
        }

    @app.get("/api/v1/bootstrap")
    async def bootstrap() -> dict[str, Any]:
        characters = [
            _decorate_character(char, avatars_dir) for char in runtime_store.list_characters()
        ]
        conversations = runtime_store.list_conversations()
        secretary = runtime_store.get_secretary_state()
        cfg = runtime_store.get_settings()
        return {
            "characters": characters,
            "conversations": conversations,
            "secretary": secretary,
            "settings": cfg,
            "gateway_configured": _is_gateway_configured(),
            "model_name": runtime_settings.model_name,
        }

    # ------------------------------------------------------------------
    # Characters & Local Avatars
    # ------------------------------------------------------------------
    @app.get("/api/v1/characters")
    async def list_characters() -> list[dict[str, Any]]:
        return [_decorate_character(char, avatars_dir) for char in runtime_store.list_characters()]

    @app.get("/api/v1/characters/{character_id}")
    async def get_character(character_id: str) -> dict[str, Any]:
        char = runtime_store.get_character(character_id)
        if char is None:
            raise NotFoundError(f"unknown character: {character_id}")
        return _decorate_character(char, avatars_dir)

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
        return runtime_store.add_group_member(conversation_id, body.character_id)

    @app.delete(
        "/api/v1/conversations/{conversation_id}/memberships/{character_id}",
        status_code=204,
    )
    async def remove_group_member(conversation_id: str, character_id: str) -> Response:
        runtime_store.remove_group_member(conversation_id, character_id)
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
            "model_name": runtime_settings.model_name,
        }

    @app.patch("/api/v1/settings")
    async def patch_settings(body: SettingsPatchRequest) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True)
        updated = runtime_store.update_settings(patch) if patch else runtime_store.get_settings()
        return {
            **updated,
            "gateway_configured": _is_gateway_configured(),
            "model_name": runtime_settings.model_name,
        }

    return app
