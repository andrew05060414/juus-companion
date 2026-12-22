"""AzurPilot MCP client plugin with mandatory server-side L0/L1/L2 security gating.

Design invariants:
- Optional plugin: leaving ``JUUS_AZURPILOT_MCP_URL`` empty keeps pure companion chat unaffected.
- Complete 25-tool allowlist matching ``AzurPilot/module/mcp/registry.py``:
  - L0 (10 read-only tools): exempt from approval; also powers periodic anomaly patrol.
  - L1 (4 scheduling tools): server-enforced confirmation cards; ``patch_config`` runs
    ``dry_run=True`` first to display before/after diff; approved execution sends ``revision``
    and an idempotent ``request_id``.
  - L2 (11 high-risk / device-control tools): locked by default; requires explicit
    ``troubleshooting_mode`` unlock in settings AND single-use secondary confirmation;
    device-control operations always auto-release their lease in a ``finally`` block.
- Scope lock: ONLY the single current on-duty secretary in her 1:1 direct chat may use tools.
  Group chats and non-secretary characters are unconditionally denied server-side.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal, Protocol

from mcp import ClientSession
from mcp.client.sse import sse_client

from .game_status import format_game_status
from .store import ConflictError, JuusStore, NotFoundError

if TYPE_CHECKING:
    from .proactive import ProactiveEngine, ProactiveRunResult

logger = logging.getLogger(__name__)

ToolTier = Literal["L0", "L1", "L2"]


@dataclass(frozen=True, slots=True)
class AzurPilotToolSpec:
    """Metadata for one allowlisted ``azurpilot_*`` MCP tool."""

    name: str
    short_name: str
    tier: ToolTier
    label: str
    requires_instance: bool = True
    accepts_request_id: bool = False
    accepts_revision: bool = False
    requires_dry_run_preview: bool = False
    uses_device_lease: bool = False
    auto_acquire_lease: bool = False


AZURPILOT_TOOL_SPECS: tuple[AzurPilotToolSpec, ...] = (
    # L0: Read-only inspection (10 tools)
    AzurPilotToolSpec(
        "azurpilot_list_instances", "list_instances", "L0", "查看实例列表", requires_instance=False
    ),
    AzurPilotToolSpec("azurpilot_get_context", "get_context", "L0", "读取挂机上下文"),
    AzurPilotToolSpec(
        "azurpilot_search_tasks", "search_tasks", "L0", "搜索任务", requires_instance=False
    ),
    AzurPilotToolSpec(
        "azurpilot_get_task_schema",
        "get_task_schema",
        "L0",
        "读取任务配置结构",
        requires_instance=False,
    ),
    AzurPilotToolSpec("azurpilot_get_config", "get_config", "L0", "读取挂机配置"),
    AzurPilotToolSpec("azurpilot_get_logs", "get_logs", "L0", "查看运行日志"),
    AzurPilotToolSpec("azurpilot_get_statistics", "get_statistics", "L0", "查看掉落与资源统计"),
    AzurPilotToolSpec(
        "azurpilot_get_statistics_schema",
        "get_statistics_schema",
        "L0",
        "读取统计结构",
        requires_instance=False,
    ),
    AzurPilotToolSpec("azurpilot_observe_device", "observe_device", "L0", "观察设备画面状态"),
    AzurPilotToolSpec(
        "azurpilot_get_operation",
        "get_operation",
        "L0",
        "查询操作执行状态",
        requires_instance=False,
    ),
    # L1: Gentle scheduling (4 tools — mandatory confirmation card)
    AzurPilotToolSpec(
        "azurpilot_patch_config",
        "patch_config",
        "L1",
        "修改挂机配置",
        accepts_request_id=True,
        accepts_revision=True,
        requires_dry_run_preview=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_set_task_schedule",
        "set_task_schedule",
        "L1",
        "调整任务排期",
        accepts_request_id=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_start_instance",
        "start_instance",
        "L1",
        "启动挂机实例",
        accepts_request_id=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_stop_instance",
        "stop_instance",
        "L1",
        "停止挂机实例",
        accepts_request_id=True,
    ),
    # L2: High-risk / device control (11 tools — locked by default)
    AzurPilotToolSpec(
        "azurpilot_acquire_device_control",
        "acquire_device_control",
        "L2",
        "申请设备控制租约",
        uses_device_lease=True,
        auto_acquire_lease=False,
    ),
    AzurPilotToolSpec(
        "azurpilot_click",
        "click",
        "L2",
        "模拟屏幕点击",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_swipe",
        "swipe",
        "L2",
        "模拟屏幕滑动",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_long_press",
        "long_press",
        "L2",
        "模拟屏幕长按",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_input_text",
        "input_text",
        "L2",
        "向设备输入文本",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_press_key",
        "press_key",
        "L2",
        "发送设备按键",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_adb_shell",
        "adb_shell",
        "L2",
        "执行 ADB Shell 命令",
        uses_device_lease=True,
        auto_acquire_lease=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_release_device_control",
        "release_device_control",
        "L2",
        "释放设备控制租约",
        uses_device_lease=False,
        auto_acquire_lease=False,
    ),
    AzurPilotToolSpec(
        "azurpilot_restart_emulator",
        "restart_emulator",
        "L2",
        "重启模拟器",
        accepts_request_id=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_restart_adb",
        "restart_adb",
        "L2",
        "重启 ADB 服务",
        accepts_request_id=True,
    ),
    AzurPilotToolSpec(
        "azurpilot_update_application",
        "update_application",
        "L2",
        "更新 AzurPilot 程序",
        requires_instance=False,
        accepts_request_id=True,
    ),
)

AZURPILOT_TOOLS_BY_NAME: dict[str, AzurPilotToolSpec] = {
    spec.name: spec for spec in AZURPILOT_TOOL_SPECS
}
AZURPILOT_TOOLS_BY_SHORT_NAME: dict[str, AzurPilotToolSpec] = {
    spec.short_name: spec for spec in AZURPILOT_TOOL_SPECS
}
L0_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in AZURPILOT_TOOL_SPECS if spec.tier == "L0"
)
L1_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in AZURPILOT_TOOL_SPECS if spec.tier == "L1"
)
L2_TOOL_NAMES: frozenset[str] = frozenset(
    spec.name for spec in AZURPILOT_TOOL_SPECS if spec.tier == "L2"
)

_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL | re.IGNORECASE)


class AzurPilotError(RuntimeError):
    """Base exception for AzurPilot MCP plugin failures."""


class AzurPilotPermissionError(AzurPilotError):
    """Raised when a tool invocation violates scope, allowlist, or tier security gates."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AzurPilotMcpCallError(AzurPilotError):
    """Raised when the underlying AzurPilot MCP call fails or returns an error."""


class McpToolCaller(Protocol):
    """Minimal async MCP tool caller interface for real SSE client and unit-test mocks."""

    @property
    def default_instance(self) -> str: ...

    async def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]: ...


def resolve_tool_spec(tool_name: str) -> AzurPilotToolSpec:
    """Canonicalize an allowlisted ``azurpilot_*`` or short tool name, failing closed otherwise."""
    clean = (tool_name or "").strip()
    spec = AZURPILOT_TOOLS_BY_NAME.get(clean) or AZURPILOT_TOOLS_BY_SHORT_NAME.get(clean)
    if spec is None:
        raise AzurPilotPermissionError(
            "unknown_tool",
            f"Tool '{clean}' is not in the allowlisted AzurPilot 25-tool registry.",
        )
    return spec


def extract_tool_calls(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract ``<tool_call>{...}</tool_call>`` directives and return cleaned reply text."""
    calls: list[dict[str, Any]] = []
    for match in _TOOL_CALL_RE.finditer(raw_text or ""):
        try:
            parsed = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(parsed, Mapping):
            tool = str(parsed.get("tool") or parsed.get("name") or "").strip()
            raw_args = parsed.get("arguments")
            arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
            reason = str(parsed.get("reason") or "").strip()
            if tool:
                calls.append({"tool": tool, "arguments": arguments, "reason": reason})
    cleaned = _TOOL_CALL_RE.sub("", raw_text or "").strip()
    return cleaned, calls


def build_secretary_tool_prompt_note(*, troubleshooting_mode: bool) -> str:
    """Prompt guidance for the on-duty secretary's optional structured tool requests."""
    l2_note = (
        "排障模式当前已开启，高危设备接管（L2）操作仍须提交二次确认卡片，严禁自行执行。"
        if troubleshooting_mode
        else "排障模式当前关闭，所有设备点击/滑动/ADB/重启/更新（L2）一律锁定禁止。"
    )
    return (
        "【当班秘书舰 AzurPilot 工具边界】\n"
        "- 如需查询更细的只读信息（L0：日志、配置、统计、任务列表等）或发起调度变更（L1：改配置/调排期/启停实例），"
        '可在回复末尾附一行 <tool_call>{"tool":"azurpilot_...","arguments":{...},"reason":"简短说明"}</tool_call>。\n'
        "- L1 调度动作必须经指挥官在前端确认卡片点击「同意」后服务端才会真实执行，切勿声称已经修改完成。\n"
        f"- {l2_note}\n"
        "- 普通闲聊无需调用任何工具。"
    )


def _extract_diff_entries(dry_run_payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Normalize before/after diff entries from an ``azurpilot_patch_config(dry_run=True)`` result."""
    raw_diff = dry_run_payload.get("diff") or dry_run_payload.get("changes")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_diff, list):
        for item in raw_diff:
            if isinstance(item, Mapping):
                entries.append(
                    {
                        "path": str(item.get("path") or item.get("key") or item.get("field") or ""),
                        "before": item.get("before", item.get("old")),
                        "after": item.get("after", item.get("new")),
                    }
                )
        if entries:
            return entries
    elif isinstance(raw_diff, Mapping):
        for key, value in raw_diff.items():
            if isinstance(value, Mapping) and (
                "before" in value or "after" in value or "old" in value or "new" in value
            ):
                entries.append(
                    {
                        "path": str(key),
                        "before": value.get("before", value.get("old")),
                        "after": value.get("after", value.get("new")),
                    }
                )
            else:
                entries.append({"path": str(key), "before": None, "after": value})
        if entries:
            return entries

    before_map = dry_run_payload.get("before")
    after_map = dry_run_payload.get("after")
    if isinstance(before_map, Mapping) or isinstance(after_map, Mapping):
        before_dict = dict(before_map) if isinstance(before_map, Mapping) else {}
        after_dict = dict(after_map) if isinstance(after_map, Mapping) else {}
        for key in sorted(set(before_dict) | set(after_dict)):
            if before_dict.get(key) != after_dict.get(key):
                entries.append(
                    {
                        "path": str(key),
                        "before": before_dict.get(key),
                        "after": after_dict.get(key),
                    }
                )
    return entries


def _extract_revision(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("revision", "config_revision", "etag", "version"):
        value = payload.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


class AzurPilotMcpClient:
    """Async SSE MCP client connecting to AzurPilot's MCP endpoint with optional Bearer auth."""

    def __init__(
        self,
        *,
        url: str,
        instance: str = "alas",
        token: str = "",
        timeout_seconds: float = 8.0,
    ) -> None:
        self.url = url.strip()
        self._default_instance = instance.strip() or "alas"
        self._token = token.strip()
        self.timeout_seconds = timeout_seconds

    @property
    def default_instance(self) -> str:
        return self._default_instance

    def _headers(self) -> dict[str, str] | None:
        if not self._token:
            return None
        return {"Authorization": f"Bearer {self._token}"}

    async def _call_once(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with (
            sse_client(self.url, headers=self._headers()) as streams,
            ClientSession(*streams) as session,
        ):
            await session.initialize()
            result = await session.call_tool(tool_name, arguments)
        if result.isError:
            detail = ""
            for item in getattr(result, "content", None) or ():
                text = getattr(item, "text", None)
                if isinstance(text, str) and text.strip():
                    detail = text.strip()
                    break
            raise AzurPilotMcpCallError(detail or f"{tool_name} returned an MCP error")
        if isinstance(result.structuredContent, Mapping):
            return dict(result.structuredContent)
        for item in getattr(result, "content", None) or ():
            text = getattr(item, "text", None)
            if isinstance(text, str) and text.strip():
                try:
                    loaded = json.loads(text)
                    if isinstance(loaded, Mapping):
                        return dict(loaded)
                    return {"result": loaded}
                except ValueError:
                    return {"text": text}
        return {"ok": True}

    async def call_tool(
        self, tool_name: str, arguments: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        spec = resolve_tool_spec(tool_name)
        payload = dict(arguments or {})
        if spec.requires_instance and not payload.get("instance"):
            payload["instance"] = self._default_instance
        try:
            return await asyncio.wait_for(
                self._call_once(spec.name, payload),
                timeout=self.timeout_seconds,
            )
        except AzurPilotError:
            raise
        except Exception as exc:
            raise AzurPilotMcpCallError(f"MCP call to {spec.name} failed: {exc}") from exc


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Result of routing one AzurPilot tool invocation through the server-side security gate."""

    status: Literal["executed", "pending_approval"]
    tool_name: str
    tier: ToolTier
    result: dict[str, Any] | None = None
    approval: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "tool_name": self.tool_name,
            "tier": self.tier,
            "result": self.result,
            "approval": self.approval,
        }


class AzurPilotSecurityGate:
    """Server-side L0/L1/L2 permission gate, approval card coordinator, and L2 lease manager."""

    def __init__(
        self,
        *,
        store: JuusStore,
        mcp_client: McpToolCaller,
        event_hub: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.mcp_client = mcp_client
        self.events = event_hub
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @property
    def configured(self) -> bool:
        return True

    def is_troubleshooting_enabled(self) -> bool:
        return bool(self.store.get_settings().get("troubleshooting_mode", False))

    def list_tools_status(self) -> list[dict[str, Any]]:
        troubleshooting = self.is_troubleshooting_enabled()
        return [
            {
                "name": spec.name,
                "short_name": spec.short_name,
                "tier": spec.tier,
                "label": spec.label,
                "requires_approval": spec.tier in {"L1", "L2"},
                "requires_dry_run_preview": spec.requires_dry_run_preview,
                "requires_double_confirm": spec.tier == "L2",
                "uses_device_lease": spec.uses_device_lease,
                "locked": spec.tier == "L2" and not troubleshooting,
            }
            for spec in AZURPILOT_TOOL_SPECS
        ]

    def assert_secretary_direct_scope(
        self, *, conversation_id: str, character_id: str
    ) -> dict[str, Any]:
        """Enforce that ONLY the current on-duty secretary in her 1:1 direct chat has tool access."""
        conv = self.store.get_conversation(conversation_id)
        if conv is None:
            raise NotFoundError(f"unknown conversation: {conversation_id}")
        if conv["kind"] != "direct":
            raise AzurPilotPermissionError(
                "scope_denied",
                "AzurPilot tools are strictly forbidden in group chats.",
            )
        secretary_id = str(self.store.get_secretary_state()["character_id"])
        if character_id != secretary_id or conv["character_ids"] != [secretary_id]:
            raise AzurPilotPermissionError(
                "scope_denied",
                "Only the current on-duty secretary in her 1:1 direct chat may access AzurPilot tools.",
            )
        return conv

    async def get_context_note(self) -> str:
        """L0 read-only status summary for the on-duty secretary's system prompt."""
        try:
            payload = await self.mcp_client.call_tool(
                "azurpilot_get_context",
                {"instance": self.mcp_client.default_instance},
            )
            return format_game_status(payload)
        except Exception:
            logger.warning("AzurPilot L0 context fetch failed; degrading cleanly", exc_info=True)
            return (
                "【挂机情况】现在读不到挂机程序，可能电脑没开或程序没启动。"
                "被问到就直说读不到，不要编。"
            )

    async def invoke(
        self,
        *,
        conversation_id: str,
        character_id: str,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        reason: str = "",
    ) -> GateDecision:
        """Route a tool invocation through scope + L0/L1/L2 server-side enforcement."""
        self.assert_secretary_direct_scope(
            conversation_id=conversation_id, character_id=character_id
        )
        spec = resolve_tool_spec(tool_name)
        args = dict(arguments or {})
        if spec.requires_instance and not args.get("instance"):
            args["instance"] = self.mcp_client.default_instance

        if spec.tier == "L0":
            result = await self.mcp_client.call_tool(spec.name, args)
            return GateDecision(
                status="executed",
                tool_name=spec.name,
                tier="L0",
                result=result,
            )

        if spec.tier == "L2" and not self.is_troubleshooting_enabled():
            raise AzurPilotPermissionError(
                "l2_locked",
                f"High-risk L2 tool '{spec.name}' is locked by default. "
                "Enable troubleshooting_mode in settings first.",
            )

        dry_run_result: dict[str, Any] | None = None
        diff_entries: list[dict[str, Any]] | None = None
        revision: str | None = _extract_revision(args)

        if spec.requires_dry_run_preview:
            preview_args = {**args, "dry_run": True}
            dry_run_result = await self.mcp_client.call_tool(spec.name, preview_args)
            diff_entries = _extract_diff_entries(dry_run_result)
            revision = _extract_revision(dry_run_result) or revision
            # Ensure stored arguments reflect dry_run=False for when approved.
            args = {**args, "dry_run": False}

        request_id = f"req:{uuid.uuid4().hex}"
        approval = self.store.create_mcp_approval(
            request_id=request_id,
            conversation_id=conversation_id,
            character_id=character_id,
            tool_name=spec.name,
            tier=spec.tier,
            arguments=args,
            reason=reason.strip() or spec.label,
            dry_run_result=dry_run_result,
            diff=diff_entries,
            revision=revision,
            requires_double_confirm=(spec.tier == "L2"),
            created_at=self._clock().astimezone(timezone.utc).isoformat(),
        )
        self._publish(
            "approval_requested", {"conversation_id": conversation_id, "approval": approval}
        )
        return GateDecision(
            status="pending_approval",
            tool_name=spec.name,
            tier=spec.tier,
            approval=approval,
        )

    async def approve(
        self,
        approval_id: str,
        *,
        confirm_high_risk: bool = False,
        decision_note: str = "",
    ) -> dict[str, Any]:
        """Approve and execute a pending L1/L2 card with revision, request_id, and L2 lease release."""
        card = self.store.get_mcp_approval(approval_id)
        if card is None:
            raise NotFoundError(f"unknown approval: {approval_id}")
        if card["status"] == "executed":
            return card
        if card["status"] != "pending":
            raise ConflictError(
                f"approval {approval_id} is already {card['status']} and cannot be executed"
            )

        # Re-verify scope at execution time in case the secretary was switched.
        self.assert_secretary_direct_scope(
            conversation_id=card["conversation_id"],
            character_id=card["character_id"],
        )
        spec = resolve_tool_spec(card["tool_name"])

        if spec.tier == "L2":
            if not self.is_troubleshooting_enabled():
                raise AzurPilotPermissionError(
                    "l2_locked",
                    "Troubleshooting mode was disabled; high-risk L2 execution is blocked.",
                )
            if not confirm_high_risk:
                raise AzurPilotPermissionError(
                    "double_confirm_required",
                    "High-risk L2 execution requires explicit secondary confirmation (confirm_high_risk=true).",
                )

        exec_args = dict(card["arguments"])
        if spec.requires_instance and not exec_args.get("instance"):
            exec_args["instance"] = self.mcp_client.default_instance
        if spec.accepts_request_id:
            exec_args["request_id"] = card["request_id"]
        if spec.accepts_revision and card.get("revision"):
            exec_args["revision"] = card["revision"]
        if spec.requires_dry_run_preview:
            exec_args["dry_run"] = False

        now_iso = self._clock().astimezone(timezone.utc).isoformat()
        lease_id: str | None = str(exec_args["lease_id"]) if exec_args.get("lease_id") else None
        lease_acquired_here = False
        lease_released = False
        release_attempted = False
        instance_name = str(exec_args.get("instance") or self.mcp_client.default_instance)

        try:
            if spec.uses_device_lease and spec.auto_acquire_lease and not lease_id:
                acquire_res = await self.mcp_client.call_tool(
                    "azurpilot_acquire_device_control",
                    {"instance": instance_name},
                )
                lease_acquired_here = True
                if isinstance(acquire_res, Mapping) and acquire_res.get("lease_id"):
                    lease_id = str(acquire_res["lease_id"])
                    exec_args["lease_id"] = lease_id

            raw_result = await self.mcp_client.call_tool(spec.name, exec_args)
            if spec.name == "azurpilot_acquire_device_control":
                lease_acquired_here = True
                if isinstance(raw_result, Mapping) and raw_result.get("lease_id"):
                    lease_id = str(raw_result["lease_id"])
        except Exception as exc:
            if spec.uses_device_lease and (lease_acquired_here or lease_id):
                release_attempted = True
                lease_released = await self._release_lease_safely(
                    instance=instance_name,
                    lease_id=lease_id,
                )
            failed_card = self.store.update_mcp_approval_status(
                approval_id,
                status="failed",
                decision_note=decision_note.strip() or None,
                result={"lease_released": lease_released} if spec.uses_device_lease else None,
                error_text=str(exc),
                decided_at=now_iso,
            )
            self._publish(
                "approval_updated",
                {"conversation_id": card["conversation_id"], "approval": failed_card},
            )
            raise AzurPilotMcpCallError(str(exc)) from exc
        finally:
            if (
                spec.uses_device_lease
                and (lease_acquired_here or lease_id)
                and not lease_released
                and not release_attempted
            ):
                lease_released = await self._release_lease_safely(
                    instance=instance_name,
                    lease_id=lease_id,
                )

        result_payload = (
            dict(raw_result) if isinstance(raw_result, Mapping) else {"result": raw_result}
        )
        if spec.uses_device_lease:
            result_payload["lease_released"] = lease_released

        updated = self.store.update_mcp_approval_status(
            approval_id,
            status="executed",
            decision_note=decision_note.strip() or "已由指挥官确认执行",
            result=result_payload,
            error_text=None,
            decided_at=now_iso,
        )
        self._publish(
            "approval_updated",
            {"conversation_id": card["conversation_id"], "approval": updated},
        )
        return updated

    async def reject(self, approval_id: str, *, reason: str = "") -> dict[str, Any]:
        """Reject a pending approval card without ever touching the real MCP write tool."""
        card = self.store.get_mcp_approval(approval_id)
        if card is None:
            raise NotFoundError(f"unknown approval: {approval_id}")
        if card["status"] == "rejected":
            return card
        if card["status"] != "pending":
            raise ConflictError(
                f"approval {approval_id} is already {card['status']} and cannot be rejected"
            )
        now_iso = self._clock().astimezone(timezone.utc).isoformat()
        updated = self.store.update_mcp_approval_status(
            approval_id,
            status="rejected",
            decision_note=reason.strip() or "指挥官已拒绝，未执行真实变更",
            decided_at=now_iso,
        )
        self._publish(
            "approval_updated",
            {"conversation_id": card["conversation_id"], "approval": updated},
        )
        return updated

    async def _release_lease_safely(self, *, instance: str, lease_id: str | None) -> bool:
        if not lease_id:
            logger.warning("Cannot auto-release AzurPilot device lease without lease_id")
            return False
        payload: dict[str, Any] = {"instance": instance, "lease_id": lease_id}
        try:
            await self.mcp_client.call_tool("azurpilot_release_device_control", payload)
            return True
        except Exception:
            logger.warning("Failed to auto-release AzurPilot device lease", exc_info=True)
            return False

    def _publish(self, event_name: str, payload: Mapping[str, Any]) -> None:
        if self.events is not None:
            self.events.publish(event_name, payload)


@dataclass(frozen=True, slots=True)
class PatrolAnomaly:
    code: str
    summary: str
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "summary": self.summary,
            "fingerprint": self.fingerprint,
        }


@dataclass(slots=True)
class PatrolReport:
    checked_at: str
    secretary_id: str
    anomalies: list[PatrolAnomaly] = field(default_factory=list)
    notified: bool = False
    suppressed_reason: str | None = None
    proactive_result: ProactiveRunResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_at": self.checked_at,
            "secretary_id": self.secretary_id,
            "anomalies": [item.to_dict() for item in self.anomalies],
            "notified": self.notified,
            "suppressed_reason": self.suppressed_reason,
            "proactive": self.proactive_result.to_dict() if self.proactive_result else None,
        }


class AzurPilotPatrolInspector:
    """Periodic L0 read-only patrol that detects anomalies and triggers secretary proactive alerts."""

    def __init__(
        self,
        *,
        store: JuusStore,
        mcp_client: McpToolCaller,
        proactive_engine: ProactiveEngine,
        oil_low_threshold: int = 1000,
        coin_low_threshold: int = 5000,
        dedupe_window_minutes: int = 30,
        interval_seconds: float = 0.0,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.mcp_client = mcp_client
        self.proactive_engine = proactive_engine
        self.oil_low_threshold = max(0, int(oil_low_threshold))
        self.coin_low_threshold = max(0, int(coin_low_threshold))
        self.dedupe_window = timedelta(minutes=max(1, int(dedupe_window_minutes)))
        self.interval_seconds = max(0.0, float(interval_seconds))
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._last_alert_fingerprint: str | None = None
        self._last_alert_at: datetime | None = None
        self._task: asyncio.Task[None] | None = None

    def detect_anomalies(self, context: Mapping[str, Any]) -> list[PatrolAnomaly]:
        anomalies: list[PatrolAnomaly] = []
        status = str(context.get("instance_status") or "").strip().lower()
        recent_error = context.get("recent_error")
        if status == "error":
            err_text = (
                str(recent_error.get("text"))[:120]
                if isinstance(recent_error, Mapping) and recent_error.get("text")
                else "实例异常停止"
            )
            anomalies.append(
                PatrolAnomaly(
                    code="instance_error",
                    summary=f"挂机出错停下了：{err_text}",
                    fingerprint=f"error:{err_text[:60]}",
                )
            )
        elif isinstance(recent_error, Mapping) and recent_error.get("text"):
            err_text = str(recent_error["text"])[:120]
            anomalies.append(
                PatrolAnomaly(
                    code="recent_error",
                    summary=f"检测到挂机报错：{err_text}",
                    fingerprint=f"recent_error:{err_text[:60]}",
                )
            )

        resources = (
            context.get("resources") if isinstance(context.get("resources"), Mapping) else {}
        )
        oil_entry = resources.get("Oil") if isinstance(resources, Mapping) else None
        if isinstance(oil_entry, Mapping) and oil_entry.get("value") is not None:
            oil_val = int(oil_entry["value"])
            if self.oil_low_threshold > 0 and oil_val < self.oil_low_threshold:
                anomalies.append(
                    PatrolAnomaly(
                        code="low_oil",
                        summary=f"石油见底了（当前 {oil_val}，低于阈值 {self.oil_low_threshold}）",
                        fingerprint=f"low_oil:{oil_val // 100}",
                    )
                )
        coin_entry = resources.get("Coin") if isinstance(resources, Mapping) else None
        if isinstance(coin_entry, Mapping) and coin_entry.get("value") is not None:
            coin_val = int(coin_entry["value"])
            if self.coin_low_threshold > 0 and coin_val < self.coin_low_threshold:
                anomalies.append(
                    PatrolAnomaly(
                        code="low_coin",
                        summary=f"物资偏低（当前 {coin_val}，低于阈值 {self.coin_low_threshold}）",
                        fingerprint=f"low_coin:{coin_val // 500}",
                    )
                )
        return anomalies

    async def inspect_once(
        self,
        *,
        now: datetime | None = None,
        device_id: str = "default",
    ) -> PatrolReport:
        current = now or self._clock()
        secretary_id = str(self.store.get_secretary_state()["character_id"])
        report = PatrolReport(
            checked_at=current.astimezone(timezone.utc).isoformat(),
            secretary_id=secretary_id,
        )
        try:
            context = await self.mcp_client.call_tool(
                "azurpilot_get_context",
                {"instance": self.mcp_client.default_instance},
            )
            anomalies = self.detect_anomalies(context)
        except Exception as exc:
            anomalies = [
                PatrolAnomaly(
                    code="offline",
                    summary=f"挂机程序暂时掉线或连不上（{str(exc)[:80]}）",
                    fingerprint="offline",
                )
            ]

        report.anomalies = anomalies
        if not anomalies:
            self._last_alert_fingerprint = None
            return report

        combined_fp = "|".join(item.fingerprint for item in anomalies)
        if (
            self._last_alert_fingerprint == combined_fp
            and self._last_alert_at is not None
            and (current - self._last_alert_at) < self.dedupe_window
        ):
            report.suppressed_reason = "duplicate_anomaly_cooldown"
            return report

        detail = "；".join(item.summary for item in anomalies)
        from .proactive import ProactiveTrigger

        proactive_result = await self.proactive_engine.trigger(
            ProactiveTrigger(
                character_id=secretary_id,
                reason="idle_game_event",
                detail=detail,
                conversation_id=f"dm:{secretary_id}",
                device_id=device_id,
            ),
            now=current,
        )
        report.proactive_result = proactive_result
        if proactive_result.status == "sent":
            report.notified = True
            self._last_alert_fingerprint = combined_fp
            self._last_alert_at = current
        else:
            report.suppressed_reason = (
                proactive_result.decision.block_reason or proactive_result.status
            )
        return report

    def start(self) -> None:
        if self.interval_seconds <= 0 or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.create_task(self._loop(), name="juus-azurpilot-patrol")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.interval_seconds)
                await self.inspect_once()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.warning("Periodic AzurPilot patrol iteration failed", exc_info=True)
