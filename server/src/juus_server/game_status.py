"""Read-only Azur Lane auto-play status for the ship on duty.

Only ``azurpilot_get_context`` is ever called. The ship reads a plain-text note in her
prompt; the model is never handed a tool, so nothing said in chat can operate the game.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Protocol

from mcp import ClientSession
from mcp.client.sse import sse_client

logger = logging.getLogger(__name__)

_STATUS_LABELS = {
    "running": "挂机开着",
    "stopped": "挂机停着",
    "error": "挂机出错停下了",
    "updating": "挂机程序正在更新",
}
_TASK_LABELS = {
    "Main": "主线出击",
    "Main2": "主线出击（第二队列）",
    "Main3": "主线出击（第三队列）",
    "Event": "活动图",
    "Commission": "委托",
    "Research": "科研",
    "Tactical": "战术学院",
    "Dorm": "后宅",
    "Guild": "大舰队",
    "Reward": "收菜",
    "Exercise": "演习",
    "Daily": "每日",
    "Hard": "困难图",
}
_RESOURCE_LABELS = {
    "Oil": "石油",
    "Coin": "物资",
    "Gem": "钻石",
    "Cube": "魔方",
    "Pt": "活动 PT",
}

NOT_ON_DUTY_NOTE = (
    "碧蓝航线挂机的情况只有当班秘书舰看得到。被问到就说这事得问当班的那位，不要自己编。"
)
_UNREADABLE_NOTE = (
    "【挂机情况】现在读不到挂机程序，可能电脑没开或程序没启动。被问到就直说读不到，不要编。"
)


class GameStatusReader(Protocol):
    async def note(self) -> str: ...


def format_game_status(context: Mapping[str, Any]) -> str:
    """Turn an ``azurpilot_get_context`` payload into a short prompt note."""
    status = str(context["instance_status"])
    lines = [f"状态：{_STATUS_LABELS.get(status, status)}"]
    current = context.get("current_task")
    if current:
        lines.append(f"正在做：{_TASK_LABELS.get(current, current)}")
    elif status == "running":
        lines.append("正在做：手头没有任务，在等下一个")
    upcoming = [
        f"{_TASK_LABELS.get(item['task'], item['task'])} {str(item['next_run'])[5:16]}"
        for item in context.get("schedule") or []
        if item["state"] == "waiting"
    ][:3]
    if upcoming:
        lines.append(f"接下来：{'、'.join(upcoming)}")
    resources = context.get("resources") or {}
    # Each number was read off the game screen at its own time, so the time goes with it.
    amounts = [
        f"{label} {resources[key]['value']}（{str(resources[key]['record'])[5:16]} 看到的）"
        for key, label in _RESOURCE_LABELS.items()
        if key in resources and resources[key]["value"] is not None
    ]
    if amounts:
        lines.append(f"资源：{'、'.join(amounts)}")
    error = context.get("recent_error")
    lines.append(f"最近的报错：{str(error['text'])[:200] if error else '没有'}")
    return (
        "【挂机情况，刚从挂机程序读到，时间是那台电脑的时间】\n"
        + "\n".join(lines)
        + "\n指挥官问到挂机、资源或任务时，照这些用你自己的口吻说重点；没问就别主动提。"
        "上面没有的就说不清楚。你只能看，不能启停或改设置，被要求操作时要说明。"
    )


class AzurPilotStatusReader:
    """Fetches one status snapshot per chat turn over AzurPilot's MCP SSE endpoint."""

    def __init__(
        self,
        *,
        url: str,
        instance: str,
        token: str = "",
        timeout_seconds: float = 5.0,
    ) -> None:
        self.url = url
        self.instance = instance
        self.token = token.strip()
        self.timeout_seconds = timeout_seconds

    async def _fetch(self) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        async with (
            sse_client(self.url, headers=headers) as streams,
            ClientSession(*streams) as session,
        ):
            await session.initialize()
            result = await session.call_tool("azurpilot_get_context", {"instance": self.instance})
        if result.isError or result.structuredContent is None:
            raise RuntimeError("azurpilot_get_context returned an error")
        return result.structuredContent

    async def note(self) -> str:
        # The PC being off must not stop the ship from chatting.
        try:
            return format_game_status(
                await asyncio.wait_for(self._fetch(), timeout=self.timeout_seconds)
            )
        except Exception:
            logger.warning("AzurPilot status unavailable", exc_info=True)
            return _UNREADABLE_NOTE
