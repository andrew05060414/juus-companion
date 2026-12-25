"""End-to-end tests for the Stage 3 AzurPilot MCP plugin, L0/L1/L2 gates, and patrol inspector."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse

from juus_server.app import create_app
from juus_server.azurpilot import (
    AZURPILOT_TOOL_SPECS,
    L0_TOOL_NAMES,
    L1_TOOL_NAMES,
    L2_TOOL_NAMES,
    AzurPilotMcpCallError,
    AzurPilotMcpClient,
    AzurPilotSecurityGate,
    resolve_tool_spec,
)
from juus_server.config import Settings
from juus_server.push import PushResult
from juus_server.store import JuusStore

MOCK_MCP_TOKEN = "mock_test_secret_azurpilot_token_01"

HEALTHY_CONTEXT: dict[str, Any] = {
    "instance": "alas",
    "instance_status": "running",
    "current_task": "Commission",
    "schedule": [
        {"task": "Research", "next_run": "2030-01-02 04:05:00", "state": "waiting"},
    ],
    "resources": {
        "Oil": {"value": 8500, "limit": 25000, "record": "2030-01-02 03:00:00"},
        "Coin": {"value": 42000, "limit": 600000, "record": "2030-01-02 03:00:00"},
    },
    "recent_error": None,
}


def _test_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "environment": "test",
        "model_base_url": "https://model-gateway.example.invalid/v1",
        "model_api_key": "mock_test_secret_gateway_key",
        "model_name": "fake-model",
        "database_url": f"sqlite:///{tmp_path / 'juus.sqlite3'}",
        "avatars_dir": str(tmp_path / "avatars"),
        "debounce_ms": 0,
        "typing_ms_per_char": 0.0,
        "max_bubbles": 4,
        "max_bubble_chars": 80,
        "timezone": "UTC",
    }
    base.update(overrides)
    return Settings(**base)


def _asgi_client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


class ScriptedGateway:
    def __init__(self, replies: list[str] | None = None) -> None:
        self.replies = list(replies or ["<bubble>收到，指挥官。</bubble>"])
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        *,
        messages: Any,
        metadata: Mapping[str, str] | None = None,
        max_tokens: int | None = None,
        model: str | None = None,
    ) -> str:
        self.calls.append(
            {
                "messages": list(messages),
                "metadata": dict(metadata or {}),
                "max_tokens": max_tokens,
                "model": model,
            }
        )
        if len(self.replies) > 1:
            return self.replies.pop(0)
        return self.replies[0]

    async def aclose(self) -> None:
        return None


class FakePushClient:
    configured = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_wakeup(self, payload: Any) -> PushResult:
        self.sent.append(
            {
                "delivery_id": payload.delivery_id,
                "conversation_id": payload.conversation_id,
                "character_id": payload.character_id,
                "reason": payload.reason,
            }
        )
        return PushResult(delivered=True, channel="ntfy", status_code=200)

    async def aclose(self) -> None:
        return None


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw_text.strip().split("\n\n"):
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def _build_mock_mcp_server(*, required_token: str = MOCK_MCP_TOKEN) -> tuple[Any, dict[str, Any]]:
    """Build a real local FastMCP SSE server exposing all 25 azurpilot_* tools."""
    state: dict[str, Any] = {
        "calls": [],
        "config": {"Campaign.Name": "12-4", "Oil.Limit": 1500},
        "revision": "rev-42",
        "context": dict(HEALTHY_CONTEXT),
        "active_leases": set(),
        "fail_tool": None,
        "seen_auth_headers": [],
    }
    mcp = FastMCP("mock-azurpilot")

    def _record(name: str, payload: dict[str, Any]) -> None:
        state["calls"].append({"tool": name, "args": dict(payload)})

    # L0 read-only tools (10)
    @mcp.tool()
    def azurpilot_list_instances() -> dict[str, Any]:
        _record("azurpilot_list_instances", {})
        return {"instances": [{"name": "alas", "status": state["context"]["instance_status"]}]}

    @mcp.tool()
    def azurpilot_get_context(instance: str = "alas") -> dict[str, Any]:
        _record("azurpilot_get_context", {"instance": instance})
        return dict(state["context"])

    @mcp.tool()
    def azurpilot_search_tasks(instance: str = "alas", query: str = "") -> dict[str, Any]:
        _record("azurpilot_search_tasks", {"instance": instance, "query": query})
        return {"tasks": ["Commission", "Research", "Main"]}

    @mcp.tool()
    def azurpilot_get_task_schema(instance: str = "alas", task: str = "Main") -> dict[str, Any]:
        _record("azurpilot_get_task_schema", {"instance": instance, "task": task})
        return {"task": task, "fields": ["Campaign.Name"]}

    @mcp.tool()
    def azurpilot_get_config(
        instance: str = "alas", keys: list[str] | None = None
    ) -> dict[str, Any]:
        _record("azurpilot_get_config", {"instance": instance, "keys": keys})
        return {"revision": state["revision"], "config": dict(state["config"])}

    @mcp.tool()
    def azurpilot_get_logs(instance: str = "alas", limit: int = 20) -> dict[str, Any]:
        _record("azurpilot_get_logs", {"instance": instance, "limit": limit})
        return {"logs": ["[INFO] Commission finished"]}

    @mcp.tool()
    def azurpilot_get_statistics(instance: str = "alas") -> dict[str, Any]:
        _record("azurpilot_get_statistics", {"instance": instance})
        return {"runs": 12, "oil_spent": 1800}

    @mcp.tool()
    def azurpilot_get_statistics_schema() -> dict[str, Any]:
        _record("azurpilot_get_statistics_schema", {})
        return {"metrics": ["runs", "oil_spent"]}

    @mcp.tool()
    def azurpilot_observe_device(instance: str = "alas") -> dict[str, Any]:
        _record("azurpilot_observe_device", {"instance": instance})
        return {"scene": "port_home", "resolution": "1280x720"}

    @mcp.tool()
    def azurpilot_get_operation(operation_id: str = "op-1") -> dict[str, Any]:
        _record("azurpilot_get_operation", {"operation_id": operation_id})
        return {"operation_id": operation_id, "status": "completed"}

    # L1 scheduling tools (4)
    @mcp.tool()
    def azurpilot_patch_config(
        instance: str = "alas",
        patch: dict[str, Any] | None = None,
        dry_run: bool = True,
        revision: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _record(
            "azurpilot_patch_config",
            {
                "instance": instance,
                "patch": patch,
                "dry_run": dry_run,
                "revision": revision,
                "request_id": request_id,
            },
        )
        changes = patch or {}
        before = {k: state["config"].get(k) for k in changes}
        after = dict(changes)
        diff = [{"path": k, "before": before[k], "after": after[k]} for k in sorted(changes)]
        if dry_run:
            return {
                "dry_run": True,
                "revision": state["revision"],
                "before": before,
                "after": after,
                "diff": diff,
            }
        if revision != state["revision"]:
            raise ValueError(f"revision mismatch: {revision} != {state['revision']}")
        state["config"].update(changes)
        state["revision"] = "rev-43"
        return {
            "dry_run": False,
            "applied": True,
            "revision": state["revision"],
            "request_id": request_id,
            "diff": diff,
        }

    @mcp.tool()
    def azurpilot_set_task_schedule(
        instance: str = "alas",
        task: str = "Commission",
        enabled: bool = True,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _record(
            "azurpilot_set_task_schedule",
            {"instance": instance, "task": task, "enabled": enabled, "request_id": request_id},
        )
        return {"task": task, "enabled": enabled, "request_id": request_id}

    @mcp.tool()
    def azurpilot_start_instance(
        instance: str = "alas", request_id: str | None = None
    ) -> dict[str, Any]:
        _record("azurpilot_start_instance", {"instance": instance, "request_id": request_id})
        state["context"]["instance_status"] = "running"
        return {"instance": instance, "status": "running", "request_id": request_id}

    @mcp.tool()
    def azurpilot_stop_instance(
        instance: str = "alas", request_id: str | None = None
    ) -> dict[str, Any]:
        _record("azurpilot_stop_instance", {"instance": instance, "request_id": request_id})
        state["context"]["instance_status"] = "stopped"
        return {"instance": instance, "status": "stopped", "request_id": request_id}

    # L2 high-risk / device-control tools (11)
    @mcp.tool()
    def azurpilot_acquire_device_control(
        instance: str = "alas", request_id: str | None = None
    ) -> dict[str, Any]:
        _record(
            "azurpilot_acquire_device_control", {"instance": instance, "request_id": request_id}
        )
        lease_id = f"lease-{len(state['calls'])}"
        state["active_leases"].add(lease_id)
        return {"lease_id": lease_id, "instance": instance}

    @mcp.tool()
    def azurpilot_release_device_control(
        instance: str = "alas", lease_id: str | None = None, request_id: str | None = None
    ) -> dict[str, Any]:
        _record(
            "azurpilot_release_device_control",
            {"instance": instance, "lease_id": lease_id, "request_id": request_id},
        )
        if lease_id:
            state["active_leases"].discard(lease_id)
        else:
            state["active_leases"].clear()
        return {"released": True, "lease_id": lease_id}

    @mcp.tool()
    def azurpilot_click(
        instance: str = "alas",
        x: int = 100,
        y: int = 200,
        lease_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _record(
            "azurpilot_click",
            {"instance": instance, "x": x, "y": y, "lease_id": lease_id, "request_id": request_id},
        )
        if state["fail_tool"] == "azurpilot_click":
            raise RuntimeError("simulated device click failure")
        return {"clicked": [x, y], "lease_id": lease_id, "request_id": request_id}

    @mcp.tool()
    def azurpilot_adb_shell(
        instance: str = "alas",
        command: str = "getprop",
        lease_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        _record(
            "azurpilot_adb_shell",
            {
                "instance": instance,
                "command": command,
                "lease_id": lease_id,
                "request_id": request_id,
            },
        )
        if state["fail_tool"] == "azurpilot_adb_shell":
            raise RuntimeError("simulated adb shell failure")
        return {"stdout": "ok", "lease_id": lease_id}

    @mcp.tool()
    def azurpilot_restart_emulator(
        instance: str = "alas", request_id: str | None = None
    ) -> dict[str, Any]:
        _record("azurpilot_restart_emulator", {"instance": instance, "request_id": request_id})
        return {"restarted": True, "request_id": request_id}

    sse_app = mcp.sse_app()

    if required_token:

        class _BearerAuthMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                auth = request.headers.get("authorization", "")
                state["seen_auth_headers"].append(auth)
                if auth != f"Bearer {required_token}":
                    return PlainTextResponse("Unauthorized", status_code=401)
                return await call_next(request)

        sse_app.add_middleware(_BearerAuthMiddleware)

    return sse_app, state


async def _run_with_mock_mcp(coro_fn: Any, *, required_token: str = MOCK_MCP_TOKEN) -> None:
    sse_app, mcp_state = _build_mock_mcp_server(required_token=required_token)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(sse_app, host="127.0.0.1", port=port, log_level="error", ws="none")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        await coro_fn(f"http://127.0.0.1:{port}/sse", mcp_state)
    finally:
        server.should_exit = True
        server.force_exit = True
        await task


def test_registry_covers_exact_25_azurpilot_tools_and_tiers() -> None:
    assert len(AZURPILOT_TOOL_SPECS) == 25
    assert len(L0_TOOL_NAMES) == 10
    assert len(L1_TOOL_NAMES) == 4
    assert len(L2_TOOL_NAMES) == 11
    assert L0_TOOL_NAMES == {
        "azurpilot_list_instances",
        "azurpilot_get_context",
        "azurpilot_search_tasks",
        "azurpilot_get_task_schema",
        "azurpilot_get_config",
        "azurpilot_get_logs",
        "azurpilot_get_statistics",
        "azurpilot_get_statistics_schema",
        "azurpilot_observe_device",
        "azurpilot_get_operation",
    }
    assert L1_TOOL_NAMES == {
        "azurpilot_patch_config",
        "azurpilot_set_task_schedule",
        "azurpilot_start_instance",
        "azurpilot_stop_instance",
    }
    assert L2_TOOL_NAMES == {
        "azurpilot_acquire_device_control",
        "azurpilot_click",
        "azurpilot_swipe",
        "azurpilot_long_press",
        "azurpilot_input_text",
        "azurpilot_press_key",
        "azurpilot_adb_shell",
        "azurpilot_release_device_control",
        "azurpilot_restart_emulator",
        "azurpilot_restart_adb",
        "azurpilot_update_application",
    }
    assert resolve_tool_spec("patch_config").name == "azurpilot_patch_config"
    assert resolve_tool_spec("azurpilot_click").tier == "L2"


def test_mock_mcp_l0_pass_l1_approval_and_reject_rollback_and_l2_lock_and_lease(
    tmp_path: Path,
) -> None:
    async def scenario(mcp_url: str, mcp_state: dict[str, Any]) -> None:
        settings = _test_settings(
            tmp_path,
            azurpilot_mcp_url=mcp_url,
            azurpilot_mcp_token=MOCK_MCP_TOKEN,
            azurpilot_instance="alas",
        )
        gateway = ScriptedGateway()
        app = create_app(settings=settings, gateway=gateway)

        async with _asgi_client(app) as client:
            await client.put("/api/v1/secretary", json={"character_id": "belfast"})

            # Verify tool catalog exposes all 25 tools and L2 locked by default
            tools_resp = await client.get("/api/v1/azurpilot/tools")
            assert tools_resp.status_code == 200
            tools_body = tools_resp.json()
            assert tools_body["configured"] is True
            assert tools_body["troubleshooting_mode"] is False
            assert len(tools_body["tools"]) == 25
            assert all(t["locked"] is True for t in tools_body["tools"] if t["tier"] == "L2")

            # 1. L0 read-only executes immediately with Bearer auth header
            l0_resp = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_get_config",
                },
            )
            assert l0_resp.status_code == 200
            assert l0_resp.json()["tier"] == "L0"
            assert l0_resp.json()["result"]["revision"] == "rev-42"
            assert f"Bearer {MOCK_MCP_TOKEN}" in mcp_state["seen_auth_headers"]

            # Unknown tool is strictly rejected
            bad_tool = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_drop_database",
                },
            )
            assert bad_tool.status_code == 403
            assert bad_tool.json()["code"] == "unknown_tool"

            # 2. L1 patch_config MUST run dry_run=True first and NOT modify live config
            l1_resp = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_patch_config",
                    "arguments": {"patch": {"Campaign.Name": "13-4"}, "dry_run": False},
                    "reason": "切到 13-4 推图",
                },
            )
            assert l1_resp.status_code == 202
            l1_body = l1_resp.json()
            assert l1_body["status"] == "pending_approval"
            card = l1_body["approval"]
            assert card["tier"] == "L1"
            assert card["revision"] == "rev-42"
            assert card["diff"] == [{"path": "Campaign.Name", "before": "12-4", "after": "13-4"}]
            # Live config must remain unchanged until commander approves!
            assert mcp_state["config"]["Campaign.Name"] == "12-4"
            patch_calls_before = [
                c for c in mcp_state["calls"] if c["tool"] == "azurpilot_patch_config"
            ]
            assert len(patch_calls_before) == 1
            assert patch_calls_before[0]["args"]["dry_run"] is True

            # Approving executes real write with revision + idempotent request_id
            approve_resp = await client.post(f"/api/v1/approvals/{card['id']}/approve", json={})
            assert approve_resp.status_code == 200
            approved = approve_resp.json()
            assert approved["status"] == "executed"
            assert approved["result"]["applied"] is True
            assert approved["result"]["request_id"] == card["request_id"]
            assert mcp_state["config"]["Campaign.Name"] == "13-4"
            patch_calls_after = [
                c for c in mcp_state["calls"] if c["tool"] == "azurpilot_patch_config"
            ]
            assert len(patch_calls_after) == 2
            assert patch_calls_after[1]["args"]["dry_run"] is False
            assert patch_calls_after[1]["args"]["revision"] == "rev-42"
            assert patch_calls_after[1]["args"]["request_id"] == card["request_id"]

            # Re-approving is idempotent (no duplicate MCP call!)
            replay = await client.post(f"/api/v1/approvals/{card['id']}/approve", json={})
            assert replay.status_code == 200
            assert (
                len([c for c in mcp_state["calls"] if c["tool"] == "azurpilot_patch_config"]) == 2
            )

            # 3. L1 reject rolls back cleanly and NEVER executes real stop_instance
            stop_prop = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_stop_instance",
                    "reason": "停掉挂机",
                },
            )
            assert stop_prop.status_code == 202
            stop_card = stop_prop.json()["approval"]
            reject_resp = await client.post(
                f"/api/v1/approvals/{stop_card['id']}/reject",
                json={"note": "先别停"},
            )
            assert reject_resp.status_code == 200
            assert reject_resp.json()["status"] == "rejected"
            assert mcp_state["context"]["instance_status"] == "running"
            assert not any(c["tool"] == "azurpilot_stop_instance" for c in mcp_state["calls"])
            # Cannot approve a rejected card
            post_reject = await client.post(f"/api/v1/approvals/{stop_card['id']}/approve", json={})
            assert post_reject.status_code == 409

            # 4. L2 high-risk tools are LOCKED by default
            l2_locked = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_click",
                    "arguments": {"x": 320, "y": 480},
                },
            )
            assert l2_locked.status_code == 403
            assert l2_locked.json()["code"] == "l2_locked"
            assert not any(c["tool"] == "azurpilot_click" for c in mcp_state["calls"])

            # Enable troubleshooting_mode in settings -> L2 still requires double confirmation
            toggle_resp = await client.patch(
                "/api/v1/settings", json={"troubleshooting_mode": True}
            )
            assert toggle_resp.status_code == 200
            assert toggle_resp.json()["troubleshooting_mode"] is True

            l2_prop = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_click",
                    "arguments": {"x": 320, "y": 480},
                    "reason": "点掉卡死弹窗",
                },
            )
            assert l2_prop.status_code == 202
            l2_card = l2_prop.json()["approval"]
            assert l2_card["tier"] == "L2"
            assert l2_card["requires_double_confirm"] is True

            # Missing confirm_high_risk is blocked!
            no_double = await client.post(f"/api/v1/approvals/{l2_card['id']}/approve", json={})
            assert no_double.status_code == 403
            assert no_double.json()["code"] == "double_confirm_required"

            # Approving with confirm_high_risk=True acquires lease -> clicks -> auto-releases lease
            l2_exec = await client.post(
                f"/api/v1/approvals/{l2_card['id']}/approve",
                json={"confirm_high_risk": True},
            )
            assert l2_exec.status_code == 200
            assert l2_exec.json()["status"] == "executed"
            assert l2_exec.json()["result"]["lease_released"] is True
            assert len(mcp_state["active_leases"]) == 0
            tail_tools = [c["tool"] for c in mcp_state["calls"][-3:]]
            assert tail_tools == [
                "azurpilot_acquire_device_control",
                "azurpilot_click",
                "azurpilot_release_device_control",
            ]

            # 5. Lease auto-releases even when L2 operation fails mid-execution
            mcp_state["fail_tool"] = "azurpilot_adb_shell"
            adb_prop = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_adb_shell",
                    "arguments": {"command": "dumpsys window"},
                },
            )
            assert adb_prop.status_code == 202
            adb_card = adb_prop.json()["approval"]
            adb_fail = await client.post(
                f"/api/v1/approvals/{adb_card['id']}/approve",
                json={"confirm_high_risk": True},
            )
            assert adb_fail.status_code == 502
            assert len(mcp_state["active_leases"]) == 0
            assert mcp_state["calls"][-1]["tool"] == "azurpilot_release_device_control"

    asyncio.run(_run_with_mock_mcp(scenario))


def test_scope_lock_blocks_non_secretary_and_group_chat_and_secretary_switch(
    tmp_path: Path,
) -> None:
    async def scenario(mcp_url: str, mcp_state: dict[str, Any]) -> None:
        settings = _test_settings(
            tmp_path,
            azurpilot_mcp_url=mcp_url,
            azurpilot_mcp_token=MOCK_MCP_TOKEN,
        )
        app = create_app(settings=settings, gateway=ScriptedGateway())

        async with _asgi_client(app) as client:
            await client.put("/api/v1/secretary", json={"character_id": "belfast"})
            await client.patch("/api/v1/settings", json={"troubleshooting_mode": True})
            group = await client.post(
                "/api/v1/conversations",
                json={"title": "港区茶话会", "character_ids": ["belfast", "enterprise"]},
            )
            group_id = group.json()["id"]

            # Non-secretary 1:1 blocked for L0, L1, L2
            for tool in ("azurpilot_get_context", "azurpilot_stop_instance", "azurpilot_click"):
                resp = await client.post(
                    "/api/v1/azurpilot/invoke",
                    json={
                        "conversation_id": "dm:enterprise",
                        "character_id": "enterprise",
                        "tool_name": tool,
                    },
                )
                assert resp.status_code == 403
                assert resp.json()["code"] == "scope_denied"

            # Group chat (even containing on-duty secretary belfast!) blocked for L0, L1, L2
            for tool in ("azurpilot_get_context", "azurpilot_stop_instance", "azurpilot_click"):
                resp = await client.post(
                    "/api/v1/azurpilot/invoke",
                    json={
                        "conversation_id": group_id,
                        "character_id": "belfast",
                        "tool_name": tool,
                    },
                )
                assert resp.status_code == 403
                assert resp.json()["code"] == "scope_denied"

            assert mcp_state["calls"] == []

            # Creating L1 card for belfast, then switching secretary to enterprise -> old card blocked
            prop = await client.post(
                "/api/v1/azurpilot/invoke",
                json={
                    "conversation_id": "dm:belfast",
                    "character_id": "belfast",
                    "tool_name": "azurpilot_stop_instance",
                },
            )
            assert prop.status_code == 202
            card_id = prop.json()["approval"]["id"]
            await client.put("/api/v1/secretary", json={"character_id": "enterprise"})

            approve_after_switch = await client.post(
                f"/api/v1/approvals/{card_id}/approve", json={}
            )
            assert approve_after_switch.status_code == 403
            assert approve_after_switch.json()["code"] == "scope_denied"
            assert not any(c["tool"] == "azurpilot_stop_instance" for c in mcp_state["calls"])

    asyncio.run(_run_with_mock_mcp(scenario))


def test_patrol_inspector_detects_anomalies_and_triggers_proactive_secretary_alert(
    tmp_path: Path,
) -> None:
    async def scenario(mcp_url: str, mcp_state: dict[str, Any]) -> None:
        current = datetime(2030, 1, 2, 14, 0, 0, tzinfo=timezone.utc)
        push = FakePushClient()
        gateway = ScriptedGateway(
            replies=["<bubble>指挥官，刚刚挂机报错停下了，石油也快见底了。</bubble>"]
        )
        settings = _test_settings(
            tmp_path,
            azurpilot_mcp_url=mcp_url,
            azurpilot_mcp_token=MOCK_MCP_TOKEN,
            azurpilot_oil_low_threshold=1000,
        )
        app = create_app(
            settings=settings,
            gateway=gateway,
            push_client=push,
            clock=lambda: current,
        )

        async with _asgi_client(app) as client:
            await client.put("/api/v1/secretary", json={"character_id": "belfast"})
            await client.patch(
                "/api/v1/proactive/configs/belfast",
                json={"enabled": True, "dnd_start": "23:00", "dnd_end": "07:00"},
            )

            # Healthy check -> no anomaly, no alert
            healthy = await client.post("/api/v1/azurpilot/inspect", json={})
            assert healthy.status_code == 200
            assert healthy.json()["anomalies"] == []
            assert healthy.json()["notified"] is False
            assert push.sent == []

            # Inject error + low oil anomaly
            mcp_state["context"] = {
                **HEALTHY_CONTEXT,
                "instance_status": "error",
                "recent_error": {"id": 9, "level": "ERROR", "text": "Game stuck on login screen"},
                "resources": {
                    "Oil": {"value": 320, "limit": 25000, "record": "2030-01-02 13:59:00"},
                    "Coin": {"value": 50000, "limit": 600000, "record": "2030-01-02 13:59:00"},
                },
            }
            alert = await client.post("/api/v1/azurpilot/inspect", json={})
            assert alert.status_code == 200
            body = alert.json()
            codes = {item["code"] for item in body["anomalies"]}
            assert codes == {"instance_error", "low_oil"}
            assert body["notified"] is True
            assert body["proactive"]["status"] == "sent"
            assert len(push.sent) == 1

            # Immediate repeat inspection suppresses duplicate anomaly
            dup = await client.post("/api/v1/azurpilot/inspect", json={})
            assert dup.status_code == 200
            assert dup.json()["notified"] is False
            assert dup.json()["suppressed_reason"] == "duplicate_anomaly_cooldown"
            assert len(push.sent) == 1

            # Advance time past cooldown & verify recovery clears fingerprint
            current = current + timedelta(minutes=45)
            mcp_state["context"] = dict(HEALTHY_CONTEXT)
            recovered = await client.post("/api/v1/azurpilot/inspect", json={})
            assert recovered.json()["anomalies"] == []

    asyncio.run(_run_with_mock_mcp(scenario))


def test_in_chat_tool_call_directive_enforces_l0_l1_l2_and_blocks_group_hallucination(
    tmp_path: Path,
) -> None:
    async def scenario(mcp_url: str, mcp_state: dict[str, Any]) -> None:
        gateway = ScriptedGateway(
            replies=[
                # Turn 1 (secretary L0): asks to check logs, then summarizes
                '<tool_call>{"tool":"azurpilot_get_logs","arguments":{"limit":5}}</tool_call>',
                "<bubble>刚看了日志，委托刚刚收完。</bubble>",
                # Turn 2 (secretary L1): requests patch_config -> creates approval card via SSE
                '<tool_call>{"tool":"azurpilot_patch_config","arguments":{"patch":{"Campaign.Name":"14-1"}},"reason":"换到14-1"}</tool_call>',
                # Turn 3 (secretary L2 locked): requests click while troubleshooting_mode=False
                '<tool_call>{"tool":"azurpilot_click","arguments":{"x":10,"y":20}}</tool_call>',
                # Turn 4 (group chat hallucination): model emits tool_call in group -> stripped & never hits MCP
                '<bubble>大家聊得真热闹</bubble><tool_call>{"tool":"azurpilot_stop_instance","arguments":{}}</tool_call>',
            ]
        )
        settings = _test_settings(
            tmp_path,
            azurpilot_mcp_url=mcp_url,
            azurpilot_mcp_token=MOCK_MCP_TOKEN,
        )
        app = create_app(settings=settings, gateway=gateway)

        async with _asgi_client(app) as client:
            await client.put("/api/v1/secretary", json={"character_id": "belfast"})

            # Turn 1: L0 tool call executes and feeds real logs back
            r1 = await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "帮我看下最近日志"},
                headers={"Accept": "text/event-stream"},
            )
            assert r1.status_code == 200
            events1 = _parse_sse(r1.text)
            bubbles1 = [d["message"]["content"] for name, d in events1 if name == "bubble"]
            assert any("委托刚刚收完" in b for b in bubbles1)
            assert any(c["tool"] == "azurpilot_get_logs" for c in mcp_state["calls"])

            # Turn 2: L1 patch_config streams approval_requested with dry_run diff
            r2 = await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "帮我把主线改成 14-1"},
                headers={"Accept": "text/event-stream"},
            )
            assert r2.status_code == 200
            events2 = _parse_sse(r2.text)
            approval_events = [d for name, d in events2 if name == "approval_requested"]
            assert len(approval_events) == 1
            assert approval_events[0]["approval"]["tool_name"] == "azurpilot_patch_config"
            assert approval_events[0]["approval"]["diff"] == [
                {"path": "Campaign.Name", "before": "12-4", "after": "14-1"}
            ]
            assert mcp_state["config"]["Campaign.Name"] == "12-4"

            # Turn 3: L2 click is blocked when locked
            r3 = await client.post(
                "/api/v1/conversations/dm:belfast/messages",
                json={"content": "帮我点下屏幕"},
                headers={"Accept": "text/event-stream"},
            )
            assert r3.status_code == 200
            events3 = _parse_sse(r3.text)
            assert not any(name == "approval_requested" for name, _ in events3)
            assert not any(c["tool"] == "azurpilot_click" for c in mcp_state["calls"])
            bubbles3 = [d["message"]["content"] for name, d in events3 if name == "bubble"]
            assert any("排障模式" in b for b in bubbles3)

            # Turn 4: Group chat hallucinated tool_call is stripped & never invokes MCP
            group = await client.post(
                "/api/v1/conversations",
                json={"title": "港区闲聊", "character_ids": ["belfast", "enterprise"]},
            )
            group_id = group.json()["id"]
            calls_before_group = len(mcp_state["calls"])
            r4 = await client.post(
                f"/api/v1/conversations/{group_id}/messages",
                json={"content": "@贝尔法斯特 帮我停下挂机"},
                headers={"Accept": "text/event-stream"},
            )
            assert r4.status_code == 200
            assert len(mcp_state["calls"]) == calls_before_group
            events4 = _parse_sse(r4.text)
            assert not any(name == "approval_requested" for name, _ in events4)
            for name, d in events4:
                if name == "bubble":
                    assert "<tool_call>" not in d["message"]["content"]

    asyncio.run(_run_with_mock_mcp(scenario))


def test_mcp_client_rejects_missing_auth_token_cleanly() -> None:
    async def scenario(mcp_url: str, _mcp_state: dict[str, Any]) -> None:
        bad_client = AzurPilotMcpClient(url=mcp_url, instance="alas", token="wrong-token")
        failed = False
        try:
            await bad_client.call_tool("azurpilot_list_instances")
        except Exception:
            failed = True
        assert failed is True

        good_client = AzurPilotMcpClient(url=mcp_url, instance="alas", token=MOCK_MCP_TOKEN)
        res = await good_client.call_tool("azurpilot_list_instances")
        assert res["instances"][0]["name"] == "alas"

    asyncio.run(_run_with_mock_mcp(scenario))


def test_mcp_calls_match_real_azurpilot_input_schema_snapshot(tmp_path: Path) -> None:
    """Validate every gate-emitted call against AzurPilot's real 25-tool input schemas.

    Snapshot fixture source: ``AzurPilot/module/mcp/registry.py``
    @ ``187d5d67e2b3e0ddb811042eb7d753c0734106cc`` (descriptions stripped).
    """
    schema_path = Path(__file__).parent / "fixtures" / "azurpilot_input_schemas.json"
    schemas: dict[str, dict[str, Any]] = json.loads(schema_path.read_text(encoding="utf-8"))
    assert len(schemas) == 25
    assert set(schemas) == {spec.name for spec in AZURPILOT_TOOL_SPECS}

    # Verify spec flags stay aligned with the real input schemas.
    for spec in AZURPILOT_TOOL_SPECS:
        schema = schemas[spec.name]
        props = schema.get("properties", {})
        required = set(schema.get("required", []))
        assert spec.accepts_request_id is ("request_id" in props), spec.name
        assert spec.accepts_revision is ("revision" in props), spec.name
        if "instance" in required:
            assert spec.requires_instance is True, spec.name
        elif "instance" not in props:
            assert spec.requires_instance is False, spec.name

    sample_revision = "a" * 64
    sample_lease = "b" * 32
    sample_op = "c" * 32

    class _SchemaValidatingMockClient:
        default_instance = "alas"

        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.active_leases: set[str] = set()
            self.fail_tool: str | None = None

        async def call_tool(
            self, tool_name: str, arguments: Mapping[str, Any] | None = None
        ) -> dict[str, Any]:
            payload = dict(arguments or {})
            jsonschema.validate(instance=payload, schema=schemas[tool_name])
            self.calls.append((tool_name, payload))
            if self.fail_tool == tool_name:
                raise RuntimeError(f"simulated failure in {tool_name}")
            if tool_name == "azurpilot_patch_config":
                return {
                    "dry_run": bool(payload.get("dry_run")),
                    "revision": sample_revision,
                    "changes": [
                        {"path": "Campaign.Name", "before": "12-4", "after": "13-4"},
                    ],
                }
            if tool_name == "azurpilot_acquire_device_control":
                self.active_leases.add(sample_lease)
                return {"instance": payload["instance"], "lease_id": sample_lease}
            if tool_name == "azurpilot_release_device_control":
                self.active_leases.discard(payload["lease_id"])
                return {
                    "instance": payload["instance"],
                    "lease_id": payload["lease_id"],
                    "released": True,
                }
            return {"status": "success"}

    async def scenario() -> None:
        store = JuusStore(str(tmp_path / "schema_contract.sqlite3"))
        try:
            store.set_secretary_state("belfast")
            store.update_settings({"troubleshooting_mode": True})
            mock = _SchemaValidatingMockClient()
            gate = AzurPilotSecurityGate(store=store, mcp_client=mock)

            # L0: all 10 read-only tools (search_tasks & get_task_schema must NOT receive instance)
            l0_invocations: list[tuple[str, dict[str, Any]]] = [
                ("azurpilot_list_instances", {}),
                ("azurpilot_get_context", {}),
                ("azurpilot_search_tasks", {"query": "Commission"}),
                ("azurpilot_get_task_schema", {"task": "Commission"}),
                ("azurpilot_get_config", {"task": "Commission"}),
                ("azurpilot_get_logs", {"limit": 10}),
                ("azurpilot_get_statistics", {"category": "overview"}),
                ("azurpilot_get_statistics_schema", {}),
                ("azurpilot_observe_device", {}),
                ("azurpilot_get_operation", {"operation_id": sample_op}),
            ]
            for tool_name, args in l0_invocations:
                decision = await gate.invoke(
                    conversation_id="dm:belfast",
                    character_id="belfast",
                    tool_name=tool_name,
                    arguments=args,
                )
                assert decision.status == "executed"

            called_args = dict(mock.calls)
            assert "instance" not in called_args["azurpilot_search_tasks"]
            assert "instance" not in called_args["azurpilot_get_task_schema"]

            # L1: all 4 scheduling tools
            l1_invocations: list[tuple[str, dict[str, Any]]] = [
                (
                    "azurpilot_patch_config",
                    {
                        "revision": sample_revision,
                        "changes": [{"path": "Campaign.Name", "value": "13-4"}],
                    },
                ),
                ("azurpilot_set_task_schedule", {"task": "Commission", "enabled": True}),
                ("azurpilot_start_instance", {}),
                ("azurpilot_stop_instance", {}),
            ]
            for tool_name, args in l1_invocations:
                decision = await gate.invoke(
                    conversation_id="dm:belfast",
                    character_id="belfast",
                    tool_name=tool_name,
                    arguments=args,
                )
                assert decision.status == "pending_approval"
                assert decision.approval is not None
                executed = await gate.approve(decision.approval["id"])
                assert executed["status"] == "executed"

            # L2: all 11 device-control / high-risk tools
            l2_invocations: list[tuple[str, dict[str, Any]]] = [
                ("azurpilot_acquire_device_control", {}),
                ("azurpilot_click", {"x": 100, "y": 200}),
                ("azurpilot_swipe", {"x1": 100, "y1": 200, "x2": 300, "y2": 400}),
                ("azurpilot_long_press", {"x": 100, "y": 200}),
                ("azurpilot_input_text", {"text": "1234"}),
                ("azurpilot_press_key", {"key": "BACK"}),
                ("azurpilot_adb_shell", {"argv": ["getprop", "ro.build.version.release"]}),
                ("azurpilot_release_device_control", {"lease_id": sample_lease}),
                ("azurpilot_restart_emulator", {}),
                ("azurpilot_restart_adb", {}),
                ("azurpilot_update_application", {}),
            ]
            for tool_name, args in l2_invocations:
                decision = await gate.invoke(
                    conversation_id="dm:belfast",
                    character_id="belfast",
                    tool_name=tool_name,
                    arguments=args,
                )
                assert decision.status == "pending_approval"
                assert decision.approval is not None
                executed = await gate.approve(decision.approval["id"], confirm_high_risk=True)
                assert executed["status"] == "executed"
                assert not mock.active_leases

            # Failure path: click fails after acquire -> release MUST still pass strict schema & free lease
            mock.calls.clear()
            mock.fail_tool = "azurpilot_click"
            fail_decision = await gate.invoke(
                conversation_id="dm:belfast",
                character_id="belfast",
                tool_name="azurpilot_click",
                arguments={"x": 10, "y": 20},
            )
            assert fail_decision.approval is not None
            with pytest.raises(AzurPilotMcpCallError):
                await gate.approve(fail_decision.approval["id"], confirm_high_risk=True)
            assert not mock.active_leases
            assert [name for name, _ in mock.calls] == [
                "azurpilot_acquire_device_control",
                "azurpilot_click",
                "azurpilot_release_device_control",
            ]
            assert mock.calls[0][1] == {"instance": "alas"}
            assert mock.calls[2][1] == {"instance": "alas", "lease_id": sample_lease}
        finally:
            store.close()

    asyncio.run(scenario())
