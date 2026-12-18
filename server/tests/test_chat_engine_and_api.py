"""End-to-end tests for FastAPI routes, SSE events, debounced anti-interruption, barge-in, and gateway."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from juus_server.app import create_app
from juus_server.chat_engine import ChatEngine
from juus_server.config import Settings
from juus_server.gateway import AsyncOpenAICompatibleGateway, GatewayError
from juus_server.store import JuusStore


@asynccontextmanager
async def asgi_client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Run an ASGI app with full FastAPI lifespan using native ``httpx.AsyncClient``."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


class RecordingFakeGateway:
    """Controllable async gateway for testing debounce, barge-in, groups, and errors."""

    def __init__(
        self,
        *,
        responses: dict[str, str] | None = None,
        delay_seconds: float = 0.0,
        fail_message: str | None = None,
        first_call_started: asyncio.Event | None = None,
        first_call_gate: asyncio.Event | None = None,
    ) -> None:
        self.responses = responses or {}
        self.delay_seconds = delay_seconds
        self.fail_message = fail_message
        self.first_call_started = first_call_started
        self.first_call_gate = first_call_gate
        self.calls: list[dict[str, Any]] = []
        self.cancelled_calls = 0

    async def complete(
        self,
        *,
        messages: Sequence[Mapping[str, str]],
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        call_index = len(self.calls)
        self.calls.append(
            {
                "messages": [dict(m) for m in messages],
                "metadata": dict(metadata or {}),
                "max_tokens": max_tokens,
                "model": model,
            }
        )
        try:
            if call_index == 0 and self.first_call_started is not None:
                self.first_call_started.set()
            if call_index == 0 and self.first_call_gate is not None:
                await self.first_call_gate.wait()
            if self.delay_seconds > 0:
                await asyncio.sleep(self.delay_seconds)
        except asyncio.CancelledError:
            self.cancelled_calls += 1
            raise

        if self.fail_message:
            raise GatewayError(self.fail_message)

        speaker = (metadata or {}).get("speaker_id", "")
        if speaker in self.responses:
            return self.responses[speaker]
        return "<bubble>收到啦。</bubble><bubble>先喘口气。</bubble>"

    async def aclose(self) -> None:
        return None


def _parse_sse_frames(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        if data_lines:
            frames.append((event_name, json.loads("\n".join(data_lines))))
    return frames


def _test_settings(tmp_path: Path, *, debounce_ms: int = 0) -> Settings:
    return Settings(
        environment="test",
        model_base_url="https://gateway.invalid/v1",
        model_api_key="test-only-not-a-secret",
        model_name="fictional-model",
        database_url=f"sqlite:///{(tmp_path / 'juus.sqlite3').as_posix()}",
        avatars_dir=(tmp_path / "avatars").as_posix(),
        debounce_ms=debounce_ms,
        typing_ms_per_char=0.0,
    )


def test_direct_chat_sse_stream_and_local_avatar_serving(tmp_path: Path) -> None:
    avatars_dir = tmp_path / "avatars"
    avatars_dir.mkdir(parents=True)
    # Create a tiny synthetic avatar file in the temporary test directory only.
    (avatars_dir / "belfast.png").write_bytes(b"\x89PNG\r\n\x1a\nsynthetic")

    gateway = RecordingFakeGateway(
        responses={"belfast": "**先坐下** *递茶* // 我给你留了热的 // 请问还有什么我可以帮您的吗？"}
    )
    app = create_app(settings=_test_settings(tmp_path, debounce_ms=0), gateway=gateway)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            boot = await client.get("/api/v1/bootstrap")
            assert boot.status_code == 200
            payload = boot.json()
            assert len(payload["characters"]) == 5
            by_id = {c["id"]: c for c in payload["characters"]}
            assert by_id["belfast"]["has_avatar"] is True
            assert by_id["moskva"]["has_avatar"] is False

            assert (await client.get("/api/v1/characters/belfast/avatar")).status_code == 200
            assert (await client.get("/api/v1/characters/moskva/avatar")).status_code == 404

            sse_resp = await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "今天有点累"},
                headers={"Accept": "text/event-stream"},
            )
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]

            frames = _parse_sse_frames(sse_resp.text)
            event_names = [name for name, _ in frames]
            assert event_names[0] == "user_message"
            assert "read" in event_names
            assert event_names.count("typing") >= 2
            bubble_events = [data for name, data in frames if name == "bubble"]
            assert [b["message"]["content"] for b in bubble_events] == ["先坐下", "我给你留了热的"]
            assert [b["bubble_index"] for b in bubble_events] == [0, 1]
            assert event_names[-1] == "turn_done"

            # Verify persisted messages and read receipt flow.
            history = (await client.get("/api/v1/conversations/dm:belfast/messages")).json()[
                "messages"
            ]
            assert len(history) == 3
            assert history[0]["is_read"] is True
            assert history[1]["is_read"] is False

            read_resp = await client.post("/api/v1/conversations/dm:belfast/read", json={})
            assert read_resp.status_code == 200
            assert read_resp.json()["unread_count"] == 0

            exported = (await client.get("/api/v1/conversations/dm:belfast/export")).json()
            assert len(exported["messages"]) == 3

            cleared = await client.delete("/api/v1/conversations/dm:belfast/messages")
            assert cleared.status_code == 200
            assert cleared.json()["cleared"] == 3
            assert (await client.get("/api/v1/conversations/dm:belfast/messages")).json()[
                "messages"
            ] == []

    asyncio.run(scenario())


def test_group_creation_mention_routing_and_skip(tmp_path: Path) -> None:
    gateway = RecordingFakeGateway(
        responses={
            "ulrich": "<bubble>我刚忙完。</bubble>",
            "kearsarge": "SKIP",
            "moskva": "<bubble>那就顺手点个夜宵。</bubble>",
        }
    )
    app = create_app(settings=_test_settings(tmp_path, debounce_ms=0), gateway=gateway)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            created = await client.post(
                "/api/v1/conversations",
                json={
                    "title": "铁血科研北联小群",
                    "character_ids": ["ulrich", "kearsarge", "moskva"],
                },
            )
            assert created.status_code == 201
            group_id = created.json()["id"]

            # @mention ulrich and kearsarge: ulrich replies, kearsarge skips silently.
            resp = await client.post(
                f"/api/v1/conversations/{group_id}/messages?wait=true",
                json={"content": "@胡滕 @奇尔沙治 你们睡了吗"},
            )
            assert resp.status_code == 201
            body = resp.json()
            assert body["turn_status"] == "completed"
            assert [m["sender_id"] for m in body["assistant_messages"]] == ["ulrich"]
            assert [m["content"] for m in body["assistant_messages"]] == ["我刚忙完。"]
            assert [c["metadata"]["speaker_id"] for c in gateway.calls] == ["ulrich", "kearsarge"]

    asyncio.run(scenario())


def test_debounce_aggregates_rapid_burst_into_single_inference(tmp_path: Path) -> None:
    async def scenario() -> None:
        store = JuusStore(
            str(tmp_path / "debounce.sqlite3"),
            default_settings={"debounce_ms": 80, "typing_ms_per_char": 0.0},
        )
        gateway = RecordingFakeGateway(
            responses={"enterprise": "<bubble>都看到了。</bubble><bubble>先去吃饭吧。</bubble>"}
        )
        engine = ChatEngine(store=store, gateway=gateway)
        try:
            await engine.enqueue_user_message(conversation_id="dm:enterprise", content="在吗")
            await asyncio.sleep(0.02)
            await engine.enqueue_user_message(conversation_id="dm:enterprise", content="刚下课")
            await asyncio.sleep(0.02)
            await engine.enqueue_user_message(conversation_id="dm:enterprise", content="好饿啊")

            outcome = await engine.wait_until_idle("dm:enterprise", timeout=5.0)
            assert outcome is not None
            assert outcome.status == "completed"
            assert len(gateway.calls) == 1

            # Merged user prompt contains all three messages in order.
            user_prompt = gateway.calls[0]["messages"][-2]["content"]
            assert user_prompt == "在吗\n刚下课\n好饿啊"
            assert [m["content"] for m in outcome.assistant_messages] == [
                "都看到了。",
                "先去吃饭吧。",
            ]
        finally:
            await engine.shutdown()
            store.close()

    asyncio.run(scenario())


def test_barge_in_cancels_inflight_generation_and_merges_messages(tmp_path: Path) -> None:
    async def scenario() -> None:
        started = asyncio.Event()
        gate = asyncio.Event()
        store = JuusStore(
            str(tmp_path / "bargein.sqlite3"),
            default_settings={"debounce_ms": 30, "typing_ms_per_char": 0.0},
        )
        gateway = RecordingFakeGateway(
            responses={"ulrich": "<bubble>行，那就吃面。</bubble>"},
            first_call_started=started,
            first_call_gate=gate,
        )
        engine = ChatEngine(store=store, gateway=gateway)
        sub = engine.events.subscribe("dm:ulrich")
        try:
            await engine.enqueue_user_message(conversation_id="dm:ulrich", content="晚饭吃什么好")
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # User interrupts while the first LLM request is still in-flight.
            await engine.enqueue_user_message(conversation_id="dm:ulrich", content="算了我想吃面条")
            outcome = await engine.wait_until_idle("dm:ulrich", timeout=5.0)
            assert outcome is not None
            assert outcome.status == "completed"

            assert gateway.cancelled_calls == 1
            assert len(gateway.calls) == 2
            merged_user = gateway.calls[1]["messages"][-2]["content"]
            assert merged_user == "晚饭吃什么好\n算了我想吃面条"

            # Verify no stale assistant bubbles leaked and turn_cancelled was broadcast.
            messages = store.list_messages("dm:ulrich")["messages"]
            assistant_msgs = [m for m in messages if m["role"] == "assistant"]
            assert [m["content"] for m in assistant_msgs] == ["行，那就吃面。"]

            observed_events: list[str] = []
            while not sub.empty():
                observed_events.append(sub.get_nowait()["event"])
            assert "turn_cancelled" in observed_events
            assert "bubble" in observed_events
            assert "turn_done" in observed_events
        finally:
            engine.events.unsubscribe(sub, "dm:ulrich")
            await engine.shutdown()
            store.close()

    asyncio.run(scenario())


def test_inline_sse_barge_in_streams_merged_reply_to_second_stream(tmp_path: Path) -> None:
    started = asyncio.Event()
    gate = asyncio.Event()
    gateway = RecordingFakeGateway(
        responses={"ulrich": "<bubble>行，那就吃面。</bubble>"},
        first_call_started=started,
        first_call_gate=gate,
    )
    app = create_app(settings=_test_settings(tmp_path, debounce_ms=30), gateway=gateway)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            stream1_task = asyncio.create_task(
                client.post(
                    "/api/v1/conversations/dm:ulrich/messages?stream=true",
                    json={"content": "晚饭吃什么好"},
                )
            )
            await asyncio.wait_for(started.wait(), timeout=2.0)

            stream2_task = asyncio.create_task(
                client.post(
                    "/api/v1/conversations/dm:ulrich/messages?stream=true",
                    json={"content": "算了我想吃面条"},
                )
            )

            resp1, resp2 = await asyncio.wait_for(
                asyncio.gather(stream1_task, stream2_task), timeout=5.0
            )
            assert resp1.status_code == 200
            assert resp2.status_code == 200

            frames1 = _parse_sse_frames(resp1.text)
            frames2 = _parse_sse_frames(resp2.text)

            names1 = [name for name, _ in frames1]
            names2 = [name for name, _ in frames2]
            assert "turn_cancelled" in names1
            assert "turn_cancelled" not in names2
            assert "bubble" in names2
            assert names2[-1] == "turn_done"

            bubbles2 = [data["message"]["content"] for name, data in frames2 if name == "bubble"]
            assert bubbles2 == ["行，那就吃面。"]
            assert gateway.cancelled_calls == 1
            assert gateway.calls[1]["messages"][-2]["content"] == "晚饭吃什么好\n算了我想吃面条"

            history = (await client.get("/api/v1/conversations/dm:ulrich/messages")).json()[
                "messages"
            ]
            assert [m["content"] for m in history if m["role"] == "assistant"] == ["行，那就吃面。"]

    asyncio.run(scenario())


def test_messages_latest_and_before_cursor_pagination(tmp_path: Path) -> None:
    app = create_app(
        settings=_test_settings(tmp_path, debounce_ms=0), gateway=RecordingFakeGateway()
    )

    async def scenario() -> None:
        async with asgi_client(app) as client:
            for idx in range(6):
                app.state.store.append_message(
                    conversation_id="dm:belfast",
                    sender_type="user",
                    sender_id="commander",
                    role="user",
                    turn_id=f"u:{idx}",
                    content=f"第{idx}条",
                )

            latest_page = (
                await client.get("/api/v1/conversations/dm:belfast/messages?latest=true&limit=2")
            ).json()
            assert [m["content"] for m in latest_page["messages"]] == ["第4条", "第5条"]
            assert latest_page["prev_cursor"] is not None
            assert latest_page["next_cursor"] is not None

            older_page = (
                await client.get(
                    f"/api/v1/conversations/dm:belfast/messages?before={latest_page['prev_cursor']}&limit=2"
                )
            ).json()
            assert [m["content"] for m in older_page["messages"]] == ["第2条", "第3条"]

            conflict = await client.get(
                "/api/v1/conversations/dm:belfast/messages?after=1&latest=true"
            )
            assert conflict.status_code == 400

    asyncio.run(scenario())


def test_persistent_conversation_sse_delivers_live_events(tmp_path: Path) -> None:
    gateway = RecordingFakeGateway(
        responses={"enterprise": "<bubble>我在。</bubble><bubble>慢慢说。</bubble>"}
    )
    app = create_app(settings=_test_settings(tmp_path, debounce_ms=20), gateway=gateway)

    async def scenario() -> None:
        received: list[tuple[str, dict[str, Any]]] = []
        stream_ready = asyncio.Event()

        async def consume_sse() -> None:
            stream = app.state.engine.events.iter_sse("dm:enterprise")
            try:
                first_chunk = await anext(stream)
                assert first_chunk.startswith(": connected")
                stream_ready.set()
                async for chunk in stream:
                    for name, data in _parse_sse_frames(chunk):
                        received.append((name, data))
                        if name == "turn_done":
                            return
            finally:
                await stream.aclose()

        async with asgi_client(app) as client:
            assert (await client.get("/api/v1/conversations/dm:unknown/events")).status_code == 404
            listener = asyncio.create_task(consume_sse())
            await asyncio.wait_for(stream_ready.wait(), timeout=2.0)
            post_resp = await client.post(
                "/api/v1/conversations/dm:enterprise/messages",
                json={"content": "忙完啦"},
            )
            assert post_resp.status_code == 201
            assert post_resp.json()["turn_status"] == "queued"
            await asyncio.wait_for(listener, timeout=5.0)

        names = [name for name, _ in received]
        assert "user_message" in names
        assert "read" in names
        assert "typing" in names
        assert [data["message"]["content"] for name, data in received if name == "bubble"] == [
            "我在。",
            "慢慢说。",
        ]
        assert names[-1] == "turn_done"

    asyncio.run(scenario())


def test_sse_emits_error_event_when_gateway_fails(tmp_path: Path) -> None:
    gateway = RecordingFakeGateway(fail_message="upstream gateway unavailable")
    app = create_app(settings=_test_settings(tmp_path, debounce_ms=0), gateway=gateway)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            resp = await client.post(
                "/api/v1/conversations/dm:kearsarge/messages?stream=true",
                json={"content": "检查状态"},
            )
            assert resp.status_code == 200
            frames = _parse_sse_frames(resp.text)
            error_frames = [data for name, data in frames if name == "error"]
            assert len(error_frames) == 1
            assert "upstream gateway unavailable" in error_frames[0]["message"]

    asyncio.run(scenario())


def test_fastapi_restart_recovers_conversations_secretary_and_history(tmp_path: Path) -> None:
    settings = _test_settings(tmp_path, debounce_ms=0)

    async def scenario() -> None:
        app1 = create_app(
            settings=settings,
            gateway=RecordingFakeGateway(responses={"moskva": "<bubble>我记着呢。</bubble>"}),
        )
        async with asgi_client(app1) as client1:
            sec = await client1.put(
                "/api/v1/secretary", json={"character_id": "moskva", "notes": "值班中"}
            )
            assert sec.status_code == 200
            assert sec.json()["character_id"] == "moskva"

            patch = await client1.patch(
                "/api/v1/settings", json={"theme": "juus-dark", "debounce_ms": 900}
            )
            assert patch.status_code == 200

            grp = await client1.post(
                "/api/v1/conversations",
                json={"title": "值班群", "character_ids": ["moskva", "belfast"]},
            )
            assert grp.status_code == 201
            group_id = grp.json()["id"]

            sent = await client1.post(
                "/api/v1/conversations/dm:moskva/messages?wait=true",
                json={"content": "帮我记下今晚要早睡"},
            )
            assert sent.status_code == 201
            assert len(sent.json()["assistant_messages"]) == 1

        # Restart with a fresh FastAPI app pointed at the same SQLite file.
        app2 = create_app(settings=settings, gateway=RecordingFakeGateway())
        async with asgi_client(app2) as client2:
            boot = (await client2.get("/api/v1/bootstrap")).json()
            assert boot["secretary"]["character_id"] == "moskva"
            assert boot["settings"]["theme"] == "juus-dark"
            assert boot["settings"]["debounce_ms"] == 900
            assert any(conv["id"] == group_id for conv in boot["conversations"])
            assert boot["conversations"][0]["id"] == "dm:moskva"

            msgs = (await client2.get("/api/v1/conversations/dm:moskva/messages")).json()[
                "messages"
            ]
            assert [m["content"] for m in msgs] == ["帮我记下今晚要早睡", "我记着呢。"]

    asyncio.run(scenario())


def test_async_openai_gateway_supports_magpie_and_standard_openai_endpoints() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        if (
            request.url.path.endswith("/chat/completions")
            and captured[-1]["body"]["model"] == "err"
        ):
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": [{"type": "text", "text": "<bubble>连接正常。</bubble>"}]
                        }
                    }
                ]
            },
        )

    async def scenario() -> None:
        transport = httpx.MockTransport(handler)
        gw = AsyncOpenAICompatibleGateway(
            base_url="http://127.0.0.1:18080/v1",
            model="magpie-default",
            api_key="dummy-local-key",
            transport=transport,
        )
        try:
            reply = await gw.complete(
                messages=[{"role": "user", "content": "测试连通"}],
                metadata={"speaker_id": "belfast"},
                max_tokens=200,
            )
            assert reply == "<bubble>连接正常。</bubble>"
            assert captured[0]["url"] == "http://127.0.0.1:18080/v1/chat/completions"
            assert captured[0]["auth"] == "Bearer dummy-local-key"
            assert captured[0]["body"]["model"] == "magpie-default"
            assert captured[0]["body"]["max_tokens"] == 200

            with pytest.raises(GatewayError, match="HTTP 502"):
                await gw.complete(messages=[{"role": "user", "content": "x"}], model="err")
        finally:
            await gw.aclose()

    asyncio.run(scenario())


def test_lenient_settings_binds_magpie_env_without_cross_leaking_keys() -> None:
    settings = Settings.from_env_lenient(
        {
            "JUUS_MODEL_BASE_URL": "https://model-gateway.example.invalid/v1",
            "JUUS_MODEL_API_KEY": "replace-with-a-local-secret",
            "MAGPIE_BASE_URL": "http://127.0.0.1:18080/v1",
            "MAGPIE_MODEL": "magpie-chat",
        }
    )
    assert settings.gateway_configured is True
    assert settings.model_base_url == "http://127.0.0.1:18080/v1"
    assert settings.model_api_key == ""
    assert settings.model_name == "magpie-chat"
