"""The ship on duty can read AzurPilot's status in 1:1 chat, and nothing can operate the game."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.fastmcp import FastMCP

from juus_server.app import create_app
from juus_server.game_status import (
    NOT_ON_DUTY_NOTE,
    AzurPilotStatusReader,
    format_game_status,
)
from test_chat_engine_and_api import RecordingFakeGateway, _test_settings, asgi_client

CONTEXT: dict[str, Any] = {
    "status": "success",
    "instance": "alas",
    "instance_status": "running",
    "current_task": "Commission",
    "schedule": [
        {"task": "Commission", "next_run": "2030-01-02 03:00:00", "state": "running"},
        {"task": "Research", "next_run": "2030-01-02 04:05:06", "state": "waiting"},
        {"task": "NewTask", "next_run": "2030-01-02 05:00:00", "state": "waiting"},
    ],
    "resources": {
        "Oil": {"value": 1234, "limit": 9999, "record": "2030-01-02 03:01:00.5"},
        "Gem": {"value": None, "limit": None, "record": ""},
        "Medal": {"value": 5, "limit": None, "record": "2030-01-02 03:01:00"},
    },
    "recent_error": None,
}


class FakeReader:
    def __init__(self) -> None:
        self.calls = 0

    async def note(self) -> str:
        self.calls += 1
        return "【挂机情况】虚构状态"


def _prompt_text(call: dict[str, Any]) -> str:
    return "\n".join(m["content"] for m in call["messages"])


def test_note_says_what_is_running_next_and_when_numbers_were_read() -> None:
    note = format_game_status(CONTEXT)
    assert "状态：挂机开着" in note
    assert "正在做：委托" in note
    assert "接下来：科研 01-02 04:05、NewTask 01-02 05:00" in note
    assert "石油 1234（01-02 03:01 看到的）" in note
    assert "钻石" not in note
    assert "最近的报错：没有" in note

    broken = {
        **CONTEXT,
        "instance_status": "error",
        "current_task": None,
        "recent_error": {"id": 7, "level": "ERROR", "text": "虚构错误"},
    }
    note = format_game_status(broken)
    assert "状态：挂机出错停下了" in note
    assert "最近的报错：虚构错误" in note


def test_only_the_ship_on_duty_in_a_direct_chat_reads_the_game(tmp_path: Path) -> None:
    gateway = RecordingFakeGateway()
    reader = FakeReader()
    app = create_app(settings=_test_settings(tmp_path), gateway=gateway, game_status=reader)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            await client.put("/api/v1/secretary", json={"character_id": "belfast"})

            async def ask(conversation_id: str) -> str:
                gateway.calls.clear()
                response = await client.post(
                    f"/api/v1/conversations/{conversation_id}/messages",
                    json={"content": "@贝尔法斯特 挂机怎么样了"},
                    headers={"Accept": "text/event-stream"},
                )
                assert response.status_code == 200
                assert gateway.calls
                return "\n".join(_prompt_text(call) for call in gateway.calls)

            assert "虚构状态" in await ask("dm:belfast")
            assert reader.calls == 1

            other = await ask("dm:enterprise")
            assert "虚构状态" not in other
            assert NOT_ON_DUTY_NOTE in other

            group = await client.post(
                "/api/v1/conversations",
                json={"title": "小群", "character_ids": ["belfast", "enterprise"]},
            )
            assert "虚构状态" not in await ask(group.json()["id"])
            assert reader.calls == 1

            await client.put("/api/v1/secretary", json={"character_id": "enterprise"})
            assert "虚构状态" in await ask("dm:enterprise")

    asyncio.run(scenario())


def test_chat_is_unchanged_when_the_game_is_not_configured(tmp_path: Path) -> None:
    gateway = RecordingFakeGateway()
    app = create_app(settings=_test_settings(tmp_path), gateway=gateway)

    async def scenario() -> None:
        async with asgi_client(app) as client:
            await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "在吗"},
                headers={"Accept": "text/event-stream"},
            )
            assert "挂机" not in _prompt_text(gateway.calls[0])

    asyncio.run(scenario())


def test_reader_calls_only_the_status_tool_and_survives_an_offline_pc() -> None:
    called: list[str] = []
    mcp = FastMCP("fake-azurpilot")

    @mcp.tool()
    def azurpilot_get_context(instance: str) -> dict[str, Any]:
        called.append(f"get_context:{instance}")
        return CONTEXT

    @mcp.tool()
    def azurpilot_stop_instance(instance: str) -> dict[str, Any]:
        called.append(f"stop:{instance}")
        return {}

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(mcp.sse_app(), host="127.0.0.1", port=port, log_level="error", ws="none")
    )
    reader = AzurPilotStatusReader(url=f"http://127.0.0.1:{port}/sse", instance="alas")

    async def scenario() -> None:
        assert "读不到挂机程序" in await reader.note()

        task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            assert "正在做：委托" in await reader.note()
        finally:
            server.should_exit = True
            server.force_exit = True
            await task
        assert called == ["get_context:alas"]

    asyncio.run(scenario())
